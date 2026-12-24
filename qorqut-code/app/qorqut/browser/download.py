"""The ``download`` browser command: the file a page gives is saved into the agent's own folder.

An agent that needs a file from a site sends ``download`` as a ``browser_turn`` command, in a call of its own as ``captcha``
and ``tab-reference`` are. Being a command, it is authorized, bound to a handle, sent to the caller's own browser and held
under the browser's use lock exactly like ``click``; only its execution differs. The click of the second form is run by
``agent-browser`` as ``click`` is; the rest the server does over Chrome's loopback DevTools port, as the owner's live view
does. The file itself never passes through the agent's reply.

Two forms:

1. ``download`` saves the document the caller's tab shows. The server runs ``fetch(location.href, {credentials: "include"})``
   in the page, so the site's own signed-in session gets the file, and reads the answer out in pieces, base64 per piece,
   straight into the file. It works for a PDF that a site's "Download" link opened in Chrome's own viewer, which is a tab
   whose address is the file.
2. ``download <ref>`` clicks the element, a ref of the latest snapshot or observe as ``click`` takes it, and saves what
   Chrome downloads because of that click. Before the click the server tells Chrome, on a browser-level DevTools connection,
   to put downloads into a fresh staging folder inside the agent's workspace, by the path Chrome can really write to
   (``agent_browsers.outside_private_mounts``): Chrome runs outside the service's private bind mounts, where the service's
   own path names nothing. It waits for the download the click started (``Browser.downloadWillBegin``, then
   ``Browser.downloadProgress`` for that guid), sets the behaviour back to default and removes the staging folder
   afterwards. A click that opens the file in a tab instead starts no download, and the reply says to send ``download``
   with no argument on that tab.

Where it lands: ``<workspace>/work/downloads/<name>``, the name the site suggested (for form 1 the ``Content-Disposition``
file name, else the last part of the address' path), made safe. An existing file is never overwritten: `` (2)``, `` (3)``
and so on go before the extension.

Before replying the file is checked: it exists and is not empty, and its size is what was expected (the download's
``totalBytes`` for form 2, the bytes the page gave for form 1). The reply names its path as the agent sees it, its size, its
name and, when they are printable, its first four bytes; never the file's bytes or the page's text.
"""

from __future__ import annotations

from collections import deque
import base64
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time
from urllib.parse import unquote, urlsplit

from qorqut.composition.locations import agent_workspace_of
from qorqut_operations.contracts import DomainError
from qorqut_system import locks

from . import tab_reference

logger = logging.getLogger(__name__)

COMMAND = "download"
DEADLINE = 120           # Seconds for the whole command. An agent's tool call is given up on after 240.
START_WAIT = 15          # Seconds a click gets to start a download before the reply says the file may be open in a tab.
CALL_LIMIT = 10          # Seconds Chrome gets to answer one DevTools call.
CLICK_LIMIT = 45         # Seconds the click gets, as any browser command has (bootstrap.browser.run).
FOLDER = "work/downloads"
STAGING = ".qorqut-download-"
PLACES = 1000            # Names tried before a file gives up on finding a free one.

NOT_LOCAL = "download works only in a browser on this computer."
NO_TAB = "You have no tab open. Open the page first, then run download again."
BROWSER_UNAVAILABLE = "The browser did not answer, so nothing was saved."
BROWSER_ADVICE = "Check that your browser is running, then run download again."
TAB_LOST = "The tab stopped answering while the file was being saved."
PAGE_ADVICE = "Look at the page, then run download again."
EMPTY = "The file is empty, so it was not saved."
UNWHOLE = "The file did not arrive whole, so it was not saved."
NO_DOWNLOAD = "No download started from that click."
NO_DOWNLOAD_ADVICE = ("If the click opened the file in a tab, send download with no argument there; send tab-select <tab id> "
                      "first when it is another tab.")
NOT_FINISHED = "The download did not finish in time, so nothing was saved."
CANCELED = "Chrome canceled the download, so nothing was saved."
CLICK_FAILED = "The click did not work, so nothing was downloaded."
CLICK_ADVICE = "Check the page and the element, then send snapshot and download <ref> again."
CLICK_TIMEOUT = "The click did not finish in time, so nothing was downloaded."
NO_ROOM = "There is no free name left in your downloads folder, so nothing was saved."
TIMED_OUT = "The file took too long to arrive, so nothing was saved."
TIME_ADVICE = "Send download again to start over, or narrow the page down first."

