from contextlib import suppress
from html import escape
import json, os, sys, time
from pathlib import Path
from urllib.parse import quote, urlsplit

from qorqut_system import private_files

from . import control
from .control import call, connect_tab as _connect, request

IDLE_LIMIT = 30 * 60  # seconds
SWEEP_EVERY = 60
WAKE_WAIT = 15
SESSIONS = "QORQUT_BROWSER_SESSION_DIRECTORIES"
WATCHED = "watched"
PARKED = "data:text/html;charset=utf-8," + quote("<!--qorqut-idle-tab-->")


def parked_page(title, url):
    return PARKED + quote(
        f"<!doctype html><meta charset=utf-8><title>Idle: {escape(str(title)[:200])}</title>"
        "<body style='font:16px sans-serif;margin:3em'><p>This tab was not used for a while, so its page was unloaded. "
        f"It loads again when the tab is next used.</p><p>{escape(str(url)[:500])}</p>"
        "<p><a href='javascript:history.back()'>Load it again now</a></p>")


def is_parked(url):
    return isinstance(url, str) and url.startswith(PARKED)


def session_directories(environ=os.environ):
    """Where ``agent-browser`` may keep its session files. A supervisor has another home, so its launcher passes these on
    in ``SESSIONS``."""
    places = [Path(f"/run/user/{private_files.user_key()}/agent-browser"), Path.home() / ".agent-browser"]
    if environ.get("XDG_RUNTIME_DIR"):
        places.insert(0, Path(environ["XDG_RUNTIME_DIR"]) / "agent-browser")
    places += [Path(place) for place in environ.get(SESSIONS, "").split(os.pathsep) if os.path.isabs(place)]
    return list(dict.fromkeys(places))


def target_files(session, directories):
    return [directory / f"{session}.target" for directory in (session_directories() if directories is None else directories)]


def _bound_tab(path):
    try:
        tab = json.loads(path.read_bytes()[:4096]).get("targetId")
    except (OSError, ValueError, AttributeError):
        return None
    return tab if isinstance(tab, str) and tab else None


def note_use(session, directories=None):
    """Marks the session's tab as used and returns its ID, or None without one."""
    bound = [(path.stat().st_mtime, path, tab) for path in target_files(session, directories) if (tab := _bound_tab(path))]
    if not bound:
        return None
    _, path, tab = max(bound)
    os.utime(path)
    return tab


def is_new(session, directories=None):
    return not any(path.exists() for path in target_files(session, directories))


def dated(directory):
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        with suppress(OSError):
            yield Path(entry.path), entry.stat().st_mtime


def recent_uses(now, directories=None):
    used = {}
    for directory in session_directories() if directories is None else directories:
        for path, at in dated(directory):
            if path.suffix == ".target" and now - at < IDLE_LIMIT and (tab := _bound_tab(path)):
                used[tab] = max(at, used.get(tab, 0))
    return used


def note_watch(marks, tab):
    marks.mkdir(mode=0o700, exist_ok=True)
    private_files.replace_entry(marks, tab, b"")


def recent_watches(now, marks):
    watched = {}
    for path, at in dated(marks):
        if now - at < IDLE_LIMIT:
            watched[path.name] = at
        else:
            with suppress(OSError):
                path.unlink()
    return watched


def pages(port):
    return [item for item in control.devtools_json(port, "/json/list") if isinstance(item, dict) and item.get("type") == "page"]


