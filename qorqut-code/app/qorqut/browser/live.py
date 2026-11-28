"""The owner's live view of an agent's browser: the page as pictures out, pointer and keys in.

It talks to the agent's managed Chrome over that Chrome's own loopback DevTools port and never through ``agent-browser``, so
it opens no tab, holds no browser lock and does not pause the agent: the agent keeps working while the owner watches or
types. Chrome only draws, and gives keyboard focus to, the tab that is in front, and that changes all the time: every agent
on the Shared browser brings its own tab to the front with each command (``agent-browser`` activates the tab it works in).
A watched tab sent to the back stopped sending pictures, so the owner's typing reached the page but never showed, and the
page counted as not focused. So a view brings its tab to the front once and holds Chrome's focus emulation on it for as long
as the view is open: the tab is drawn and focused as if it were in front, whichever tab the agents bring forward. The
emulation belongs to the view's own DevTools connection and ends with it; the agents' tabs are not affected.

The pictures go at the pace of the owner's connection, not the page's. A page that keeps moving (a spinner is enough)
offers a full picture twenty times a second, far more than a slow or distant connection carries; sent regardless, they queue
on the way and the owner sees the page as it was seconds ago, their own typing included. So the dashboard says which
picture it has received, and no more than ``IN_FLIGHT`` are on the way at once: while the connection is busy the newest
picture waits here and replaces the ones before it. The dashboard also says how wide it draws the picture, and Chrome
makes it no wider.

The owner's input does not wait for answers either: the dashboard sends each batch as it happens, numbered, without waiting
for the answer to the one before (over a distant connection that answer takes a whole round trip, and every key showed that
much later). Requests can overtake each other on the way, so a view applies the batches in their numbered order.

Watching is use: a tab with an open view is not unloaded for idleness (``idle_tabs``), and a view opened on a tab that
was unloaded loads its page again, as an agent's next command would.

Nothing here decides who may watch; the HTTP route admits the installation owner only.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import uuid

from qorqut_operations.contracts import DomainError

TAB_ID = re.compile(r"[0-9A-F]{32}")
FRAME_INTERVAL = 1 / 20          # At most this many pictures a second reach the dashboard; Chrome offers up to 60.
JPEG_QUALITY = 70
IN_FLIGHT = 2                    # Pictures sent that the dashboard has not confirmed yet; the next one waits for a confirmation.
CONFIRM_WAIT = 3.0               # Seconds after which an unconfirmed picture no longer holds the next one back.
CONFIRM_POLL = 0.02              # Seconds between looks for a confirmation while a picture waits for one.
MIN_WIDTH, MAX_WIDTH = 200, 8192 # The picture width the dashboard may ask for, in its screen's pixels.
ORDER_WAIT = 1.0                 # Seconds an input batch waits for the ones numbered before it; then it goes on without them.
WATCH_MARK_EVERY = 60            # Seconds between renewals of an open view's "watched" mark; far below the idle limit.
MAX_EVENTS, MAX_TEXT, MAX_KEY = 64, 10000, 64
# The size the watched page is given, in its CSS pixels: the dashboard's stage, within these bounds. Below the minimum a
# page lays out for a phone or hides its buttons; the dashboard then draws the picture smaller instead.
PAGE_MIN, PAGE_MAX = (800, 600), (3840, 2400)
NAVIGATION = {"back", "forward", "reload"}
FIT_WAIT_LOOKS, FIT_WAIT_EVERY = 20, 0.025     # up to half a second for a resized page to take its size
MAX_VIEWS_PER_AGENT, MAX_VIEWS = 4, 16    # Each view holds a DevTools connection, a server thread and a screencast.
MOUSE = {"move": "mouseMoved", "down": "mousePressed", "up": "mouseReleased"}
BUTTONS = {"none", "left", "middle", "right"}

# Chrome on macOS runs a Command-key shortcut in a text field only when the key event names the editing command; the key
# and its modifier alone do nothing there (plain keys and Option shortcuts work as they are). By (Shift held, key).
MAC_COMMANDS = {
    (False, "a"): "selectAll", (False, "z"): "undo", (True, "z"): "redo", (False, "c"): "copy", (False, "x"): "cut",
    (False, "Backspace"): "deleteToBeginningOfLine",
    (False, "ArrowLeft"): "moveToBeginningOfLine", (True, "ArrowLeft"): "moveToBeginningOfLineAndModifySelection",
    (False, "ArrowRight"): "moveToEndOfLine", (True, "ArrowRight"): "moveToEndOfLineAndModifySelection",
    (False, "ArrowUp"): "moveToBeginningOfDocument", (True, "ArrowUp"): "moveToBeginningOfDocumentAndModifySelection",
    (False, "ArrowDown"): "moveToEndOfDocument", (True, "ArrowDown"): "moveToEndOfDocumentAndModifySelection",
}
ALT, CTRL, META, SHIFT = 1, 2, 4, 8

_views, _slots, _lock = {}, {}, threading.Lock()    # _slots: every view being opened or open, by id, to its agent


class Closed(Exception):
    """The tab or its browser is gone."""


def port(runtime, agent_id):
    """The DevTools port of the browser for an agent that uses it. The agent ID only says whose tabs the owner is watching:
    there is one browser."""
    from . import setup
    _, agents = setup.targets(runtime)
    if agent_id not in [agent["agent_id"] for agent in agents]:
        raise DomainError("not_found", "This agent has no browser")
    return shared_port(runtime)


def shared_port(runtime):
    """The DevTools port of the Shared browser, only while it is the exact Chrome its supervisor started."""
    from . import sign_in
    from .agent_browsers import meta_valid, supervisor_state
    meta, directory = sign_in._meta(runtime), sign_in._state(runtime)
    # The port in the record is only a claim: another program may hold it now, and the owner's clicks and keys would go there.
    if not meta_valid(meta, directory.name, directory) or supervisor_state(directory, meta)["state"] != "ready":
        raise DomainError("browser_not_ready", "The browser isn't running. Wait until it shows Ready in Settings, then reconnect.")
    return meta["managed"]["port"]


def tabs(port_):
    """The browser's open pages, as Chrome lists them."""
    from .sign_in import _get_json
    try:
        targets = _get_json(port_, "/json/list")
    except (OSError, ValueError) as error:
        raise DomainError("browser_not_ready", "This agent's browser isn't running") from error
    return [{"id": item["id"], "title": str(item.get("title") or "")[:300], "url": str(item.get("url") or "")[:2000]}
            for item in targets if isinstance(item, dict) and item.get("type") == "page" and TAB_ID.fullmatch(str(item.get("id")))]