# Asked of the page once: whether it gives its own document, and the name, type and size it comes with. The reader that
# hands the file over in pieces is kept on the page, under a name of this command's own, so each piece can be asked for.
START = """(async () => {
  const details = {ok: false, status: 0, url: location.href, type: "", disposition: "", length: 0, encoding: ""};
  try {
    const response = await fetch(location.href, {credentials: "include"});
    details.ok = response.ok;
    details.status = response.status;
    details.url = response.url || details.url;
    details.type = response.headers.get("content-type") || "";
    details.disposition = response.headers.get("content-disposition") || "";
    details.length = Math.floor(Number(response.headers.get("content-length")) || 0);
    details.encoding = response.headers.get("content-encoding") || "";
    if (response.ok && response.body) { globalThis[%s] = response.body.getReader(); }
  } catch (error) {
    details.failed = true;
  }
  return details;
})()"""

PIECE = """(async () => {
  const reader = globalThis[%s];
  if (!reader) { return {done: true}; }
  const piece = await reader.read();
  if (piece.done) { delete globalThis[%s]; return {done: true}; }
  const bytes = piece.value, parts = [];
  for (let at = 0; at < bytes.length; at += 0x8000) {
    parts.push(String.fromCharCode.apply(null, bytes.subarray(at, at + 0x8000)));
  }
  return {done: false, base64: btoa(parts.join(""))};
})()"""


class CdpError(Exception):
    """Chrome refused a DevTools call, or the page stopped answering."""


class Connection:
    """One DevTools connection, to a tab or to the browser itself: calls answered in order, the events Chrome sends kept for
    the caller. Form 2 waits for the browser's download events, which come between calls or with no call at all."""

    def __init__(self, socket, *, clock=time.monotonic):
        self._socket, self._calls, self._clock = socket, 0, clock
        self._events = deque()

    def call(self, method, params=None):
        """Make one DevTools call and return its result."""
        self._calls += 1
        number, message = self._calls, {"id": self._calls, "method": method, "params": params or {}}
        deadline = self._clock() + CALL_LIMIT
        try:
            self._socket.send(json.dumps(message))
            while True:
                left = deadline - self._clock()
                if left <= 0:
                    raise TimeoutError()
                reply = json.loads(self._socket.recv(timeout=left))
                if reply.get("id") == number:
                    break
                if reply.get("method"):
                    self._events.append(reply)
        except Exception as error:
            raise CdpError(f"{method}: {type(error).__name__}") from None
        if "error" in reply:
            raise CdpError(f"{method}: {(reply['error'] or {}).get('message')}")
        return reply.get("result") or {}

    def event(self, until):
        """The next event Chrome sends before ``until``, else None: what is already held, then what arrives meanwhile."""
        while True:
            if self._events:
                return self._events.popleft()
            left = until - self._clock()
            if left <= 0:
                return None
            try:
                reply = json.loads(self._socket.recv(timeout=left))
            except TimeoutError:
                return None
            except Exception as error:
                raise CdpError(f"event: {type(error).__name__}") from None
            if reply.get("method"):
                return reply
            self._events.append(reply)         # the answer to a call nobody waits for any more

    def close(self):
        try:
            self._socket.close()
        except Exception:
            pass


def _connect(address):
    from websockets.sync.client import connect
    return connect(address, proxy=None, max_size=None, open_timeout=5, close_timeout=2)


def _page_address(port, tab):
    return f"ws://127.0.0.1:{port}/devtools/page/{tab}"


def _browser_address(port):
    """Where the browser itself answers over DevTools: download behaviour and download events belong to the browser, not to
    one tab. Raises ``BrowserError`` when it does not answer."""
    from qorqut.bootstrap.browser import BrowserError
    from . import control
    try:
        version = control.devtools_json(port, "/json/version")
    except (OSError, ValueError):
        raise BrowserError(BROWSER_UNAVAILABLE) from None
    address = version.get("webSocketDebuggerUrl") if isinstance(version, dict) else None
    if not isinstance(address, str) or not address.startswith(f"ws://127.0.0.1:{port}/"):
        raise BrowserError(BROWSER_UNAVAILABLE)
    return address


def _failed(reason, next=None):
    return {"reason": reason, **({"next": next} if next else {})}


