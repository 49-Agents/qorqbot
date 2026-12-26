from contextlib import closing, contextmanager
from functools import partial
import http.client
import io
import ipaddress
import json
import logging
import os
import queue
import re
import socket
import ssl
import threading
import time
from urllib.parse import quote, urlsplit
import uuid

from .config import Secret
from .store import is_control, splits_line, utf16_units

LOGGER = logging.getLogger(__name__)
ALLOWED_UPDATES = ("message", "message_reaction", "callback_query")
MAX_LONG_POLL_SECONDS = 25
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
TELEGRAM_DOWNLOAD_LIMIT = 20 * 1024 * 1024
STREAM_DEADLINE_SECONDS = 30.0
STREAM_CONNECT_SECONDS = 10.0
STREAM_CHUNK_BYTES = 64 * 1024
STREAM_LIMITS = {"document": 50_000_000, "photo": 10_000_000}
MAX_RESOLVE_ADDRESSES = 4
_RESOLVER_PERMITS = threading.BoundedSemaphore(2)
_PORTS = {"https": 443, "http": 80}
NO_PREVIEW = {"is_disabled": True}


class TelegramApiError(Exception):
    """``unreachable`` wrote nothing, ``timeout`` and ``uncertain`` may have been applied. ``local_code`` marks a refusal before any
    request."""

    KINDS = ("unreachable", "refused", "rate_limited", "timeout", "uncertain")

    def __init__(self, kind, description, *, error_code=None, retry_after=None, status=None, local_code=None):
        super().__init__(description)
        if kind not in self.KINDS:
            raise ValueError("Unknown Telegram API failure kind")
        self.kind, self.description, self.local_code = kind, description, local_code
        self.error_code, self.retry_after, self.status = error_code, retry_after, status

    @property
    def uncertain(self):
        return self.kind in ("timeout", "uncertain")

    def _says(self, *phrases):
        return self.kind == "refused" and any(phrase in self.description.lower() for phrase in phrases)

    @property
    def message_missing(self):
        return self._says("message to delete not found", "message not found", "message identifier is not specified")

    @property
    def too_old(self):
        return self._says("can't be deleted")


class BotApi:
    def _missing(self, *_args, **_kwargs):
        raise NotImplementedError

    get_me = get_webhook_info = get_chat = get_chat_member = get_updates = get_file = download_file = _missing
    send_message = send_document_stream = send_photo_stream = _missing
    edit_message_text = edit_message_reply_markup = answer_callback_query = delete_message = _missing


def _interpret(status, payload):
    """A rate limit is retried, so it needs HTTP 429 and code 429 together; what is malformed or contradictory is uncertain."""
    def uncertain(what):
        return TelegramApiError("uncertain", f"{what} provider response (HTTP {status})", status=status)
    if len(payload) > MAX_RESPONSE_BYTES:
        raise TelegramApiError("uncertain", "Oversized provider response", status=status)
    try:
        data = json.loads(payload.decode("utf-8"))
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        data = {}
    ok, reason = data.get("ok"), data.get("description", "Provider refused the request")
    if status >= 500 and "description" in data and isinstance(reason, str) and reason:
        raise TelegramApiError("uncertain", reason[:300], error_code=status, status=status)
    if status >= 500 or type(ok) is not bool:
        raise uncertain("Unrecognized")
    if ok and 200 <= status < 300:
        return data.get("result")
    if ok:
        raise uncertain("Contradictory")
    code, parameters = data.get("error_code", status), data.get("parameters")
    if not isinstance(reason, str) or type(code) is not int or not (parameters is None or isinstance(parameters, dict)):
        raise uncertain("Malformed")
    if status == code == 429:
        wait = (parameters or {}).get("retry_after")
        raise TelegramApiError("rate_limited", reason[:300], error_code=429, status=status,
                               retry_after=float(wait if type(wait) in (int, float) and 0 <= wait <= 86400 else 30))
    if status // 100 in (2, 4) and code // 100 == 4 and 429 not in (status, code):
        raise TelegramApiError("refused", reason[:300], error_code=code, status=status)
    raise uncertain("Contradictory")


def _local_refusal(message, code="media_invalid"):
    return TelegramApiError("refused", message, error_code=400, local_code=code)