def park(port, page, *, connect=_connect):
    """Unloads one tab; False when its page stays, as one with a ``beforeunload`` handler does: asked, ``agent-browser``
    would answer "leave" at once."""
    socket = connect(port, page["id"])
    try:
        call(socket, 1, "Page.enable")
        window = call(socket, 2, "Runtime.evaluate", {"expression": "window"}).get("result", {}).get("objectId")
        listeners = call(socket, 3, "DOMDebugger.getEventListeners", {"objectId": window}).get("listeners") or []
        if any(listener.get("type") == "beforeunload" for listener in listeners):
            return False
        socket.send(request(4, "Page.navigate", {"url": parked_page(page.get("title") or "", page.get("url") or "")}))
        while True:
            reply = json.loads(socket.recv(timeout=10))
            if reply.get("method") == "Page.javascriptDialogOpening":  # from a frame; unanswered it blocks the tab for good
                socket.send(request(5, "Page.handleJavaScriptDialog", {"accept": False}))
            elif reply.get("id") == 4:
                return "error" not in reply and not (reply.get("result") or {}).get("errorText")
    finally:
        socket.close()


def wake(port, tab, wait=WAKE_WAIT, *, connect=_connect, clock=time.monotonic, sleep=time.sleep):
    socket = connect(port, tab)
    try:
        history = call(socket, 1, "Page.getNavigationHistory")
        index, entries = history.get("currentIndex", 0), history.get("entries") or []
        if not 1 <= index < len(entries) or not is_parked(entries[index].get("url")):
            return
        call(socket, 2, "Page.navigateToHistoryEntry", {"entryId": entries[index - 1]["id"]})
        deadline, number = clock() + wait, 2
        while clock() < deadline:
            number += 1
            with suppress(OSError):
                value = call(socket, number, "Runtime.evaluate", {
                    "returnByValue": True, "expression": "document.readyState + ' ' + location.href"}).get("result", {}).get("value")
                if isinstance(value, str) and value.startswith("complete ") and not is_parked(value[9:]):
                    return
            sleep(0.1)
    finally:
        socket.close()


def _port(endpoint):
    try:
        parts = urlsplit(endpoint)
        return parts.port if parts.scheme == "http" and parts.hostname == "127.0.0.1" else None
    except ValueError:
        return None


def before_command(endpoint, session, pinned, *, directories=None, clock=time.monotonic):
    """Marks the session's tab as used and loads it again if it was unloaded. An unpinned session without an open tab will
    take over any open one, so then all are loaded."""
    with suppress(Exception):
        port = _port(endpoint)
        if port is None:
            return
        tab, open_pages = note_use(session, directories), pages(port)
        unknown = not pinned and tab not in [page.get("id") for page in open_pages]
        deadline = clock() + WAKE_WAIT
        for page in open_pages:
            if is_parked(page.get("url")) and (unknown or page.get("id") == tab):
                wake(port, page["id"], max(0, deadline - clock()))


class Sweeper:
    def __init__(self, port, marks=None, *, clock=time.time, uses=recent_uses, list_pages=pages, unload=park):
        self.port, self.clock, self.uses, self.pages, self._unload = port, clock, uses, list_pages, unload
        self.marks, self.since = marks, {}  # tab ID -> (its address, since when)

    def sweep(self):
        now, open_pages, before = self.clock(), self.pages(self.port), self.since
        self.since, idle, failure = {}, {}, None
        for page in open_pages:
            tab, url = page.get("id"), page.get("url")
            known = before.get(tab)
            self.since[tab] = known if known and known[0] == url else (url, now)
            if str(url).startswith(("http://", "https://")) and now - self.since[tab][1] >= IDLE_LIMIT:
                idle[tab] = page
        if not idle:
            return
        used = {*self.uses(now), *(recent_watches(now, self.marks) if self.marks is not None else ())}
        for tab, page in idle.items():
            try:
                if tab in used or self._unload(self.port, page) is not False:
                    continue
            except Exception as error:
                failure = failure or error
            self.since[tab] = (page.get("url"), now)  # asked again after another limit
        if failure:
            raise failure


def watch(port, stop, marks=None):
    sweeper, reported = Sweeper(port, marks), False
    while not stop.wait(SWEEP_EVERY):
        try:
            sweeper.sweep()
        except Exception as error:
            if not reported:
                reported = True
                print(f"Browser supervisor: idle tabs could not be looked at ({type(error).__name__}: {error}). "
                      "It keeps trying; further failures are not logged.", file=sys.stderr)