def _choice(event, name, allowed, default=None):
    """The event's ``name`` when it is one of ``allowed``. A JSON list or object is refused here, not hashed (TypeError)."""
    value = event.get(name, default)
    if not isinstance(value, str) or value not in allowed:
        raise DomainError("validation_error", "Browser input is invalid")
    return value


def _number(event, name, low, high):
    value = event.get(name, 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise DomainError("validation_error", "Browser input is invalid")
    return value


def _text(event, name, limit):
    value = event.get(name, "")
    if not isinstance(value, str) or len(value) > limit:
        raise DomainError("validation_error", "Browser input is invalid")
    return value


def command(event):
    """One input event from the dashboard as a DevTools ``(method, params)``. Coordinates are CSS pixels of the page."""
    if not isinstance(event, dict):
        raise DomainError("validation_error", "Browser input is invalid")
    kind, modifiers = event.get("type"), int(_number(event, "modifiers", 0, 15))
    if isinstance(kind, str) and kind in {"mouse", "wheel"}:
        params = {"x": _number(event, "x", 0, 32768), "y": _number(event, "y", 0, 32768), "modifiers": modifiers}
        if kind == "wheel":
            return "Input.dispatchMouseEvent", {**params, "type": "mouseWheel", "deltaX": _number(event, "dx", -10000, 10000),
                                                "deltaY": _number(event, "dy", -10000, 10000)}
        action, button = _choice(event, "action", MOUSE), _choice(event, "button", BUTTONS, "none")
        return "Input.dispatchMouseEvent", {**params, "type": MOUSE[action], "button": button,
                                            "buttons": int(_number(event, "buttons", 0, 31)),
                                            "clickCount": int(_number(event, "clicks", 0, 3))}
    if kind == "key":
        action = _choice(event, "action", {"down", "up"})
        text, code = _text(event, "text", 8), int(_number(event, "keyCode", 0, 255))
        params = {"key": _text(event, "key", MAX_KEY), "code": _text(event, "code", MAX_KEY), "modifiers": modifiers,
                  "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code}
        if action == "up":
            return "Input.dispatchKeyEvent", {**params, "type": "keyUp"}
        # A key that types a character carries it; any other key (arrows, Enter with a modifier, shortcuts) is a raw key.
        if text:
            return "Input.dispatchKeyEvent", {**params, "type": "keyDown", "text": text}
        return "Input.dispatchKeyEvent", {**params, "type": "rawKeyDown", **_mac_command(params["key"], modifiers)}
    if kind == "text":
        text = _text(event, "text", MAX_TEXT)
        if not text:
            raise DomainError("validation_error", "Browser input is invalid")
        return "Input.insertText", {"text": text}
    raise DomainError("validation_error", "Browser input is invalid")


def _mac_command(key, modifiers, platform=None):
    """The editing command a Command-key shortcut needs spelled out, as extra key event parameters. The browser runs on
    this computer, so this computer's system decides."""
    if (platform or sys.platform) != "darwin" or modifiers & (ALT | CTRL | META) != META:
        return {}
    name = MAC_COMMANDS.get((bool(modifiers & SHIFT), key.lower() if len(key) == 1 else key))
    return {"commands": [name]} if name else {}


def picture_width(value):
    """The width the dashboard draws the picture at, as a number, or None when it gave none. The stream's address carries
    it as digits."""
    if value is None:
        return None
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 5:
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not MIN_WIDTH <= value <= MAX_WIDTH:
        raise DomainError("validation_error", "Browser picture width is invalid")
    return value


def _connect(port_, tab_id):
    from websockets.sync.client import connect
    return connect(f"ws://127.0.0.1:{port_}/devtools/page/{tab_id}", proxy=None, max_size=None, open_timeout=5, close_timeout=2)


class View:
    """One open stream of one tab. ``next`` is called by the stream's own thread; ``send`` by any request thread."""

    def __init__(self, agent_id, port_, tab_id, *, marks=None, width=None, page=None, connect=_connect, clock=time.monotonic,
                 fit=None):
        self.agent_id, self.tab_id, self.id = agent_id, tab_id, str(uuid.uuid4())
        width = picture_width(width)
        with _lock:     # The slot is taken before the connection is made, so concurrent requests cannot all pass the check.
            if len(_slots) >= MAX_VIEWS or sum(1 for owner in _slots.values() if owner == agent_id) >= MAX_VIEWS_PER_AGENT:
                raise DomainError("busy", "Too many browser views are open. Close one (another Browser tab or window of the "
                                          "dashboard) and reconnect.")
            _slots[self.id] = agent_id
        self._sent_at, self._held = None, None
        # Pictures are numbered as they are sent. ``_paced`` is set by the dashboard's first confirmation: a dashboard page
        # from before confirmations existed never sends one, and is sent pictures as it always was.
        self._number, self._confirmed, self._paced, self._width = 0, 0, False, width
        self._turn, self._order = threading.Condition(), 1      # the number of the next input batch to apply
        self._clock, self._calls, self._write = clock, 0, threading.Lock()
        self._marks, self._marked_at = marks, None
        self._port, self._fit, self._page, self._window = port_, fit or fit_window, None, None
        try:
            self._socket = connect(port_, tab_id)
        except Exception as error:
            self.close()
            raise DomainError("browser_not_ready", "This tab could not be opened. It may have been closed.") from error
        self._watching()
        try:
            self._call("Page.bringToFront")
            self._call("Emulation.setFocusEmulationEnabled", {"enabled": True})     # stays drawn and focused when sent back
            self.resize(page, restart=False)      # before the first picture, so that one already has the new size
            self._call("Page.startScreencast", self._screencast())
        except Closed as error:
            self.close()
            raise DomainError("browser_not_ready", "This tab could not be opened. It may have been closed.") from error
        with _lock:
            _views[self.id] = self

    def _call(self, method, params=None):
        try:
            with self._write:
                self._calls += 1
                self._socket.send(json.dumps({"id": self._calls, "method": method, "params": params or {}}))
        except Exception as error:
            raise Closed() from error

    def _watching(self):
        """Renew the mark that keeps this tab from being unloaded as idle (``idle_tabs.note_watch``) when it is due. The
        view goes on without it: at worst the tab is unloaded and the owner sees that page's link to load it again."""
        now = self._clock()
        if self._marks is None or (self._marked_at is not None and now - self._marked_at < WATCH_MARK_EVERY):
            return
        self._marked_at = now
        from . import idle_tabs
        try:
            idle_tabs.note_watch(self._marks, self.tab_id)
        except OSError:
            pass

    def _screencast(self):
        """What Chrome is asked for: the page no wider than the dashboard draws it. Chrome never enlarges it."""
        return {"format": "jpeg", "quality": JPEG_QUALITY, **({"maxWidth": self._width} if self._width else {})}

    def _picture(self, params):
        metadata = params.get("metadata") or {}
        return {"data": params.get("data"), "width": metadata.get("deviceWidth"), "height": metadata.get("deviceHeight")}

    def _release(self):
        """Show the newest picture that arrived too soon after the last one shown, or while the connection was busy."""
        picture, self._held, self._sent_at = self._held, None, self._clock()
        self._number += 1
        return {**picture, "n": self._number}

    def _busy(self, now):
        """Whether the dashboard still has to confirm earlier pictures before another is sent to it."""
        return self._paced and self._number - self._confirmed >= IN_FLIGHT and now - self._sent_at < CONFIRM_WAIT

    def resize(self, page, restart=True):
        """Give the watched page this size (``page_size``), by sizing the window its tab is in. The window gets its own size
        back when the last view of it closes. A size that cannot be set leaves the page as it was: the dashboard still fits
        the picture to the stage. A page that stands still sends no picture of itself at its new size, and the dashboard
        maps the pointer by the size of the last picture, so the pictures start again (``restart``)."""
        page = page_size(page)
        if page is None or page == self._page:
            return
        try:
            window = self._fit(self._port, self.tab_id, *page)
        except Exception:
            return
        self._page = page
        if window is not None and self._window is None:
            self._window = window
            _hold_window(window, self.id)
        if restart:
            self._call("Page.stopScreencast")
            self._call("Page.startScreencast", self._screencast())

    def confirm(self, number, width=None, page=None):
        """The dashboard has received picture ``number`` and every one before it, and draws the picture ``width`` wide (given
        only when that changed). Chrome takes a new width only with a new screencast; it then sends the page afresh.
        ``page`` is the stage's new size in CSS pixels, for the page itself (``resize``)."""
        if isinstance(number, bool) or not isinstance(number, int) or number < 0:
            raise DomainError("validation_error", "Browser picture number is invalid")
        width = picture_width(width)
        page = page_size(page)
        if page is not None:
            try:
                self.resize(page, restart=width is None or width == self._width)    # a new width restarts them below
            except Closed as error:
                raise DomainError("browser_not_ready", "This tab is closed") from error
        self._paced = True
        self._confirmed = max(self._confirmed, min(number, self._number))
        if width is not None and width != self._width:
            self._width = width
            try:
                self._call("Page.stopScreencast")
                self._call("Page.startScreencast", self._screencast())
            except Closed as error:
                raise DomainError("browser_not_ready", "This tab is closed") from error

    def next(self, timeout):
        """The next picture to show as ``{"data", "width", "height"}``, or None when none arrived within ``timeout`` seconds.

        Every picture is acknowledged, since Chrome sends the next one only after that. A picture arriving faster than the
        dashboard's rate, or while the dashboard has not confirmed the ones before it (``_busy``), is acknowledged and held,
        the newest one only: when the page then stands still no more come, and dropping it for good would leave the owner a
        stale picture. It is shown when the interval has passed or this call's wait ends, and never while the connection
        is busy: then this returns None after a short look, and the next call goes on waiting."""
        self._watching()               # here, not on a picture: a page that stands still sends none while it is watched
        deadline = self._clock() + timeout
        while True:
            now = self._clock()
            wait, busy = deadline - now, False
            if self._held is not None:
                busy = self._busy(now)
                if busy:
                    wait = min(wait, CONFIRM_POLL)      # a confirmation arrives on another thread and cannot end the wait
                elif now - self._sent_at >= FRAME_INTERVAL:
                    return self._release()
                else:
                    wait = min(wait, self._sent_at + FRAME_INTERVAL - now)
            if wait <= 0:
                return None if self._held is None or busy else self._release()
            try:
                message = json.loads(self._socket.recv(timeout=wait))
            except TimeoutError:
                return None if self._held is None or busy else self._release()
            except Exception as error:
                raise Closed() from error
            if message.get("method") in {"Inspector.detached", "Inspector.targetCrashed"}:
                raise Closed()
            if message.get("method") != "Page.screencastFrame":
                continue
            params = message.get("params") or {}
            self._call("Page.screencastFrameAck", {"sessionId": params.get("sessionId")})
            self._held = self._picture(params)
            now = self._clock()
            if self._sent_at is None or (now - self._sent_at >= FRAME_INTERVAL and not self._busy(now)):
                return self._release()

    def send(self, events, order=None):
        """Give the page these input events. ``order`` is the batch's place among this view's batches, from 1: batches reach
        the page in that order whatever order their requests arrive in. A batch whose predecessor never comes waits
        ``ORDER_WAIT`` and then goes on; one that comes after its successors is applied late rather than lost. A batch
        without a number (a dashboard page from before numbering) is applied as it arrives."""
        if not isinstance(events, list) or not 0 < len(events) <= MAX_EVENTS:
            raise DomainError("validation_error", "Browser input is invalid")
        if order is not None and (isinstance(order, bool) or not isinstance(order, int) or order < 1):
            raise DomainError("validation_error", "Browser input is invalid")
        with self._turn:
            if order is not None:
                self._turn.wait_for(lambda: order <= self._order, ORDER_WAIT)
            try:
                commands = [command(event) for event in events]      # all checked before any reaches the page
                self._watching()
                for method, params in commands:
                    self._call(method, params)
            except Closed as error:
                raise DomainError("browser_not_ready", "This tab is closed") from error
            finally:
                if order is not None and order >= self._order:       # refused or not, its turn is over
                    self._order = order + 1
                    self._turn.notify_all()

    def close(self):
        with _lock:
            _views.pop(self.id, None)
            _slots.pop(self.id, None)
        try:
            self._socket.close()      # Chrome ends the screencast with the connection
        except Exception:
            pass
        window, self._window = getattr(self, "_window", None), None
        if window is not None:
            _release_window(window, self.id, self._port)


def view(agent_id, view_id):
    """The open stream ``view_id`` of this agent."""
    with _lock:
        found = _views.get(view_id) if isinstance(view_id, str) else None
    if found is None or found.agent_id != agent_id:
        raise DomainError("not_found", "This browser view is closed. Reopen the Browser tab.")
    return found


def open_view(runtime, agent_id, tab_id, width=None, page=None):
    """Open a view of one listed tab, its picture no wider than ``width`` when the dashboard gave one. A tab that was
    unloaded for idleness gets its page back first, without waiting for it, so the owner sees it load. When that fails the
    view shows the unloaded tab's own page, whose link does the same."""
    from . import idle_tabs, sign_in
    width, page = picture_width(width), page_size(page)
    port_ = port(runtime, agent_id)
    listed = [tab for tab in tabs(port_) if tab["id"] == tab_id]
    if not listed:
        raise DomainError("not_found", "This tab is closed")
    if idle_tabs.is_parked(listed[0].get("url")):
        try:
            idle_tabs.wake(port_, tab_id, 0)
        except Exception:
            pass
    return View(agent_id, port_, tab_id, marks=sign_in._state(runtime) / idle_tabs.WATCHED, width=width, page=page), port_


def page_size(value):
    """The size the dashboard asks the page to have, ``[width, height]`` in CSS pixels, as a ``(width, height)`` within
    ``PAGE_MIN`` and ``PAGE_MAX``; None when it asked for none. A stage smaller than the minimum gets the minimum: the
    dashboard then draws the picture smaller, never cut off."""
    if value is None:
        return None
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= 32768 for item in value)):
        raise DomainError("validation_error", "Browser page size is invalid")
    return tuple(min(max(item, low), high) for item, low, high in zip(value, PAGE_MIN, PAGE_MAX))