def _utf8(text):
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return None


def validate_upload(mode, filename, size, caption=None, content_type=None):
    """``(caption, content_type)`` as sent."""
    limit = STREAM_LIMITS.get(mode)
    if limit is None:
        raise _local_refusal("Unknown upload mode", "media_unsupported")
    if type(size) is not int or not 1 <= size <= limit:
        raise _local_refusal(f"A {mode} must be 1-{limit} bytes")
    if type(filename) is not str or not filename:
        raise _local_refusal("The upload needs a file name")
    encoded = _utf8(filename)
    if encoded is None:
        raise _local_refusal("The file name is not valid Unicode")
    if len(encoded) > 255 or filename in (".", ".."):
        raise _local_refusal("The file name is empty, a dot name or longer than 255 UTF-8 bytes")
    if any(mark in filename for mark in '/\\"') or splits_line(filename):
        raise _local_refusal("The file name contains a separator, quote or control character")
    caption = None if caption == "" else caption
    if caption is not None:
        if type(caption) is not str:
            raise _local_refusal("The caption must be text")
        if _utf8(caption) is None:
            raise _local_refusal("The caption is not valid Unicode")
        if utf16_units(caption) > 1024:
            raise _local_refusal("The caption exceeds 1024 characters or 1024 UTF-16 code units")
        if any(is_control(char) and char not in "\n\r\t" for char in caption):
            raise _local_refusal("The caption contains a control character")
    if content_type is None and mode == "document":
        content_type = "application/octet-stream"
    token = "[a-z0-9][a-z0-9!#$&^_.+-]{0,62}"
    if type(content_type) is not str or not re.fullmatch(f"{token}/{token}", content_type):
        raise _local_refusal("The content type is missing or malformed")
    if mode == "photo" and content_type not in ("image/jpeg", "image/png"):
        raise _local_refusal("A photo must be a JPEG or PNG image")
    return caption, content_type


def _rewind(stream, size):
    try:
        end = stream.seek(0, os.SEEK_END) if callable(getattr(stream, "read", None)) and stream.seekable() else None
        stream.seek(0)
    except (AttributeError, OSError, ValueError):
        end = None
    if end is None:
        raise _local_refusal("The upload source is not a readable, seekable stream")
    if end != size:
        raise _local_refusal("The upload source is not the declared size")


class _Deadline:
    """One absolute budget over several blocking calls."""

    def __init__(self, seconds):
        self._end = time.monotonic() + seconds

    def left(self):
        return self._end - time.monotonic()

    def arm(self, sock):
        left = self.left()
        if left <= 0:
            raise TimeoutError("The request deadline passed")
        sock.settimeout(left)


class _TimedSocket(io.RawIOBase):
    """What ``HTTPResponse`` needs of a socket."""

    def __init__(self, sock, deadline, buffer_size):
        self._sock, self._deadline, self._buffer_size = sock, deadline, buffer_size

    def makefile(self, *_args):
        return io.BufferedReader(self, self._buffer_size)

    def readable(self):
        return True

    def readinto(self, buffer):
        self._deadline.arm(self._sock)
        return self._sock.recv_into(buffer)