def _saved(path, type=None):
    reply = {"saved": str(path), "bytes": path.stat().st_size, "name": path.name}
    if type:
        reply["type"] = type
    head = _head(path)
    if head:
        reply["starts_with"] = head
    return reply


def _head(path):
    """The first four bytes as text when they are printable, as a PDF's ``%PDF`` is, else None."""
    try:
        with path.open("rb") as handle:
            head = handle.read(4)
    except OSError:
        return None
    return head.decode("ascii") if len(head) == 4 and all(32 <= byte < 127 for byte in head) else None


def _staging(folder):
    """A fresh folder Chrome may write into and this command removes afterwards: inside the downloads folder, so the finished
    file can be moved into place without crossing a file system."""
    while True:
        path = folder / (STAGING + secrets.token_hex(8))
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return path


def _remove(path):
    shutil.rmtree(path, ignore_errors=True)


def _safe_name(name):
    """A file name a site suggested: no path separators, no leading dot, and never empty. Control characters are dropped, so
    the name is one this system can make a file of."""
    text = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    text = "".join(character for character in text if character.isprintable()).strip().strip(".")
    return text or "download"


def _disposition_name(value):
    """The file name a ``Content-Disposition`` header suggests, in its plain or its extended (``filename*``) form, or None."""
    plain = extended = None
    for part in str(value or "").split(";"):
        name, equals, text = part.strip().partition("=")
        if not equals:
            continue
        text = text.strip()
        if name.strip().lower() == "filename":
            plain = text[1:-1] if len(text) > 1 and text.startswith('"') and text.endswith('"') else text
        elif name.strip().lower() == "filename*":
            charset, _mark, encoded = text.partition("''")
            try:
                extended = unquote(encoded, encoding=charset or "utf-8", errors="strict")
            except (LookupError, UnicodeDecodeError):
                extended = None
    return extended or plain or None


def _url_name(url):
    """The last part of an address' path: the name a file that a tab shows goes by when the site suggests none."""
    try:
        return unquote(urlsplit(str(url or "")).path.rsplit("/", 1)[-1])
    except ValueError:
        return ""


def _numbered(name, number):
    """``report.pdf`` as ``report (2).pdf``: the number goes before the extension, when there is one."""
    stem, dot, extension = name.rpartition(".")
    return f"{stem} ({number}){dot}{extension}" if dot and stem else f"{name} ({number})"


def _place(finished, folder, name):
    """Move the finished file into ``folder`` under a name nothing there has yet, and return its path, or None when every
    name is taken. An existing file is never overwritten."""
    for number in range(PLACES):
        candidate = folder / (name if not number else _numbered(name, number + 1))
        try:
            descriptor = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
        except FileExistsError:
            continue
        except OSError:
            return None
        os.close(descriptor)
        try:
            os.replace(finished, candidate)
        except OSError:
            try:
                candidate.unlink()
            except OSError:
                pass
            return None
        return candidate
    return None


def _evaluate(connection, script, *, await_promise=False):
    """Run one expression in the page's own world and return its value; a script that failed is an error without its text,
    which can quote the page."""
    reply = connection.call("Runtime.evaluate", {"expression": script, "awaitPromise": await_promise, "returnByValue": True})
    if "exceptionDetails" in reply:
        raise CdpError("Runtime.evaluate: the page script failed")
    return (reply.get("result") or {}).get("value")


