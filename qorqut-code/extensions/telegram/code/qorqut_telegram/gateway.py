import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import socket
import stat
import struct
import threading
import time

from qorqut.private_files import require_private_directory
from qorqut_operations.contracts import DomainError
from . import notify as urgent, store

LOGGER = logging.getLogger(__name__)
MAX_REQUEST_BYTES = 64 * 1024
REQUEST_DEADLINE_SECONDS = 3.0
MAX_CONNECTIONS = 8


class Gateway:
    def __init__(self, bridge):
        self.bridge = bridge
        self.path = self._server = self._thread = None
        self._stop = threading.Event()
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._workers = set()

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self, config):
        """The caller holds the poller lock, so a socket file that is already there is stale."""
        if self.running or not config.gateway.enabled or config.gateway.socket_path is None:
            return
        path = Path(config.gateway.socket_path)
        require_private_directory(path.parent, create=True)
        if os.path.lexists(path):
            if not stat.S_ISSOCK(os.lstat(path).st_mode):
                raise DomainError("invalid_configuration", "The gateway socket path is occupied by something that is not a socket")
            path.unlink()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            mask = os.umask(0o177)
            try:
                server.bind(str(path))
            finally:
                os.umask(mask)
            os.chmod(path, 0o600)
            server.listen(MAX_CONNECTIONS)
            server.settimeout(0.5)
        except BaseException:
            server.close()
            raise
        self._server, self.path = server, path
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, name="telegram-gateway", daemon=True)
        self._thread.start()

    def stop(self, timeout=5.0):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
        for worker in list(self._workers):
            worker.join(max(0.0, timeout / 2))
        if self._server is not None:
            self._server.close()
        if self.path is not None:
            try:
                os.unlink(self.path)
            except OSError:
                pass
        self._server = self.path = None
        if self.running or any(worker.is_alive() for worker in list(self._workers)):
            raise TimeoutError("The Telegram gateway did not stop")
        self._thread = None

    def _serve(self):
        while not self._stop.is_set():
            try:
                connection, _ = self._server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            if not self._slots.acquire(blocking=False):
                connection.close()
                continue
            worker = threading.Thread(target=self._handle, args=(connection,), name="telegram-gateway-request", daemon=True)
            self._workers.add(worker)
            worker.start()

    def _handle(self, connection):
        try:
            with connection:
                try:
                    response = {"ok": True, "result": self._respond(connection)}
                except Exception as exc:
                    if not isinstance(exc, DomainError):
                        LOGGER.exception("Telegram gateway request failed")
                        exc = DomainError("internal_error", "The request failed")
                    response = {"ok": False, "error": {"code": exc.code, "message": exc.message, "retryable": exc.retryable}}
                try:
                    connection.settimeout(REQUEST_DEADLINE_SECONDS)
                    connection.sendall((json.dumps(response, separators=(",", ":")) + "\n").encode())
                except OSError:
                    pass
        finally:
            self._workers.discard(threading.current_thread())
            self._slots.release()

    @staticmethod
    def peer_uid(connection):
        return struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))[1]

    def _read(self, connection):
        end, data = time.monotonic() + REQUEST_DEADLINE_SECONDS, b""
        while b"\n" not in data and len(data) <= MAX_REQUEST_BYTES + 1:
            try:
                left = end - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                connection.settimeout(left)
                chunk = connection.recv(4096)
            except OSError:
                raise DomainError("timeout", "The request was not completed in time") from None
            if not chunk:
                break
            data += chunk
        line = data.split(b"\n", 1)[0]
        if len(line) > MAX_REQUEST_BYTES or len(data) > MAX_REQUEST_BYTES + 1:
            raise DomainError("payload_too_large", "A gateway request is at most 64 KiB")
        try:
            request = json.loads(line.decode("utf-8"))
        except ValueError:
            request = None
        if not isinstance(request, dict):
            raise DomainError("invalid_request", "A gateway request is one JSON object on one line")
        return request

    def authenticate(self, connection, request):
        """Every candidate is compared, without an early exit."""
        config, secret = self.bridge.config, request.get("secret")
        if type(secret) is not str or not 16 <= len(secret) <= 512:
            return None
        digest = hashlib.sha256(secret.encode()).hexdigest()
        try:
            uid = self.peer_uid(connection)
        except OSError:
            return None
        found = None
        for producer in config.gateway.producers:
            same = hmac.compare_digest(digest, producer.secret_sha256)
            if same and producer.enabled and uid == (os.geteuid() if producer.peer_uid is None else producer.peer_uid):
                found = producer
        return found if config.enabled and config.gateway.enabled else None

    def _respond(self, connection):
        request = self._read(connection)
        producer = self.authenticate(connection, request)
        if producer is None:
            raise DomainError("unauthenticated", "The credential or peer is not accepted")
        action = request.get("action")
        if action not in {"notify", "status"}:
            raise DomainError("invalid_request", "action must be notify or status")
        for name in ("producer", "producer_id", "chat", "chat_id", "target", "agent_id", "token"):
            if name in request:
                raise DomainError("validation_error", f"{name} is chosen by the service and cannot be supplied")
        if request.get("version", 1) != 1:
            raise DomainError("invalid_request", "Unsupported gateway protocol version")
        body = {key: value for key, value in request.items() if key not in ("secret", "action", "version")}
        namespace = f"gateway:{producer.producer_id}"
        if action == "notify":
            unknown = sorted(set(body) - set(urgent.INPUT_SCHEMA))
            if unknown:
                raise DomainError("validation_error", "Unknown field: " + unknown[0])
            with self.bridge.write("gateway.notify") as uow:
                return urgent.notify(self.bridge, uow, namespace, body, gateway_producer=producer.producer_id)
        event_key = body.get("event_key")
        if len(body) != 1 or type(event_key) is not str:
            raise DomainError("validation_error", "status takes exactly event_key")
        with self.bridge.read() as uow:
            row = uow.repository("telegram_events").get((namespace, event_key))
            if row is None:
                raise DomainError("not_found", "No such notification for this producer")
            outbox = (store.outbox(uow, row["last_outbox_id"]) if row["last_outbox_id"] else None) or {}
        return {"event_key": event_key, "state": row["state"], "occurrences": row["occurrences"], "delivery_state": outbox.get("state"),
                "error_code": outbox.get("error_code"), "sent_at": outbox.get("sent_at")}