def _resolve(host, port, seconds):
    """A lookup cannot be interrupted: one that outlives its budget is abandoned on its thread, and the permits bound their
    number."""
    lookup = partial(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return lookup()
    budget, answers = _Deadline(max(seconds, 0.0)), queue.SimpleQueue()
    if not _RESOLVER_PERMITS.acquire(timeout=max(seconds, 0.0)):
        raise TimeoutError("Name resolution is saturated by earlier lookups that have not returned")

    def run():
        try:
            answer = lookup()
        except Exception as exc:
            answer = exc if isinstance(exc, OSError) else OSError(type(exc).__name__)
        finally:
            _RESOLVER_PERMITS.release()
        answers.put(answer)
    try:
        threading.Thread(target=run, name="telegram-resolve", daemon=True).start()
    except BaseException:
        _RESOLVER_PERMITS.release()
        raise OSError("A name lookup could not be started") from None
    try:
        answer = answers.get(timeout=max(budget.left(), 0.0))
    except queue.Empty:
        raise TimeoutError("Name resolution did not finish in time") from None
    if isinstance(answer, OSError):
        raise answer
    return answer


def _form_head(boundary, fields, name, filename, content_type):
    parts = [f'name="{key}"\r\n\r\n{value if isinstance(value, str) else json.dumps(value)}' for key, value in fields.items()]
    parts.append(f'name="{name}"; filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n')
    return "\r\n".join(f"--{boundary}\r\nContent-Disposition: form-data; {part}" for part in parts).encode()


def _present(**values):
    return {key: value for key, value in values.items() if value is not None}


def _reply(message_id):
    return None if message_id is None else {"message_id": message_id, "allow_sending_without_reply": True}


def _file_fields(chat_id, message_thread_id, caption, reply_to_message_id):
    return _present(chat_id=str(chat_id), message_thread_id=None if message_thread_id is None else str(message_thread_id),
                    caption=caption or None, reply_parameters=_reply(reply_to_message_id))


class HttpBotApi(BotApi):
    def __init__(self, token, *, base_url="https://api.telegram.org", connect_timeout=10.0, read_timeout=30.0,
                 context=None, stream_deadline=STREAM_DEADLINE_SECONDS):
        if not isinstance(token, Secret):
            raise TypeError("The bot token must be wrapped as a Secret")
        parts = urlsplit(base_url)
        if parts.scheme not in _PORTS or not parts.hostname:
            raise ValueError("Invalid Bot API base URL")
        if not 0 < connect_timeout <= 60 or not 0 < read_timeout <= 120:
            raise ValueError("Bot API timeouts must be positive and bounded")
        if not 0 < stream_deadline <= STREAM_DEADLINE_SECONDS:
            raise ValueError("The upload deadline must be positive and within the bridge stop allowance")
        self._token, self._context, self._polling = token, context, set()
        self._scheme, self._host, self._port = parts.scheme, parts.hostname, parts.port
        self.connect_timeout, self.read_timeout, self.stream_deadline = connect_timeout, read_timeout, stream_deadline

    def _connect(self):
        if self._scheme == "https":
            connection = http.client.HTTPSConnection(self._host, self._port, timeout=self.connect_timeout,
                                                     context=self._context or ssl.create_default_context())
        else:
            connection = http.client.HTTPConnection(self._host, self._port, timeout=self.connect_timeout)
        try:
            connection.connect()
        except OSError as exc:
            connection.close()
            raise TelegramApiError("unreachable", type(exc).__name__) from None
        return connection

    def abort_polling(self):
        """Interrupts long polls only: an aborted send would be uncertain."""
        for connection in list(self._polling):
            try:
                connection.sock.shutdown(socket.SHUT_RDWR)
            except (OSError, AttributeError):
                pass

    def call(self, method, params=None, *, read_timeout=None):
        connection = self._connect()
        if method == "getUpdates":
            self._polling.add(connection)
        try:
            body = json.dumps(params or {}, ensure_ascii=False).encode()
            connection.sock.settimeout(read_timeout or self.read_timeout)
            try:
                connection.request("POST", f"/bot{self._token.reveal()}/{method}", body=body,
                                   headers={"Content-Type": "application/json", "Content-Length": str(len(body))})
                response = connection.getresponse()
                payload = response.read(MAX_RESPONSE_BYTES + 1)
            except TimeoutError:
                raise TelegramApiError("timeout", "The request timed out after it may have been sent") from None
            except (OSError, http.client.HTTPException) as exc:
                raise TelegramApiError("uncertain", type(exc).__name__) from None
            return _interpret(response.status, payload)
        finally:
            self._polling.discard(connection)
            connection.close()

    def _open(self, deadline):
        """Nothing is written yet, so each failure is ``unreachable``."""
        limit = _Deadline(max(min(deadline.left(), self.connect_timeout, STREAM_CONNECT_SECONDS), 0.0))
        sock = None
        try:
            addresses = _resolve(self._host, self._port or _PORTS[self._scheme], limit.left())
            for family, kind, protocol, _name, address in addresses[:MAX_RESOLVE_ADDRESSES]:
                sock = socket.socket(family, kind, protocol)
                try:
                    limit.arm(sock)
                    sock.connect(address)
                    break
                except OSError:
                    sock.close()
                    sock = None
            if sock is None:
                raise OSError("No address accepted the connection")
            if self._scheme == "https":
                limit.arm(sock)
                sock = (self._context or ssl.create_default_context()).wrap_socket(sock, server_hostname=self._host)
            return sock
        except OSError as exc:
            if sock is not None:
                sock.close()
            raise TelegramApiError("unreachable", type(exc).__name__) from None

    def _head(self, verb, path, *headers):
        """None when the token cannot stand in a path."""
        token = self._token.reveal()
        if not re.fullmatch("[A-Za-z0-9:_-]{1,200}", token):
            return None
        host = f"[{self._host}]" if ":" in self._host else self._host
        if self._port and self._port != _PORTS[self._scheme]:
            host += f":{self._port}"
        return "\r\n".join((f"{verb} {path.format(token=token)} HTTP/1.1", f"Host: {host}", *headers, "Connection: close", "", "")).encode("ascii")

    @contextmanager
    def _exchange(self, verb, chunks, deadline, buffer_size=io.DEFAULT_BUFFER_SIZE):
        with closing(self._open(deadline)) as sock:
            for chunk in chunks:
                view = memoryview(chunk)
                while view:
                    deadline.arm(sock)
                    view = view[sock.send(view):]
            with closing(http.client.HTTPResponse(_TimedSocket(sock, deadline, buffer_size), method=verb)) as response:
                response.begin()
                yield response

    def get_me(self):
        return self.call("getMe")

    def get_webhook_info(self):
        return self.call("getWebhookInfo")

    def get_chat(self, chat_id):
        return self.call("getChat", {"chat_id": chat_id})

    def get_chat_member(self, chat_id, user_id):
        return self.call("getChatMember", {"chat_id": chat_id, "user_id": user_id})

    def get_updates(self, offset, timeout, allowed_updates=ALLOWED_UPDATES):
        timeout = min(int(timeout), MAX_LONG_POLL_SECONDS)
        return self.call("getUpdates", {"offset": offset, "timeout": timeout, "allowed_updates": list(allowed_updates)},
                         read_timeout=timeout + 10.0)

    def get_file(self, file_id):
        failure = "Telegram could not provide the file"
        try:
            result = self.call("getFile", {"file_id": file_id})
        except TelegramApiError as exc:
            if exc._says("file is too big"):
                raise TelegramApiError("refused", "The file exceeds the download limit", local_code="too_large") from None
            raise TelegramApiError(exc.kind, failure, error_code=exc.error_code, retry_after=exc.retry_after, status=exc.status) from None
        except Exception:
            raise TelegramApiError("uncertain", failure) from None
        if not isinstance(result, dict) or not isinstance(result.get("file_path"), str):
            raise TelegramApiError("uncertain", "Telegram did not provide a file path")
        size = result.get("file_size")
        return {"file_path": result["file_path"], "file_size": size if type(size) is int and size >= 0 else None}

    def download_file(self, file_path, limit):
        """No error text may carry the request path, which holds the token."""
        try:
            parts = urlsplit(file_path) if isinstance(file_path, str) and 1 <= len(file_path.encode("utf-8")) <= 512 else None
        except ValueError:
            parts = None
        if (parts is None or parts.scheme or parts.netloc or file_path.startswith("/")
                or any(mark in file_path for mark in ("..", "\\", "?", "#")) or any(map(is_control, file_path))):
            raise TelegramApiError("refused", "The file path is invalid", local_code="file_path_invalid")
        if type(limit) is not int or limit < 0:
            raise TelegramApiError("refused", "The download limit is invalid")
        head = self._head("GET", "/file/bot{token}/" + quote(file_path, safe="/"))
        if head is None:
            raise TelegramApiError("refused", "The bot token cannot be used in a request path")
        try:
            with self._exchange("GET", [head], _Deadline(self.stream_deadline), buffer_size=1) as response:
                if response.status != 200:
                    raise TelegramApiError("refused", "Telegram did not send the file", status=response.status)
                data = response.read(limit + 1)
        except TelegramApiError:
            raise
        except Exception:
            raise TelegramApiError("uncertain", "Telegram did not send the file") from None
        if len(data) > limit:
            raise TelegramApiError("refused", "The file exceeds the download limit", local_code="too_large")
        return data

    def send_message(self, chat_id, text, reply_to_message_id=None, message_thread_id=None, reply_markup=None,
                     disable_notification=False):
        return self.call("sendMessage", _present(
            chat_id=chat_id, text=text, link_preview_options=NO_PREVIEW, disable_notification=True if disable_notification else None,
            message_thread_id=message_thread_id, reply_parameters=_reply(reply_to_message_id), reply_markup=reply_markup))

    def send_document_stream(self, chat_id, filename, stream, size, caption=None, message_thread_id=None,
                             reply_to_message_id=None, content_type=None):
        return self._upload("document", chat_id, filename, stream, size, caption, message_thread_id, reply_to_message_id, content_type)

    def send_photo_stream(self, chat_id, filename, stream, size, caption=None, message_thread_id=None,
                          reply_to_message_id=None, content_type=None):
        return self._upload("photo", chat_id, filename, stream, size, caption, message_thread_id, reply_to_message_id, content_type)

    def _upload(self, mode, chat_id, filename, stream, size, caption, message_thread_id, reply_to_message_id, content_type):
        if type(chat_id) is not int or chat_id == 0:
            raise _local_refusal("The chat identifier is not valid")
        for value, name in ((message_thread_id, "topic"), (reply_to_message_id, "reply target")):
            if value is not None and (type(value) is not int or value <= 0):
                raise _local_refusal(f"The {name} identifier is not valid")
        caption, content_type = validate_upload(mode, filename, size, caption, content_type)
        _rewind(stream, size)
        boundary = None
        while boundary is None or boundary in (caption or ""):
            boundary = "qorqut-" + uuid.uuid4().hex
        form = _form_head(boundary, _file_fields(chat_id, message_thread_id, caption, reply_to_message_id), mode, filename, content_type)
        tail = f"\r\n--{boundary}--\r\n".encode()
        head = self._head("POST", f"/bot{{token}}/send{mode.capitalize()}", "Accept: application/json",
                          f"Content-Type: multipart/form-data; boundary={boundary}", f"Content-Length: {len(form) + size + len(tail)}")
        if head is None:
            raise _local_refusal("The bot token cannot be used in a request path", "media_unsupported")
        deadline = _Deadline(self.stream_deadline)

        def chunks():
            if deadline.left() <= 0:
                raise TelegramApiError("unreachable", "The upload deadline passed before the request was written")
            yield head + form
            remaining = size
            while remaining:
                wanted = min(STREAM_CHUNK_BYTES, remaining)
                chunk = stream.read(wanted)
                if not isinstance(chunk, bytes) or not 0 < len(chunk) <= wanted:
                    raise OSError("The upload source ended or misbehaved after the request began")
                yield chunk
                remaining -= len(chunk)
            yield tail
        # Once the first byte is written nothing is retried: every failure is a timeout or uncertain.
        problem = "failed unexpectedly"
        try:
            with self._exchange("POST", chunks(), deadline) as response:
                payload = response.read(MAX_RESPONSE_BYTES + 1)
            problem = "response could not be interpreted"
            result = _interpret(response.status, payload)
            if not isinstance(result, dict):
                raise TelegramApiError("uncertain", "The provider answered without a message", status=response.status)
            return result
        except TelegramApiError:
            raise
        except TimeoutError:
            raise TelegramApiError("timeout", "The upload timed out after it may have been sent") from None
        except (OSError, http.client.HTTPException) as exc:
            raise TelegramApiError("uncertain", type(exc).__name__) from None
        except Exception as exc:
            LOGGER.exception("Telegram upload %s", problem)
            raise TelegramApiError("uncertain", type(exc).__name__) from None

    def edit_message_text(self, chat_id, message_id, text):
        return self.call("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text,
                                             "link_preview_options": NO_PREVIEW})

    def edit_message_reply_markup(self, chat_id, message_id, reply_markup):
        return self.call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup})

    def answer_callback_query(self, callback_query_id, text=None):
        return self.call("answerCallbackQuery", _present(callback_query_id=callback_query_id, text=text or None))

    def delete_message(self, chat_id, message_id):
        return self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