def _document(connection, folder, until, *, clock=time.monotonic):
    """Fetch the document a tab shows in the page's own signed-in session and write its bytes into ``folder``, piece by
    piece."""
    key = "qorqutDownload_" + secrets.token_hex(8)
    details = _evaluate(connection, START % json.dumps(key), await_promise=True)
    details = details if isinstance(details, dict) else {}
    if not details.get("ok"):
        status = details.get("status")
        return _failed(f"The page did not give the file (it answered {status})." if status else
                       "The page did not give the file.", PAGE_ADVICE)
    staging = _staging(folder)
    try:
        partial = staging / "document"
        written = 0
        with partial.open("wb") as handle:
            while True:
                if clock() >= until:
                    return _failed(TIMED_OUT, TIME_ADVICE)
                piece = _evaluate(connection, PIECE % (json.dumps(key), json.dumps(key)), await_promise=True) or {}
                if piece.get("done"):
                    break
                try:
                    data = base64.b64decode(piece.get("base64") or "", validate=True)
                except (ValueError, TypeError):
                    return _failed(UNWHOLE, PAGE_ADVICE)
                handle.write(data)
                written += len(data)
        expected = details.get("length")
        expected = expected if isinstance(expected, int) and expected > 0 else None
        # Content-Length counts the bytes Chrome received, which are compressed when the site compresses its answer, while
        # the fetch hands over the decoded ones. Only an uncompressed answer can be checked against it.
        if str(details.get("encoding") or "").strip().lower() not in {"", "identity"}:
            expected = None
        if partial.stat().st_size != written or (expected is not None and written != expected):
            return _failed(UNWHOLE, PAGE_ADVICE)
        if not written:
            return _failed(EMPTY, PAGE_ADVICE)
        name = _safe_name(_disposition_name(details.get("disposition")) or _url_name(details.get("url")))
        path = _place(partial, folder, name)
        if path is None:
            return _failed(NO_ROOM, PAGE_ADVICE)
        return _saved(path, details.get("type") or None)
    finally:
        _remove(staging)


def _event(connection, name, until):
    """The next event Chrome sends under ``name`` before ``until``, or None."""
    while True:
        event = connection.event(until)
        if event is None:
            return None
        if event.get("method") == name:
            return event.get("params") or {}


def _finished(connection, guid, until):
    """The download's last progress report before ``until``, or None while it has not ended."""
    while True:
        event = connection.event(until)
        if event is None:
            return None
        params = event.get("params") or {}
        if (event.get("method") == "Browser.downloadProgress" and params.get("guid") == guid
                and params.get("state") in {"completed", "canceled"}):
            return params


def _restore(connection):
    """Put Chrome's download behaviour back, whatever the command found: another agent's download is not ours to keep."""
    try:
        connection.call("Browser.setDownloadBehavior", {"behavior": "default"})
    except CdpError:
        logger.warning("Download: the browser's download behaviour could not be put back")


def _clicked(connection, folder, click, until, *, clock=time.monotonic):
    """Tell Chrome where downloads go for this one click, click, and put the file Chrome downloads into ``folder``."""
    from .agent_browsers import outside_private_mounts
    staging = _staging(folder)
    try:
        connection.call("Browser.setDownloadBehavior", {"behavior": "allowAndName",
                                                        "downloadPath": str(outside_private_mounts(staging)),
                                                        "eventsEnabled": True})
        try:
            failure = click()
            if failure is not None:
                return failure
            began = _event(connection, "Browser.downloadWillBegin", min(until, clock() + START_WAIT))
            if began is None:
                return _failed(NO_DOWNLOAD, NO_DOWNLOAD_ADVICE)
            finished = _finished(connection, began.get("guid"), until)
            if finished is None:
                return _failed(NOT_FINISHED, PAGE_ADVICE)
            if finished.get("state") != "completed":
                return _failed(CANCELED, PAGE_ADVICE)
            downloaded = staging / str(began.get("guid"))     # ``allowAndName`` names it by its GUID, where this process sees it
            size = downloaded.stat().st_size if downloaded.is_file() else 0
            if not size:
                return _failed(EMPTY, PAGE_ADVICE)
            total = finished.get("totalBytes")
            if isinstance(total, int) and total > 0 and size != total:
                return _failed(UNWHOLE, PAGE_ADVICE)
            path = _place(downloaded, folder, _safe_name(began.get("suggestedFilename") or downloaded.name))
            if path is None:
                return _failed(NO_ROOM, PAGE_ADVICE)
            return _saved(path)
        finally:
            _restore(connection)
    finally:
        _remove(staging)