# The windows whose size a view changed: window id -> {"bounds": its size before, "views": the views that hold it}.
_windows = {}


def _hold_window(window, view_id):
    window_id, bounds = window
    with _lock:
        _windows.setdefault(window_id, {"bounds": bounds, "views": set()})["views"].add(view_id)


def _release_window(window, view_id, port_, *, connect=None):
    """The view ``view_id`` no longer needs its window's size; the last one to go gives the window its size back, so the
    agents' pages and screenshots are as they were before the owner watched."""
    window_id, _ = window
    with _lock:
        held = _windows.get(window_id)
        if held is None:
            return
        held["views"].discard(view_id)
        if held["views"]:
            return
        del _windows[window_id]
    try:
        _on_tab(port_, None, lambda call: call("Browser.setWindowBounds", {"windowId": window_id, "bounds": held["bounds"]}),
                connect=connect or _browser_connect)
    except Exception:
        pass


def _browser_connect(port_, _tab=None):
    """A DevTools connection to the browser itself (not to one tab), for what concerns windows and tabs as a whole."""
    from websockets.sync.client import connect
    from .sign_in import _get_json
    address = _get_json(port_, "/json/version").get("webSocketDebuggerUrl", "")
    if not isinstance(address, str) or not address.startswith(f"ws://127.0.0.1:{port_}/devtools/browser/"):
        raise OSError("The browser gave no DevTools address")
    return connect(address, proxy=None, max_size=None, open_timeout=5, close_timeout=2)


