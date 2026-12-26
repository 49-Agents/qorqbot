import base64, json, logging, os, secrets, shutil, subprocess, time
from collections import deque
from contextlib import contextmanager, suppress
from urllib.parse import unquote, urlsplit

from qorqut.bootstrap import agent_browser, browser
from qorqut.bootstrap.client import path_has_symlink
from qorqut.composition.locations import agent_workspace_of
from qorqut_operations.contracts import DomainError

from . import agent_browsers, captcha, control, idle_tabs, tab_reference
from .captcha import CdpError
from .control import connect as _connect

logger = logging.getLogger(__name__)

FOLDER = "work/downloads"
STAGING = ".qorqut-download-"

BROWSER_UNAVAILABLE = "The browser did not answer, so nothing was saved."
BROWSER_ADVICE = "Check that your browser is running, then run download again."
PAGE_ADVICE = "Look at the page, then run download again."
EMPTY = "The file is empty, so it was not saved."
UNWHOLE = "The file did not arrive whole, so it was not saved."
NO_DOWNLOAD = "No download started from that click."
CANCELED = "Chrome canceled the download, so nothing was saved."
CLICK_FAILED = "The click did not work, so nothing was downloaded."
CLICK_ADVICE = "Check the page and the element, then send snapshot and download <ref> again."

# Both run in the page, so that the site's signed-in session gets the file; %s names the reader the page keeps.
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


class Connection(captcha.Tab):
    def __init__(self, socket, clock):
        super().__init__(socket, "", clock=clock)
        self.held = deque()

    def event(self, message):
        self.held.append(message)

    def events(self, name, until):
        """The parameters of each event ``name``, those that came during a call first, until the time ``until``."""
        while True:
            while self.held:
                message = self.held.popleft()
                if message.get("method") == name:
                    yield message.get("params") or {}
            left = until - self.clock()
            if left <= 0:
                return
            try:
                self.held.append(json.loads(self.socket.recv(timeout=left)))
            except TimeoutError:
                return
            except Exception as error:
                raise CdpError(f"event: {type(error).__name__}") from None

    def page_script(self, script):
        reply = self.call("Runtime.evaluate", {"expression": script, "awaitPromise": True, "returnByValue": True})
        if "exceptionDetails" in reply:
            raise CdpError("Runtime.evaluate: the page script failed")  # its text can quote the page
        return (reply.get("result") or {}).get("value")


def _browser_address(port):
    try:
        version = control.devtools_json(port, "/json/version")
    except (OSError, ValueError):
        raise browser.BrowserError(BROWSER_UNAVAILABLE) from None
    address = version.get("webSocketDebuggerUrl") if isinstance(version, dict) else None
    if not isinstance(address, str) or not address.startswith(f"ws://127.0.0.1:{port}/"):
        raise browser.BrowserError(BROWSER_UNAVAILABLE)
    return address


def _failed(reason, next=None):
    return {"reason": reason, **({"next": next} if next else {})}


@contextmanager
def temporary(folder):
    path = folder / (STAGING + secrets.token_hex(8))
    path.mkdir(mode=0o700)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def safe_name(name):
    text = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    return "".join(character for character in text if character.isprintable()).strip().strip(".") or "download"


def disposition_name(value):
    plain = extended = None
    for part in str(value or "").split(";"):
        name, _, text = part.strip().partition("=")
        name, text = name.strip().lower(), text.strip()
        if name == "filename":
            plain = text[1:-1] if len(text) > 1 and text.startswith('"') and text.endswith('"') else text
        elif name == "filename*":
            charset, _, encoded = text.partition("''")
            try:
                extended = unquote(encoded, encoding=charset or "utf-8", errors="strict")
            except (LookupError, UnicodeDecodeError):
                extended = None
    return extended or plain or None


def url_name(url):
    try:
        return unquote(urlsplit(str(url or "")).path.rsplit("/", 1)[-1])
    except ValueError:
        return ""


def incomplete(size, expected):
    return isinstance(expected, int) and expected > 0 and size != expected


def save(finished, folder, name, type=None):
    name = safe_name(name)
    stem, dot, extension = name.rpartition(".")
    if not stem:
        stem, dot, extension = name, "", ""
    for number in range(1, 1001):
        path = folder / (name if number == 1 else f"{stem} ({number}){dot}{extension}")
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600))
        except FileExistsError:
            continue
        except OSError:
            break
        try:
            os.replace(finished, path)
        except OSError:
            with suppress(OSError):
                path.unlink()
            break
        reply = {"saved": str(path), "bytes": path.stat().st_size, "name": path.name}
        if type:
            reply["type"] = type
        with suppress(OSError), path.open("rb") as handle:
            head = handle.read(4)
            if len(head) == 4 and all(32 <= byte < 127 for byte in head):
                reply["starts_with"] = head.decode("ascii")
        return reply
    return _failed("There is no free name left in your downloads folder, so nothing was saved.", PAGE_ADVICE)


