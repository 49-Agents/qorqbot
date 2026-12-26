import json, re, threading, time, uuid
from contextlib import suppress

from qorqut_operations.contracts import DomainError
from qorqut_system import platform as _platform

from . import agent_browsers, control, idle_tabs, setup, sign_in
from .control import request

FRAME_INTERVAL = 1 / 20  # seconds
JPEG_QUALITY = 70
CONFIRM_WAIT = 3.0  # seconds after which an unconfirmed picture no longer holds the next one back
MIN_WIDTH, MAX_WIDTH = 200, 8192
ORDER_WAIT = 1.0  # seconds an input batch waits for the ones numbered before it
WATCH_MARK_EVERY = 60  # seconds
MAX_TEXT = 10000
MAX_VIEWS_PER_AGENT, MAX_VIEWS = 4, 16
# Chrome on macOS runs a Command-key shortcut only when the key event names its editing command. By (Shift held, key).
MAC_COMMANDS = {
    (False, "a"): "selectAll", (False, "z"): "undo", (True, "z"): "redo", (False, "c"): "copy", (False, "x"): "cut",
    (False, "Backspace"): "deleteToBeginningOfLine",
    **{(shift, "Arrow" + key): move + "AndModifySelection" * shift for shift in (False, True) for key, move in (
        ("Left", "moveToBeginningOfLine"), ("Right", "moveToEndOfLine"),
        ("Up", "moveToBeginningOfDocument"), ("Down", "moveToEndOfDocument"))},
}

_views, _slots, _lock = {}, {}, threading.Lock()  # by view ID: open views; agents, also of views being opened


class Closed(Exception):
    pass


def port(runtime, agent_id):
    if agent_id not in [agent["agent_id"] for agent in setup.targets(runtime)[1]]:
        raise DomainError("not_found", "This agent has no browser")
    return shared_port(runtime)


def shared_port(runtime):
    # Another program may hold the recorded port now, and would get the owner's clicks and keys.
    meta, directory = sign_in._meta(runtime), sign_in._state(runtime)
    if (not agent_browsers.meta_valid(meta, directory.name, directory)
            or agent_browsers.supervisor_state(directory, meta)["state"] != "ready"):
        raise DomainError("browser_not_ready", "The browser isn't running. Wait until it shows Ready in Settings, then reconnect.")
    return meta["managed"]["port"]


def tabs(port_):
    try:
        targets = control.devtools_json(port_, "/json/list")
    except (OSError, ValueError) as error:
        raise DomainError("browser_not_ready", "This agent's browser isn't running") from error
    return [{"id": item["id"], "title": str(item.get("title") or "")[:300], "url": str(item.get("url") or "")[:2000]}
            for item in targets if isinstance(item, dict) and item.get("type") == "page" and re.fullmatch("[0-9A-F]{32}", str(item.get("id")))]


def require(valid, message="Browser input is invalid"):
    if not valid:
        raise DomainError("validation_error", message)