def _on_tab(port_, tab_id, work, *, connect=_connect):
    """Run ``work(call)`` on a connection of its own to the tab (or the browser, with ``_browser_connect``), where
    ``call(method, params)`` waits for the answer. A view's own connection is read by its stream, so it cannot wait for one."""
    from .idle_tabs import _call
    socket, numbers = connect(port_, tab_id), iter(range(1, 1000))
    try:
        return work(lambda method, params=None: _call(socket, next(numbers), method, params))
    finally:
        try:
            socket.close()
        except Exception:
            pass


def fit_window(port_, tab_id, width, height, *, connect=_connect):
    """Size the window of tab ``tab_id`` so that its page is ``width`` x ``height`` CSS pixels, and return ``(window id,
    the window's bounds before)``. A headless window still counts room for a toolbar it does not draw, so the window is
    made larger than the page by what it has now beyond its page."""
    def work(call):
        found = call("Browser.getWindowForTarget")
        window_id, bounds = found["windowId"], found["bounds"]
        viewport = call("Page.getLayoutMetrics").get("cssLayoutViewport") or {}
        extra_width = max(0, bounds.get("width", 0) - int(viewport.get("clientWidth") or bounds.get("width", 0)))
        extra_height = max(0, bounds.get("height", 0) - int(viewport.get("clientHeight") or bounds.get("height", 0)))
        if bounds.get("windowState", "normal") != "normal":
            call("Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": "normal"}})
        call("Browser.setWindowBounds", {"windowId": window_id,
                                         "bounds": {"width": width + extra_width, "height": height + extra_height}})
        for _ in range(FIT_WAIT_LOOKS):         # the page takes its new size a moment later; the next picture must have it
            viewport = call("Page.getLayoutMetrics").get("cssLayoutViewport") or {}
            if (viewport.get("clientWidth"), viewport.get("clientHeight")) == (width, height):
                break
            time.sleep(FIT_WAIT_EVERY)
        before = {key: bounds[key] for key in ("left", "top", "width", "height") if key in bounds}
        return window_id, before
    return _on_tab(port_, tab_id, work, connect=connect)