def document(connection, folder, until, clock):
    key = json.dumps("qorqutDownload_" + secrets.token_hex(8))
    details = connection.page_script(START % key)
    details = details if isinstance(details, dict) else {}
    if not details.get("ok"):
        status = details.get("status")
        return _failed(f"The page did not give the file (it answered {status})." if status else
                       "The page did not give the file.", PAGE_ADVICE)
    with temporary(folder) as staging:
        partial, written = staging / "document", 0
        with partial.open("wb") as handle:
            while True:
                if clock() >= until:
                    return _failed("The file took too long to arrive, so nothing was saved.",
                                   "Send download again to start over, or narrow the page down first.")
                piece = connection.page_script(PIECE % (key, key)) or {}
                if piece.get("done"):
                    break
                try:
                    data = base64.b64decode(piece.get("base64") or "", validate=True)
                except (ValueError, TypeError):
                    return _failed(UNWHOLE, PAGE_ADVICE)
                handle.write(data)
                written += len(data)
        # Of a compressed answer Content-Length counts the compressed bytes, and the page hands over the decoded ones.
        plain = str(details.get("encoding") or "").strip().lower() in {"", "identity"}
        if partial.stat().st_size != written or plain and incomplete(written, details.get("length")):
            return _failed(UNWHOLE, PAGE_ADVICE)
        if not written:
            return _failed(EMPTY, PAGE_ADVICE)
        return save(partial, folder, disposition_name(details.get("disposition")) or url_name(details.get("url")),
                     details.get("type"))


def clicked(connection, folder, click, until, clock):
    """``click`` returns a reply when it failed."""
    with temporary(folder) as staging:
        connection.call("Browser.setDownloadBehavior", {
            "behavior": "allowAndName", "downloadPath": str(agent_browsers.outside_private_mounts(staging)), "eventsEnabled": True})
        try:
            failure = click()
            if failure is not None:
                return failure
            began = next(connection.events("Browser.downloadWillBegin", min(until, clock() + 15)), None)
            if began is None:
                return _failed(NO_DOWNLOAD, "If the click opened the file in a tab, send download with no argument there; send "
                               "tab-select <tab id> first when it is another tab.")
            guid = began.get("guid")
            ended = next((progress for progress in connection.events("Browser.downloadProgress", until)
                          if progress.get("guid") == guid and progress.get("state") in ("completed", "canceled")), None)
            if ended is None:
                return _failed("The download did not finish in time, so nothing was saved.", PAGE_ADVICE)
            if ended["state"] == "canceled":
                return _failed(CANCELED, PAGE_ADVICE)
            downloaded = staging / str(guid)
            size = downloaded.stat().st_size if downloaded.is_file() else 0
            if not size:
                return _failed(EMPTY, PAGE_ADVICE)
            if incomplete(size, ended.get("totalBytes")):
                return _failed(UNWHOLE, PAGE_ADVICE)
            return save(downloaded, folder, began.get("suggestedFilename") or guid)
        finally:
            try:
                connection.call("Browser.setDownloadBehavior", {"behavior": "default"})
            except CdpError:
                logger.warning("Download: the browser's download behaviour could not be put back")


def on_tab(endpoint, session, pinned, *, ref, folder, click=None, connect=_connect, clock=time.monotonic):
    port = idle_tabs._port(endpoint)
    if port is None:
        return _failed("download works only in a browser on this computer.")
    idle_tabs.before_command(endpoint, session, pinned)
    until = clock() + 120
    if ref is None:
        asked, gone = "tab", _failed("The tab stopped answering while the file was being saved.", PAGE_ADVICE)
        try:
            tab = tab_reference.current(port, session)
        except browser.BrowserError:
            return _failed(BROWSER_UNAVAILABLE, BROWSER_ADVICE)
        if tab is None:
            return _failed("You have no tab open. Open the page first, then run download again.",
                           "Open the page first, then run download again.")
    else:
        asked, gone = "browser", _failed(BROWSER_UNAVAILABLE, BROWSER_ADVICE)
    try:
        socket = connect(control.page_address(port, tab) if ref is None else _browser_address(port))
    except Exception:
        return gone
    connection = Connection(socket, clock)
    try:
        return (document(connection, folder, until, clock) if ref is None else
                clicked(connection, folder, click, until, clock))
    except CdpError as error:
        logger.warning("Download: the %s stopped answering (%s)", asked, error)
        return gone
    finally:
        with suppress(Exception):
            socket.close()


def is_command(command):
    if not command or command[0] != "download":
        return False
    try:
        agent_browser.download_ref(command[1:])
    except ValueError as error:
        raise DomainError("validation_error", str(error)) from None
    return True


def runner(runtime, agent_id):
    def run(workspace, command, *, target, instance="", capture=True, pinned=False):
        endpoint, executable = target
        ref, pinned = agent_browser.download_ref(command[1:]), bool(pinned)
        folder = agent_workspace_of(runtime.paths, agent_id) / FOLDER
        with tab_reference.command_session(workspace, endpoint, instance) as (session, directory):

            def click():
                try:
                    completed = subprocess.run(
                        agent_browser.command(executable, session, endpoint, directory, ["click", ref], pinned=pinned),
                        cwd=directory, env=agent_browser.environment(os.environ), timeout=45, check=False,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                except subprocess.TimeoutExpired:
                    return _failed("The click did not finish in time, so nothing was downloaded.", CLICK_ADVICE)
                except (OSError, ValueError):
                    return _failed(CLICK_FAILED, CLICK_ADVICE)
                if completed.returncode:
                    logger.info("Download: the click exited with code %d", completed.returncode)
                    return _failed(CLICK_FAILED, CLICK_ADVICE)
                return None

            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            if path_has_symlink(folder):
                reply = _failed("Your downloads folder crosses a symbolic link, so nothing was saved.",
                                "Ask the owner to repair your workspace.")
            else:
                reply = on_tab(endpoint, session, pinned, ref=ref, folder=folder, click=None if ref is None else click)
        return (0 if "saved" in reply else 1), json.dumps(reply) + "\n", ""
    return run