def command(event):
    """A DevTools ``(method, params)``; coordinates are CSS pixels of the page."""
    require(isinstance(event, dict))

    def number(name, high, low=0):
        value = event.get(name, 0)
        require(type(value) in (int, float) and low <= value <= high)
        return value

    def text(name, limit):
        value = event.get(name, "")
        require(isinstance(value, str) and len(value) <= limit)
        return value

    def choice(name, allowed, default=None):
        value = event.get(name, default)
        require(isinstance(value, str) and value in allowed)
        return value

    kind, modifiers = event.get("type"), int(number("modifiers", 15))
    if kind in ("mouse", "wheel"):
        method = "Input.dispatchMouseEvent"
        params = {"x": number("x", 32768), "y": number("y", 32768), "modifiers": modifiers}
        if kind == "wheel":
            return method, {**params, "type": "mouseWheel", "deltaX": number("dx", 10000, -10000),
                            "deltaY": number("dy", 10000, -10000)}
        kinds = {"move": "mouseMoved", "down": "mousePressed", "up": "mouseReleased"}
        return method, {**params, "type": kinds[choice("action", kinds)],
                        "button": choice("button", ("none", "left", "middle", "right"), "none"),
                        "buttons": int(number("buttons", 31)), "clickCount": int(number("clicks", 3))}
    if kind == "key":
        action, typed, code = choice("action", ("down", "up")), text("text", 8), int(number("keyCode", 255))
        params = {"key": text("key", 64), "code": text("code", 64), "modifiers": modifiers,
                  "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code}
        return "Input.dispatchKeyEvent", {**params, **(
            {"type": "keyUp"} if action == "up" else {"type": "keyDown", "text": typed} if typed else
            {"type": "rawKeyDown", **mac_command(params["key"], modifiers)})}
    require(kind == "text" and event.get("text"))
    return "Input.insertText", {"text": text("text", MAX_TEXT)}


def mac_command(key, modifiers):  # Alt 1, Ctrl 2, Command 4, Shift 8
    if _platform.family() != "mac" or modifiers & 7 != 4:
        return {}
    name = MAC_COMMANDS.get((bool(modifiers & 8), key.lower() if len(key) == 1 else key))
    return {"commands": [name]} if name else {}


def picture_width(value):
    if value is None:
        return None
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 5:
        value = int(value)
    require(type(value) is int and MIN_WIDTH <= value <= MAX_WIDTH, "Browser picture width is invalid")
    return value


class View:
    """Only the stream's own thread calls ``next``; ``send`` and ``confirm`` come from any."""

    def __init__(self, agent_id, port_, tab_id, *, marks=None, width=None, connect=control.connect_tab, clock=time.monotonic):
        self.agent_id, self.tab_id, self.id = agent_id, tab_id, str(uuid.uuid4())
        self.width, self.marks, self.clock = picture_width(width), marks, clock
        with _lock:  # the slot is taken before connecting, so that concurrent requests cannot all pass
            if len(_slots) >= MAX_VIEWS or list(_slots.values()).count(agent_id) >= MAX_VIEWS_PER_AGENT:
                raise DomainError("busy", "Too many browser views are open. Close one (another Browser tab or window of the "
                                          "dashboard) and reconnect.")
            _slots[self.id] = agent_id
        self.held, self.sent_at, self.marked_at = None, float("-inf"), float("-inf")
        # Paced from the first confirmation on: a dashboard page from before confirmations never sends one.
        self.number, self.confirmed, self.paced = 0, 0, False
        self.turn, self.order = threading.Condition(), 1  # number of the next input batch
        self.calls, self.write = 0, threading.Lock()
        try:
            self.socket = connect(port_, tab_id)
            self.watching()
            self.call("Page.bringToFront")
            # Keeps the tab drawn and focused when an agent brings another one forward.
            self.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
            self.start_screencast()
        except Exception as error:
            self.close()
            raise DomainError("browser_not_ready", "This tab could not be opened. It may have been closed.") from error
        with _lock:
            _views[self.id] = self

    def call(self, method, params=None):
        try:
            with self.write:
                self.calls += 1
                self.socket.send(request(self.calls, method, params))
        except Exception as error:
            raise Closed() from error

    def watching(self):
        now = self.clock()
        if self.marks is not None and now - self.marked_at >= WATCH_MARK_EVERY:
            self.marked_at = now
            with suppress(OSError):
                idle_tabs.note_watch(self.marks, self.tab_id)

    def start_screencast(self):
        self.call("Page.startScreencast", {"format": "jpeg", "quality": JPEG_QUALITY,
                                            **({"maxWidth": self.width} if self.width else {})})

    def confirm(self, number, width=None):
        require(type(number) is int and number >= 0, "Browser picture number is invalid")
        width = picture_width(width)
        self.paced = True
        self.confirmed = max(self.confirmed, min(number, self.number))
        if width is not None and width != self.width:
            self.width = width
            try:
                self.call("Page.stopScreencast")
                self.start_screencast()
            except Closed as error:
                raise DomainError("browser_not_ready", "This tab is closed") from error

    def next(self, timeout):
        """None after ``timeout`` seconds, sooner while the dashboard has to confirm earlier pictures. A picture that comes
        too soon is held until it may be shown or a newer one replaces it."""
        self.watching()
        deadline = self.clock() + timeout
        while True:
            now = self.clock()
            wait, ready = deadline - now, self.held is not None
            if ready:
                since = now - self.sent_at
                if self.paced and self.number - self.confirmed >= 2 and since < CONFIRM_WAIT:
                    ready, wait = False, min(wait, 0.02)
                else:
                    wait = min(wait, 0 if since >= FRAME_INTERVAL else self.sent_at + FRAME_INTERVAL - now)
            try:
                if wait <= 0:
                    raise TimeoutError
                message = json.loads(self.socket.recv(timeout=wait))
            except TimeoutError:
                if not ready:
                    return None
                picture, self.held, self.sent_at = self.held, None, self.clock()
                self.number += 1
                return {**picture, "n": self.number}
            except Exception as error:
                raise Closed() from error
            if message.get("method") in ("Inspector.detached", "Inspector.targetCrashed"):
                raise Closed()
            if message.get("method") == "Page.screencastFrame":
                params = message.get("params") or {}
                self.call("Page.screencastFrameAck", {"sessionId": params.get("sessionId")})
                metadata = params.get("metadata") or {}
                self.held = {"data": params.get("data"), "width": metadata.get("deviceWidth"),
                              "height": metadata.get("deviceHeight")}

    def send(self, events, order=None):
        """``order`` numbers a view's batches from 1, because their requests can overtake each other."""
        require(isinstance(events, list) and 0 < len(events) <= 64)
        require(order is None or type(order) is int and order >= 1)
        with self.turn:
            if order is not None:
                self.turn.wait_for(lambda: order <= self.order, ORDER_WAIT)
            try:
                commands = [command(event) for event in events]  # all checked before any reaches the page
                self.watching()
                for method, params in commands:
                    self.call(method, params)
            except Closed as error:
                raise DomainError("browser_not_ready", "This tab is closed") from error
            finally:
                if order is not None and order >= self.order:
                    self.order = order + 1
                    self.turn.notify_all()

    def close(self):
        with _lock:
            _views.pop(self.id, None)
            _slots.pop(self.id, None)
        with suppress(Exception):
            self.socket.close()


def view(agent_id, view_id):
    with _lock:
        found = _views.get(view_id) if isinstance(view_id, str) else None
    if found is None or found.agent_id != agent_id:
        raise DomainError("not_found", "This browser view is closed. Reopen the Browser tab.")
    return found


def open_view(runtime, agent_id, tab_id, width=None):
    width, port_ = picture_width(width), port(runtime, agent_id)
    tab = next((tab for tab in tabs(port_) if tab["id"] == tab_id), None)
    if tab is None:
        raise DomainError("not_found", "This tab is closed")
    if idle_tabs.is_parked(tab.get("url")):
        with suppress(Exception):
            idle_tabs.wake(port_, tab_id, 0)
    return View(agent_id, port_, tab_id, marks=sign_in._state(runtime) / idle_tabs.WATCHED, width=width), port_