def _listed(port_, tab_id):
    if not isinstance(tab_id, str) or not TAB_ID.fullmatch(tab_id):
        raise DomainError("validation_error", "Browser tab is invalid")
    if tab_id not in [tab["id"] for tab in tabs(port_)]:
        raise DomainError("not_found", "This tab is closed")


def navigate(runtime, agent_id, tab_id, action, *, connect=_connect):
    """The owner's Back, Forward or Reload on one tab. Back and Forward at the end of the tab's history do nothing."""
    if not isinstance(action, str) or action not in NAVIGATION:
        raise DomainError("validation_error", "Browser navigation must be back, forward or reload")
    port_ = port(runtime, agent_id)
    _listed(port_, tab_id)

    def work(call):
        if action == "reload":
            call("Page.reload")
            return {"moved": True}
        history = call("Page.getNavigationHistory")
        entries, index = history.get("entries") or [], history.get("currentIndex", 0)
        target = index - 1 if action == "back" else index + 1
        if not 0 <= target < len(entries):
            return {"moved": False}
        call("Page.navigateToHistoryEntry", {"entryId": entries[target]["id"]})
        return {"moved": True}
    try:
        return {"tab": tab_id, "action": action, **_on_tab(port_, tab_id, work, connect=connect)}
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise DomainError("browser_not_ready", "This tab did not answer. It may have been closed.") from error