def on_tab(endpoint, session, pinned, *, ref, folder, click=None, connect=_connect, clock=time.monotonic):
    """Save the file the tab of an ``agent-browser`` session gives into ``folder``: the document it shows, or with ``ref``
    the one clicking that element downloads. Returns the reply as a mapping."""
    from qorqut.bootstrap.browser import BrowserError
    from . import idle_tabs
    port = idle_tabs._port(endpoint)
    if port is None:
        return _failed(NOT_LOCAL)
    idle_tabs.before_command(endpoint, session, pinned)       # the tab counts as used, and is loaded again if it was unloaded
    until = clock() + DEADLINE
    if ref is None:
        try:
            tab = tab_reference.current(port, session)
        except BrowserError:
            return _failed(BROWSER_UNAVAILABLE, BROWSER_ADVICE)
        if tab is None:
            return _failed(NO_TAB, "Open the page first, then run download again.")
        try:
            connection = Connection(connect(_page_address(port, tab)), clock=clock)
        except Exception:
            return _failed(TAB_LOST, PAGE_ADVICE)
        try:
            return _document(connection, folder, until, clock=clock)
        except CdpError as error:
            logger.warning("Download: the tab stopped answering (%s)", error)
            return _failed(TAB_LOST, PAGE_ADVICE)
        finally:
            connection.close()
    try:
        connection = Connection(connect(_browser_address(port)), clock=clock)
    except BrowserError:
        return _failed(BROWSER_UNAVAILABLE, BROWSER_ADVICE)
    except Exception:
        return _failed(BROWSER_UNAVAILABLE, BROWSER_ADVICE)
    try:
        return _clicked(connection, folder, click, until, clock=clock)
    except CdpError as error:
        logger.warning("Download: the browser stopped answering (%s)", error)
        return _failed(BROWSER_UNAVAILABLE, BROWSER_ADVICE)
    finally:
        connection.close()


def _clicker(directory, endpoint, executable, session, pinned, ref):
    """What clicks the element the ref names, through ``agent-browser`` and as ``click`` does, or says why it did not.

    ``bootstrap.browser.run`` cannot be used: this command already holds the session's command lock, and that run would open
    the same lock again and fail at once."""
    from qorqut.bootstrap import agent_browser

    def click():
        try:
            command = agent_browser.command(executable, session, endpoint, directory, ["click", ref], pinned=pinned)
            completed = subprocess.run(command, cwd=directory, env=agent_browser.environment(os.environ), timeout=CLICK_LIMIT,
                                       check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except subprocess.TimeoutExpired:
            return _failed(CLICK_TIMEOUT, CLICK_ADVICE)
        except (OSError, ValueError):
            return _failed(CLICK_FAILED, CLICK_ADVICE)
        if completed.returncode:
            logger.info("Download: the click exited with code %d", completed.returncode)
            return _failed(CLICK_FAILED, CLICK_ADVICE)
        return None
    return click


def is_command(command):
    """Whether a ``browser_turn`` command is this one: ``download`` or ``download <ref>``, and nothing else."""
    if not command or command[0] != COMMAND:
        return False
    try:
        _arguments(command[1:])
    except ValueError as error:
        raise DomainError("validation_error", str(error)) from None
    return True


def _arguments(values):
    """The one ref ``download <ref>`` names, or None for ``download`` with no argument."""
    from qorqut.bootstrap.agent_browser import download_ref
    return download_ref(values)


def runner(runtime, agent_id):
    """What runs the command in place of ``bootstrap.browser.run``: the same arguments in, the same
    ``(exit code, stdout, stderr)`` out, so everything around a browser command (locks, leases, replies) stays as it is."""
    def run(workspace, command, *, target, instance="", capture=True, pinned=False):
        from qorqut.bootstrap import browser
        from qorqut.bootstrap.client import path_has_symlink
        endpoint, executable = target
        session = browser.session_name(workspace, endpoint, instance)
        directory = workspace / "work/browser" / session
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path_has_symlink(directory):
            raise browser.BrowserError("Browser work directory crosses a symbolic link.")
        ref = _arguments(command[1:])
        folder = agent_workspace_of(runtime.paths, agent_id) / FOLDER
        with (directory / "command.lock").open("a") as lock:
            try:
                # The session's own command lock: as captcha and tab-reference, no command of the same agent runs into the
                # middle of this.
                locks.acquire(lock, wait=False)
            except BlockingIOError:
                raise browser.BrowserError("Another browser command is running in this workspace; wait for it to finish.") from None
            try:
                folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                if path_has_symlink(folder):
                    reply = _failed("Your downloads folder crosses a symbolic link, so nothing was saved.",
                                    "Ask the owner to repair your workspace.")
                else:
                    reply = on_tab(endpoint, session, bool(pinned), ref=ref, folder=folder,
                                   click=None if ref is None else _clicker(directory, endpoint, executable, session,
                                                                           bool(pinned), ref))
            finally:
                locks.release(lock)
        return (0 if "saved" in reply else 1), json.dumps(reply) + "\n", ""
    return run