def close_tab(runtime, agent_id, tab_id, *, connect=_browser_connect):
    """Close one tab of the browser for good, as closing it in Chrome does. The agent that used it is told ``tab_gone``
    at its next command and opens another."""
    port_ = port(runtime, agent_id)
    _listed(port_, tab_id)
    try:
        result = _on_tab(port_, None, lambda call: call("Target.closeTarget", {"targetId": tab_id}), connect=connect)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise DomainError("browser_not_ready", "The browser did not close this tab.") from error
    if result.get("success") is False:
        raise DomainError("browser_not_ready", "The browser did not close this tab.")
    return {"tab": tab_id, "closed": True}


def owners(runtime):
    """``{tab id: agent name}`` for the tabs an agent's browser session is bound to. Each command an agent runs uses a
    session folder ``browser-turns/<agent>/<handle>/work/browser/<session>``, and ``agent-browser`` keeps the tab the
    session is bound to in ``<session>.target`` (``idle_tabs``). A tab nobody's session holds (one the owner or a website
    opened) is not listed."""
    from . import idle_tabs, setup
    try:
        _, agents = setup.targets(runtime)
    except Exception:
        return {}
    root, places, found = runtime.paths.runtime / "browser-turns", idle_tabs.session_directories(), {}
    for agent in agents:
        try:
            sessions = {path.name for path in (root / agent["agent_id"]).glob("*/work/browser/qorqut-*")}
        except OSError:
            continue
        for session in sessions:
            for place in places:
                path = place / f"{session}.target"
                tab = idle_tabs._bound_tab(path)
                if tab is None:
                    continue
                try:
                    at = path.stat().st_mtime
                except OSError:
                    continue
                if tab not in found or found[tab][0] < at:
                    found[tab] = (at, agent["name"])
    return {tab: name for tab, (_, name) in found.items()}


def labelled(runtime, listed):
    """The tabs as ``tabs`` lists them, each with the ``agent`` whose session uses it, when one does."""
    names = owners(runtime)
    return [{**tab, **({"agent": names[tab["id"]]} if tab["id"] in names else {})} for tab in listed]
