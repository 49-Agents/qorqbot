"""The owner's live view of an agent's browser: which tabs it lists, what reaches the page, and when a stream ends."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError
from qorqut.browser import agent_browsers, idle_tabs, live, setup, sign_in

AGENT = "11111111-1111-4111-8111-111111111111"
TAB = "C3016B049B49B2E2FBC864793BBCF652"


class Socket:
    """Chrome's side of one DevTools connection: scripted messages in, sent commands recorded."""

    def __init__(self, incoming=()):
        self.incoming, self.sent, self.closed = list(incoming), [], False

    def send(self, text):
        if self.closed:
            raise ConnectionError("closed")
        self.sent.append(json.loads(text))

    def recv(self, timeout=None):
        if not self.incoming:
            raise TimeoutError()
        message = self.incoming.pop(0)
        if isinstance(message, Exception):
            raise message
        if callable(message):          # something happens while the page is being waited on, and may deliver a message
            message = message()
        return json.dumps(message)

    def close(self):
        self.closed = True

    def methods(self):
        return [item["method"] for item in self.sent]


def frame(number, width=1280, height=800):
    return {"method": "Page.screencastFrame", "params": {"data": f"jpeg-{number}", "sessionId": number,
                                                         "metadata": {"deviceWidth": width, "deviceHeight": height}}}


class ViewTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.addCleanup(live._views.clear)
        self.addCleanup(live._slots.clear)

    def open(self, incoming=(), marks=None, width=None):
        self.socket = Socket(incoming)
        view = live.View(AGENT, 20400, TAB, marks=marks, width=width, connect=lambda _port, _tab: self.socket, clock=lambda: self.now)
        self.addCleanup(view.close)
        return view

    def test_opening_brings_the_tab_forward_keeps_it_drawn_and_focused_and_starts_the_pictures(self):
        self.open()
        self.assertEqual(self.socket.methods(), ["Page.bringToFront", "Emulation.setFocusEmulationEnabled", "Page.startScreencast"])
        # Agents bring their own tabs to the front with every command; without this the watched tab stopped sending pictures.
        self.assertEqual(self.socket.sent[1]["params"], {"enabled": True})
        self.assertEqual(self.socket.sent[2]["params"], {"format": "jpeg", "quality": live.JPEG_QUALITY})

    def test_a_tab_that_cannot_be_reached_is_reported_and_leaves_no_view(self):
        def refuse(_port, _tab):
            raise OSError("no such tab")
        with self.assertRaises(DomainError) as refused:
            live.View(AGENT, 20400, TAB, connect=refuse)
        self.assertEqual(refused.exception.code, "browser_not_ready")
        self.assertEqual(live._views, {})

    def test_each_picture_is_acknowledged_and_returned_with_the_page_size(self):
        view = self.open([{"id": 1, "result": {}}, frame(7, 1000, 600)])
        self.assertEqual(view.next(1), {"data": "jpeg-7", "width": 1000, "height": 600, "n": 1})
        self.assertEqual(self.socket.sent[-1], {"id": 4, "method": "Page.screencastFrameAck", "params": {"sessionId": 7}})

    def test_pictures_faster_than_the_dashboard_rate_are_acknowledged_and_only_the_newest_is_kept(self):
        view = self.open([frame(1), frame(2), frame(3)])
        self.assertEqual(view.next(1)["data"], "jpeg-1")
        self.assertEqual(view.next(1)["data"], "jpeg-3")                            # 2 and 3 came at the same instant: 2 is dropped
        self.assertEqual(self.socket.methods().count("Page.screencastFrameAck"), 3)
        self.assertIsNone(view.next(1))                                             # nothing is shown twice
        self.now += live.FRAME_INTERVAL
        self.socket.incoming.append(frame(4))
        self.assertEqual(view.next(1)["data"], "jpeg-4")

    def test_the_last_picture_of_a_burst_is_shown_when_the_page_then_stands_still(self):
        # The owner must not keep a stale picture: the held one is shown once the interval has passed, before the wait ends.
        def later():
            self.now += live.FRAME_INTERVAL
            return {"id": 9, "result": {}}
        view = self.open([frame(1), frame(2), later])
        self.assertEqual(view.next(1)["data"], "jpeg-1")
        self.assertEqual(view.next(1)["data"], "jpeg-2")
        self.assertIsNone(view.next(1))

    def test_a_held_picture_is_shown_when_the_wait_ends_even_if_the_interval_has_not_passed(self):
        view = self.open([frame(1), frame(2)])
        view.next(1)
        self.assertEqual(view.next(0.01)["data"], "jpeg-2")

    def shown(self, view, number):
        """The page changes and the stream asks for the next picture, one interval after the last."""
        self.now += live.FRAME_INTERVAL
        self.socket.incoming.append(frame(number))
        return view.next(1)

    def test_a_dashboard_that_never_confirms_a_picture_is_sent_every_one_as_before(self):
        # A dashboard page loaded before confirmations existed: nothing may wait for a word it never sends.
        view = self.open([frame(1)])
        self.assertEqual(view.next(1)["n"], 1)
        self.assertEqual([self.shown(view, number)["n"] for number in (2, 3, 4, 5)], [2, 3, 4, 5])

    def test_once_the_dashboard_confirms_pictures_only_two_are_on_their_way_and_the_newest_waits_for_room(self):
        view = self.open([frame(1)])
        self.assertEqual(view.next(1)["n"], 1)
        view.confirm(1)
        self.assertEqual((self.shown(view, 2)["n"], self.shown(view, 3)["n"]), (2, 3))      # 2 and 3 are on their way
        self.assertIsNone(self.shown(view, 4))
        self.assertIsNone(self.shown(view, 5))
        self.assertEqual(self.socket.methods().count("Page.screencastFrameAck"), 5)       # Chrome is still answered, so it goes on
        view.confirm(2)
        picture = view.next(1)
        self.assertEqual((picture["data"], picture["n"]), ("jpeg-5", 4))                    # the newest; 4 was never sent
        self.assertIsNone(view.next(1))

    def test_a_confirmation_that_comes_while_the_stream_waits_lets_the_held_picture_go(self):
        view = self.open([frame(1)])
        view.next(1)
        view.confirm(1)
        self.shown(view, 2), self.shown(view, 3)
        self.assertIsNone(self.shown(view, 4))
        def confirmed():
            view.confirm(3)
            return {"id": 9, "result": {}}
        self.socket.incoming.append(confirmed)
        self.assertEqual(view.next(1)["data"], "jpeg-4")

    def test_a_picture_that_is_never_confirmed_stops_holding_the_next_one_back(self):
        view = self.open([frame(1)])
        view.next(1)
        view.confirm(1)
        self.shown(view, 2), self.shown(view, 3)
        self.assertIsNone(self.shown(view, 4))
        self.now += live.CONFIRM_WAIT
        self.assertEqual(view.next(1)["data"], "jpeg-4")

    def test_a_picture_not_sent_yet_cannot_be_confirmed(self):
        view = self.open([frame(1)])
        view.next(1)
        view.confirm(99)                                # counts for the one picture sent, not for 98 to come
        self.shown(view, 2), self.shown(view, 3)
        self.assertIsNone(self.shown(view, 4))

    def test_the_picture_is_asked_for_no_wider_than_the_dashboard_draws_it(self):
        self.open(width=820)
        self.assertEqual(self.socket.sent[2], {"id": 3, "method": "Page.startScreencast",
                                               "params": {"format": "jpeg", "quality": live.JPEG_QUALITY, "maxWidth": 820}})

    def test_a_new_width_starts_the_pictures_again_at_that_width_and_the_same_width_changes_nothing(self):
        view = self.open(width=820)
        view.confirm(0, 1100)                           # Chrome refuses a second start while the first runs: stop, then start
        self.assertEqual(self.socket.methods()[3:], ["Page.stopScreencast", "Page.startScreencast"])
        self.assertEqual(self.socket.sent[-1]["params"]["maxWidth"], 1100)
        view.confirm(0, 1100)
        view.confirm(0)
        self.assertEqual(len(self.socket.sent), 5)
        self.socket.closed = True
        with self.assertRaises(DomainError) as refused:
            view.confirm(0, 900)
        self.assertEqual(refused.exception.code, "browser_not_ready")

    def test_a_wrong_picture_number_or_width_is_refused(self):
        view = self.open()
        for number, width in ((-1, None), ("1", None), (True, None), (1.5, None), (None, None), (1, live.MIN_WIDTH - 1),
                              (1, live.MAX_WIDTH + 1), (1, "wide"), (1, True), (1, 820.5), (1, "-820"), (1, "٨٢٠")):
            with self.subTest(number=number, width=width), self.assertRaises(DomainError) as refused:
                view.confirm(number, width)
            self.assertEqual(refused.exception.code, "validation_error")
        self.assertEqual(len(self.socket.sent), 3)
        self.assertEqual((live.picture_width("820"), live.picture_width(820), live.picture_width(None)), (820, 820, None))
        with self.assertRaises(DomainError):
            live.View(AGENT, 20400, TAB, width=5, connect=lambda _port, _tab: self.fail("connected"))
        self.assertEqual(len(live._slots), 1)           # the refused view took no place

    def test_views_are_capped_per_agent_and_in_all_and_a_refusal_says_so_and_closes_nothing(self):
        views = [self.open() for _ in range(live.MAX_VIEWS_PER_AGENT)]
        with self.assertRaises(DomainError) as refused:
            self.open()
        self.assertEqual(refused.exception.code, "busy")
        self.assertIn("Too many browser views", refused.exception.message)
        self.assertTrue(all(live.view(AGENT, item.id) is item for item in views))    # nothing was closed to make room
        other = live.View("another-agent", 20401, TAB, connect=lambda *_: Socket(), clock=lambda: 0)
        self.addCleanup(other.close)
        views[0].close()
        self.open()                                                                  # a closed view frees its slot
        with mock.patch.object(live, "MAX_VIEWS", len(live._slots)), self.assertRaises(DomainError):
            live.View("third-agent", 20402, TAB, connect=lambda *_: Socket(), clock=lambda: 0)

    def test_a_view_that_fails_to_open_gives_its_slot_back(self):
        for _ in range(live.MAX_VIEWS_PER_AGENT + 1):
            with self.assertRaises(DomainError) as refused:
                live.View(AGENT, 20400, TAB, connect=mock.Mock(side_effect=OSError("closed")))
            self.assertEqual(refused.exception.code, "browser_not_ready")
        self.assertEqual(live._slots, {})

    def test_no_picture_in_time_is_not_an_error(self):
        self.assertIsNone(self.open().next(0.5))

    def test_a_closed_or_crashed_tab_ends_the_stream(self):
        for ending in (ConnectionError("gone"), {"method": "Inspector.detached", "params": {}}, {"method": "Inspector.targetCrashed"}):
            with self.subTest(ending=ending), self.assertRaises(live.Closed):
                self.open([ending]).next(1)

    def test_input_is_sent_in_order_on_the_same_connection(self):
        view = self.open()
        view.send([{"type": "mouse", "action": "down", "x": 10, "y": 20, "button": "left", "buttons": 1, "clicks": 1},
                   {"type": "mouse", "action": "up", "x": 10, "y": 20, "button": "left", "clicks": 1},
                   {"type": "text", "text": "héllo"}])
        self.assertEqual(self.socket.methods()[3:], ["Input.dispatchMouseEvent", "Input.dispatchMouseEvent", "Input.insertText"])
        self.assertEqual(self.socket.sent[3]["params"], {"x": 10, "y": 20, "modifiers": 0, "type": "mousePressed", "button": "left",
                                                         "buttons": 1, "clickCount": 1})

    def typed(self):
        return [item["params"]["text"] for item in self.socket.sent if item["method"] == "Input.insertText"]

    def test_numbered_batches_reach_the_page_in_their_order_whatever_order_they_arrive_in(self):
        import threading, time
        view = self.open()
        late = [threading.Thread(target=view.send, args=([{"type": "text", "text": text}], order)) for order, text in ((3, "c"), (2, "b"))]
        for thread in late:
            thread.start()
            time.sleep(0.05)                            # each is waiting for its turn before the next arrives
        self.assertEqual(self.typed(), [])
        view.send([{"type": "text", "text": "a"}], 1)
        for thread in late:
            thread.join(2)
        self.assertEqual(self.typed(), ["a", "b", "c"])

    def test_a_batch_whose_predecessor_never_comes_goes_on_and_a_late_one_is_still_applied(self):
        view = self.open()
        with mock.patch.object(live, "ORDER_WAIT", 0.05):
            view.send([{"type": "text", "text": "c"}], 3)             # 1 and 2 were lost on the way
            view.send([{"type": "text", "text": "d"}], 4)
            view.send([{"type": "text", "text": "b"}], 2)             # late: applied, not dropped
        self.assertEqual(self.typed(), ["c", "d", "b"])

    def test_a_refused_batch_ends_its_turn_so_the_next_does_not_wait_for_it(self):
        import threading
        view = self.open()
        with mock.patch.object(live, "ORDER_WAIT", 30):
            with self.assertRaises(DomainError):
                view.send([{"type": "mouse", "action": "teleport", "x": 1, "y": 1}], 1)
            following = threading.Thread(target=view.send, args=([{"type": "text", "text": "b"}], 2), daemon=True)
            following.start()
            following.join(2)
            self.assertFalse(following.is_alive())
        self.assertEqual(self.typed(), ["b"])

    def test_a_wrong_batch_number_is_refused_before_the_page_sees_anything(self):
        view = self.open()
        for order in (0, -1, "1", True, 1.5):
            with self.subTest(order=order), self.assertRaises(DomainError) as refused:
                view.send([{"type": "text", "text": "x"}], order)
            self.assertEqual(refused.exception.code, "validation_error")
        self.assertEqual(self.typed(), [])

    def test_one_invalid_event_stops_the_whole_batch_before_the_page_sees_any_of_it(self):
        view = self.open()
        for events in ([{"type": "text", "text": "ok"}, {"type": "mouse", "action": "teleport", "x": 1, "y": 1}], [], "x", [{}] * 65):
            with self.subTest(events=events), self.assertRaises(DomainError) as refused:
                view.send(events)
            self.assertEqual(refused.exception.code, "validation_error")
        self.assertEqual(len(self.socket.sent), 3)

    def test_input_to_a_closed_tab_is_reported(self):
        view = self.open()
        self.socket.closed = True
        with self.assertRaises(DomainError) as refused:
            view.send([{"type": "text", "text": "x"}])
        self.assertEqual(refused.exception.code, "browser_not_ready")

    def marked(self):
        """How often the view recorded that its tab is being watched."""
        marks = []
        patcher = mock.patch.object(idle_tabs, "note_watch", side_effect=lambda directory, tab: marks.append((directory, tab)))
        patcher.start()
        self.addCleanup(patcher.stop)
        return marks

    def test_an_open_view_keeps_its_tab_marked_as_watched_about_once_a_minute(self):
        marks, folder = self.marked(), Path("/state/watched")
        view = self.open(marks=folder)
        self.assertEqual(marks, [(folder, TAB)])                      # at once, before the first picture
        for _ in range(10):
            view.next(0.5)                                            # a page that stands still sends no pictures
        self.assertEqual(len(marks), 1)
        self.now += live.WATCH_MARK_EVERY
        view.next(0.5)
        view.next(0.5)
        self.assertEqual(marks, [(folder, TAB)] * 2)

    def test_the_owners_input_counts_as_watching_too(self):
        marks = self.marked()
        view = self.open(marks=Path("/state/watched"))
        self.now += live.WATCH_MARK_EVERY
        view.send([{"type": "text", "text": "x"}])
        self.assertEqual(len(marks), 2)

    def test_a_mark_that_cannot_be_written_does_not_disturb_the_view(self):
        with mock.patch.object(idle_tabs, "note_watch", side_effect=OSError("read-only")):
            view = self.open([frame(1)], marks=Path("/state/watched"))
            self.assertEqual(view.next(1)["data"], "jpeg-1")

    def test_the_mark_is_where_the_sweeper_reads_it(self):
        with tempfile.TemporaryDirectory() as folder:
            self.open(marks=Path(folder, idle_tabs.WATCHED))
            self.assertEqual(list(idle_tabs.recent_watches(__import__("time").time(), Path(folder, idle_tabs.WATCHED))), [TAB])

    def test_a_view_is_found_only_by_its_own_agent_and_only_while_open(self):
        view = self.open()
        self.assertIs(live.view(AGENT, view.id), view)
        for agent, view_id in (("another-agent", view.id), (AGENT, "unknown"), (AGENT, None), (AGENT, ["x"])):
            with self.subTest(agent=agent, view_id=view_id), self.assertRaises(DomainError) as refused:
                live.view(agent, view_id)
            self.assertEqual(refused.exception.code, "not_found")
        view.close()
        self.assertTrue(self.socket.closed)
        with self.assertRaises(DomainError):
            live.view(AGENT, view.id)


class CommandTest(unittest.TestCase):
    def test_pointer_wheel_keys_and_text(self):
        cases = [
            ({"type": "mouse", "action": "move", "x": 5.5, "y": 6, "buttons": 1, "modifiers": 8},
             ("Input.dispatchMouseEvent", {"x": 5.5, "y": 6, "modifiers": 8, "type": "mouseMoved", "button": "none", "buttons": 1, "clickCount": 0})),
            ({"type": "wheel", "x": 1, "y": 2, "dx": 0, "dy": -120},
             ("Input.dispatchMouseEvent", {"x": 1, "y": 2, "modifiers": 0, "type": "mouseWheel", "deltaX": 0, "deltaY": -120})),
            ({"type": "key", "action": "down", "key": "a", "code": "KeyA", "text": "a", "keyCode": 65},
             ("Input.dispatchKeyEvent", {"key": "a", "code": "KeyA", "modifiers": 0, "windowsVirtualKeyCode": 65, "nativeVirtualKeyCode": 65,
                                         "type": "keyDown", "text": "a"})),
            ({"type": "key", "action": "down", "key": "ArrowLeft", "code": "ArrowLeft", "keyCode": 37, "modifiers": 2},
             ("Input.dispatchKeyEvent", {"key": "ArrowLeft", "code": "ArrowLeft", "modifiers": 2, "windowsVirtualKeyCode": 37,
                                         "nativeVirtualKeyCode": 37, "type": "rawKeyDown"})),
            ({"type": "key", "action": "up", "key": "a", "code": "KeyA", "text": "a", "keyCode": 65},
             ("Input.dispatchKeyEvent", {"key": "a", "code": "KeyA", "modifiers": 0, "windowsVirtualKeyCode": 65, "nativeVirtualKeyCode": 65,
                                         "type": "keyUp"})),
            ({"type": "text", "text": "pasted ünï"}, ("Input.insertText", {"text": "pasted ünï"})),
        ]
        for event, expected in cases:
            with self.subTest(event=event):
                self.assertEqual(live.command(event), expected)

    def test_a_command_key_shortcut_names_its_editing_command_for_chrome_on_a_mac(self):
        def sent(key, code, modifiers, platform):
            with mock.patch.object(live.sys, "platform", platform):
                return live.command({"type": "key", "action": "down", "key": key, "code": code, "keyCode": 65, "modifiers": modifiers})[1]
        for key, modifiers, name in [("a", 4, "selectAll"), ("A", 4, "selectAll"), ("z", 4, "undo"), ("Z", 12, "redo"), ("x", 4, "cut"),
                                     ("c", 4, "copy"), ("ArrowLeft", 4, "moveToBeginningOfLine"),
                                     ("ArrowRight", 12, "moveToEndOfLineAndModifySelection"), ("Backspace", 4, "deleteToBeginningOfLine")]:
            with self.subTest(key=key, modifiers=modifiers):
                self.assertEqual(sent(key, "KeyA", modifiers, "darwin")["commands"], [name])
                self.assertNotIn("commands", sent(key, "KeyA", modifiers, "linux"))      # elsewhere Chrome runs its own shortcut
        # Not a Command shortcut: no modifier, Control or Option with it, or a key with no editing command.
        for key, modifiers in [("ArrowLeft", 0), ("ArrowLeft", 1), ("a", 6), ("a", 5), ("a", 2), ("k", 4), ("v", 4)]:
            with self.subTest(key=key, modifiers=modifiers):
                self.assertNotIn("commands", sent(key, "KeyA", modifiers, "darwin"))
        with mock.patch.object(live.sys, "platform", "darwin"):      # a key that types, and a key going up, are left alone
            self.assertNotIn("commands", live.command({"type": "key", "action": "down", "key": "a", "text": "a", "keyCode": 65})[1])
            self.assertNotIn("commands", live.command({"type": "key", "action": "up", "key": "a", "keyCode": 65, "modifiers": 4})[1])

    def test_anything_else_is_refused(self):
        bad = [None, "click", {}, {"type": "script", "text": "x"}, {"type": "mouse", "action": "down", "x": -1, "y": 0},
               {"type": "mouse", "action": "down", "x": 1, "y": 1, "button": "fourth"}, {"type": "mouse", "action": "down", "x": "1", "y": 1},
               {"type": "mouse", "action": "down", "x": True, "y": 1}, {"type": "mouse", "action": "down", "x": float("nan"), "y": 1},
               {"type": "wheel", "x": 1, "y": 1, "dy": 1e9}, {"type": "key", "action": "press", "key": "a"},
               {"type": "key", "action": "down", "key": "a" * 65}, {"type": "key", "action": "down", "key": "a", "keyCode": 999},
               {"type": "key", "action": "down", "key": "a", "modifiers": 16}, {"type": "text", "text": ""},
               {"type": "text", "text": "x" * (live.MAX_TEXT + 1)}, {"type": "text", "text": 5}]
        # JSON lists and objects are unhashable: they must be refused, not raise TypeError (a 500).
        bad += [{"type": []}, {"type": {}}, {"type": "mouse", "action": [], "x": 1, "y": 1}, {"type": "mouse", "action": {}, "x": 1, "y": 1},
                {"type": "mouse", "action": "down", "button": [], "x": 1, "y": 1}, {"type": "mouse", "action": "down", "button": {}, "x": 1, "y": 1},
                {"type": "key", "action": [], "key": "a"}, {"type": "key", "action": {}, "key": "a"}]
        for event in bad:
            with self.subTest(event=event), self.assertRaises(DomainError) as refused:
                live.command(event)
            self.assertEqual(refused.exception.code, "validation_error")


class BrowserTest(unittest.TestCase):
    def test_only_pages_are_listed(self):
        listed = [{"id": TAB, "type": "page", "title": "Inbox", "url": "https://mail.example/"},
                  {"id": "7E29CAF178D33DB378FD303FE03F6A31", "type": "background_page", "url": "chrome-extension://x/"},
                  {"id": "../../json/close", "type": "page", "url": "https://x.example/"}, "junk",
                  {"id": "B61A88157A879FBF6E4EFFB3355F8F17", "type": "page"}]
        with mock.patch.object(sign_in, "_get_json", return_value=listed):
            self.assertEqual(live.tabs(20400), [{"id": TAB, "title": "Inbox", "url": "https://mail.example/"},
                                                {"id": "B61A88157A879FBF6E4EFFB3355F8F17", "title": "", "url": ""}])

    def test_a_browser_that_does_not_answer_is_not_ready(self):
        with mock.patch.object(sign_in, "_get_json", side_effect=OSError("refused")), self.assertRaises(DomainError) as refused:
            live.tabs(20400)
        self.assertEqual(refused.exception.code, "browser_not_ready")

    def test_the_port_is_the_shared_browsers_and_only_for_an_agent_that_uses_it(self):
        runtime = SimpleNamespace()
        with mock.patch.object(setup, "targets", return_value=("owner", [{"agent_id": AGENT}])), \
                mock.patch.object(sign_in, "_meta", return_value={"managed": {"port": 20417}}) as meta, \
                mock.patch.object(sign_in, "_state", return_value=Path("/state", agent_browsers.SHARED_ID)), \
                mock.patch.object(agent_browsers, "meta_valid", return_value=True) as valid, \
                mock.patch.object(agent_browsers, "supervisor_state", return_value={"state": "ready"}):
            self.assertEqual(live.port(runtime, AGENT), 20417)
            meta.assert_called_once_with(runtime)                     # there is one browser: the agent only says whose tabs
            self.assertEqual(valid.call_args.args[1:], (agent_browsers.SHARED_ID, Path("/state", agent_browsers.SHARED_ID)))
            self.assertEqual(live.shared_port(runtime), 20417)
            with self.assertRaises(DomainError) as refused:
                live.port(runtime, "22222222-2222-4222-8222-222222222222")
            self.assertEqual(refused.exception.code, "not_found")

    def test_the_port_is_given_out_only_while_the_supervisor_says_that_chrome_owns_it(self):
        # The recorded port is a claim: after a crash another program may hold it, and the owner's input would go there.
        runtime = SimpleNamespace()
        for state, valid in (("stopped", True), ("starting", True), ("unverified", True), ("failed", True), ("ready", False)):
            with self.subTest(state=state, valid=valid), mock.patch.object(setup, "targets", return_value=("owner", [{"agent_id": AGENT}])), \
                    mock.patch.object(sign_in, "_meta", return_value={"managed": {"port": 20417}}), \
                    mock.patch.object(sign_in, "_state", return_value=Path("/state", agent_browsers.SHARED_ID)), \
                    mock.patch.object(agent_browsers, "meta_valid", return_value=valid), \
                    mock.patch.object(agent_browsers, "supervisor_state", return_value={"state": state}), \
                    self.assertRaises(DomainError) as refused:
                live.port(runtime, AGENT)
            self.assertEqual(refused.exception.code, "browser_not_ready")

    def opened(self, url, wake=None):
        """Open a view on a tab at ``url``; returns what the view was created with and which tabs were loaded again."""
        runtime, woken = SimpleNamespace(), []
        def load(port, tab, wait):
            woken.append((port, tab, wait))
            if wake is not None:
                raise wake
        with mock.patch.object(live, "port", return_value=20400), mock.patch.object(live, "tabs", return_value=[{"id": TAB, "url": url}]), \
                mock.patch.object(sign_in, "_state", return_value=Path("/state")) as state, \
                mock.patch.object(idle_tabs, "wake", load), mock.patch.object(live, "View") as view:
            self.assertEqual(live.open_view(runtime, AGENT, TAB, "900"), (view.return_value, 20400))
            with self.assertRaises(DomainError) as refused:
                live.open_view(runtime, AGENT, TAB, "wide")
            self.assertEqual(refused.exception.code, "validation_error")
            for tab in ("B61A88157A879FBF6E4EFFB3355F8F17", None, "../x"):
                with self.subTest(tab=tab), self.assertRaises(DomainError) as refused:
                    live.open_view(runtime, AGENT, tab)
                self.assertEqual(refused.exception.code, "not_found")
        state.assert_called_once_with(runtime)                        # the one browser every agent uses
        view.assert_called_once_with(AGENT, 20400, TAB, marks=Path("/state", idle_tabs.WATCHED), width=900, page=None)
        return woken

    def test_a_view_opens_only_on_a_tab_the_browser_lists(self):
        self.assertEqual(self.opened("https://mail.example/"), [])

    def test_opening_an_unloaded_tab_loads_its_page_again_and_shows_it_loading(self):
        self.assertEqual(self.opened(idle_tabs.parked_page("Inbox", "https://mail.example/")), [(20400, TAB, 0)])

    def test_an_unloaded_tab_that_cannot_be_loaded_again_is_shown_as_it_is(self):
        # The owner then sees the unloaded tab's own small page, whose link loads the page.
        for failure in (OSError("gone"), ImportError("websockets")):
            with self.subTest(failure=failure):
                self.assertEqual(len(self.opened(idle_tabs.parked_page("Inbox", "https://mail.example/"), wake=failure)), 1)

    def test_the_picture_stream_is_never_compressed(self):
        from qorqut.service.web import SelectiveGZip
        base = f"/api/root/agents/{AGENT}/browser-live"
        for path in (base, base + "/stream", base + "/input", base + "/received"):
            self.assertFalse(SelectiveGZip._compressible(path), path)
        self.assertTrue(SelectiveGZip._compressible(f"/api/root/agents/{AGENT}/viewbox"))


class Request:
    def __init__(self, method="GET", query=None, body=None, headers=None, disconnect_after=None):
        self.method, self.query_params = method, query or {}
        self.headers = {"content-type": "application/json", **(headers or {})}
        self._body, self._checks, self._limit = json.dumps(body).encode(), 0, disconnect_after

    async def is_disconnected(self):
        self._checks += 1
        return self._limit is not None and self._checks > self._limit

    async def body(self):
        return self._body

    async def stream(self):
        yield self._body
        yield b""


class RouteTest(unittest.TestCase):
    """The dashboard route: the owner only, and a stream that always closes its view."""

    def setUp(self):
        from contextlib import nullcontext
        from qorqut.transport.http import HTTPAPI
        installation = SimpleNamespace(get=lambda _key: {"owner_principal_id": "owner"})
        read = lambda: nullcontext(SimpleNamespace(repository=lambda _name: installation))
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.paths = SimpleNamespace(runtime=Path(state.name).resolve())
        self.api = SimpleNamespace(runtime=SimpleNamespace(database=SimpleNamespace(read=read), paths=self.paths))
        self.route = HTTPAPI.browser_live
        self.owner = SimpleNamespace(principal_kind="human", principal_id="owner")
        self.pictures, self.closed, self.tabs = [], [], [{"id": TAB, "title": "Inbox", "url": "https://mail.example/"}]
        self.widths, self.pages = [], []
        test = self

        class View:
            id = "view-1"

            def next(self, _timeout):
                item = test.pictures.pop(0) if test.pictures else None
                if isinstance(item, Exception):
                    raise item
                return item

            def close(self):
                test.closed.append(True)

        self.view = View()
        def open_view(_runtime, _agent, _tab, width, page=None):
            self.widths.append(width)
            self.pages.append(page)
            return self.view, 20400
        for name, value in (("open_view", open_view), ("tabs", lambda _port: list(self.tabs)),
                            ("port", lambda _runtime, _agent: 20400), ("owners", lambda _runtime: {})):
            patcher = mock.patch.object(live, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, request, tail, context=None):
        import anyio
        async def run():
            response = await self.route(self.api, request, context or self.owner, AGENT, tail, "request-1")
            if hasattr(response, "body_iterator"):
                return [chunk.decode() async for chunk in response.body_iterator]
            return json.loads(response.body)
        return anyio.run(run)

    def names(self, chunks):
        return [chunk.split("\n", 1)[0] for chunk in chunks]

    def test_only_the_owners_dashboard_may_look(self):
        cases = [(Request(), SimpleNamespace(principal_kind="agent", principal_id="owner")),
                 (Request(), SimpleNamespace(principal_kind="human", principal_id="someone-else")),
                 (Request(headers={"authorization": "Bearer x"}), self.owner)]
        for tail in ([], ["stream"], ["input"], ["received"]):
            for request, context in cases:
                with self.subTest(tail=tail, context=context), self.assertRaises(DomainError) as refused:
                    self.call(request, tail, context)
                self.assertEqual(refused.exception.code, "forbidden")

    def test_the_tabs_are_listed(self):
        self.assertEqual(self.call(Request(), [])["data"], {"agent_id": AGENT, "tabs": self.tabs, "control": None})

    def test_the_stream_names_its_view_lists_the_tabs_sends_pictures_and_closes_the_view_when_the_dashboard_leaves(self):
        self.pictures = [{"data": "jpeg-1", "width": 1280, "height": 800}, None, {"data": "jpeg-2", "width": 1280, "height": 800}]
        chunks = self.call(Request(query={"tab": TAB}, disconnect_after=3), ["stream"])
        self.assertEqual(self.names(chunks), ["event: open", "event: tabs", "event: frame", "event: frame", "event: closed"])
        self.assertEqual(json.loads(chunks[0].split("data: ", 1)[1]), {"view": "view-1", "tab": TAB})
        self.assertEqual(json.loads(chunks[2].split("data: ", 1)[1]), {"data": "jpeg-1", "width": 1280, "height": 800})
        self.assertEqual(self.closed, [True])
        self.assertEqual(self.widths, [None])

    def test_the_stream_opens_its_view_at_the_width_the_dashboard_draws_the_picture(self):
        self.call(Request(query={"tab": TAB, "width": "900"}, disconnect_after=1), ["stream"])
        self.assertEqual(self.widths, ["900"])

    def test_a_tab_that_closes_ends_the_stream_and_closes_the_view(self):
        for ending in ("the tab leaves the list", live.Closed()):
            self.closed.clear()
            self.tabs = [{"id": TAB, "title": "", "url": ""}]
            if isinstance(ending, Exception):
                self.pictures = [ending]
            else:
                self.tabs = []
            with self.subTest(ending=ending):
                chunks = self.call(Request(query={"tab": TAB}, disconnect_after=50), ["stream"])
                self.assertEqual(self.names(chunks)[-1], "event: closed")
                self.assertEqual(self.closed, [True])

    def test_a_stream_the_server_cancels_because_the_dashboard_left_still_closes_its_view(self):
        # How a real server ends it: the response is cancelled where it waits, not asked whether the dashboard is there.
        import anyio
        async def run():
            response = await self.route(self.api, Request(query={"tab": TAB}), self.owner, AGENT, ["stream"], "request-1")
            chunks = []
            async def read():
                async for chunk in response.body_iterator:
                    chunks.append(chunk)
            async with anyio.create_task_group() as group:
                group.start_soon(read)
                while len(chunks) < 2:
                    await anyio.sleep(0.01)
                group.cancel_scope.cancel()
        anyio.run(run)
        self.assertEqual(self.closed, [True])

    def test_a_request_from_another_site_is_refused_on_every_path_and_one_from_the_dashboard_is_not(self):
        for tail in ([], ["stream"], ["input"], ["received"]):
            for site in ("cross-site", "same-site", "none"):
                with self.subTest(tail=tail, site=site), self.assertRaises(DomainError) as refused:
                    self.call(Request("POST" if tail in (["input"], ["received"]) else "GET", query={"tab": TAB}, headers={"sec-fetch-site": site}), tail)
                self.assertEqual(refused.exception.code, "csrf_required")
        self.assertEqual(self.call(Request(headers={"sec-fetch-site": "same-origin"}), [])["data"]["agent_id"], AGENT)

    def test_nothing_is_opened_until_the_stream_starts_so_a_request_cancelled_before_that_leaks_nothing(self):
        import anyio
        opened = []
        def opening(*_args):
            opened.append(True)
            return self.view, 20400
        async def run():
            with mock.patch.object(live, "open_view", opening):
                await self.route(self.api, Request(query={"tab": TAB}), self.owner, AGENT, ["stream"], "request-1")
        anyio.run(run)
        self.assertEqual(opened, [])

    def test_a_stream_cancelled_while_its_view_is_being_opened_still_closes_that_view(self):
        import anyio, threading
        release, entered = threading.Event(), threading.Event()
        def slow_open(*_args):
            entered.set()
            release.wait(5)
            return self.view, 20400
        async def run():
            response = await self.route(self.api, Request(query={"tab": TAB}), self.owner, AGENT, ["stream"], "request-1")
            async def read():
                async for _chunk in response.body_iterator:
                    pass
            async with anyio.create_task_group() as group:
                group.start_soon(read)
                while not entered.is_set():
                    await anyio.sleep(0.01)
                group.cancel_scope.cancel()
                threading.Timer(0.2, release.set).start()
        with mock.patch.object(live, "open_view", slow_open):
            anyio.run(run)
        self.assertEqual(self.closed, [True])

    def test_a_view_that_cannot_be_opened_is_refused_in_the_streams_own_words(self):
        def full(*_args):
            raise DomainError("busy", "Too many browser views are open.")
        with mock.patch.object(live, "open_view", full):
            chunks = self.call(Request(query={"tab": TAB}), ["stream"])
        self.assertEqual(self.names(chunks), ["event: refused"])
        self.assertEqual(json.loads(chunks[0].split("data: ", 1)[1]), {"code": "busy", "message": "Too many browser views are open."})
        self.assertEqual(self.closed, [])

    def test_input_goes_to_the_named_view_of_this_agent(self):
        sent = []
        with mock.patch.object(live, "view", side_effect=lambda agent, view_id: SimpleNamespace(send=lambda events, order: sent.append((agent, view_id, events, order)))):
            events = [{"type": "text", "text": "hello"}]
            self.assertEqual(self.call(Request("POST", body={"view": "view-1", "events": events}), ["input"])["status"], "ok")
            self.assertEqual(self.call(Request("POST", body={"view": "view-1", "events": events, "order": 7}), ["input"])["status"], "ok")
        self.assertEqual(sent, [(AGENT, "view-1", events, None), (AGENT, "view-1", events, 7)])

    def test_the_dashboards_word_that_a_picture_arrived_goes_to_the_named_view_of_this_agent(self):
        confirmed = []
        with mock.patch.object(live, "view", side_effect=lambda agent, view_id: SimpleNamespace(confirm=lambda number, width=None, page=None: confirmed.append((agent, view_id, number, width, page)))):
            self.assertEqual(self.call(Request("POST", body={"view": "view-1", "picture": 4}), ["received"])["status"], "ok")
            self.assertEqual(self.call(Request("POST", body={"view": "view-1", "picture": 5, "width": 900}), ["received"])["status"], "ok")
            self.assertEqual(self.call(Request("POST", body={"view": "view-1", "picture": 6, "page": [1000, 700]}), ["received"])["status"], "ok")
        self.assertEqual(confirmed, [(AGENT, "view-1", 4, None, None), (AGENT, "view-1", 5, 900, None),
                                     (AGENT, "view-1", 6, None, [1000, 700])])

    def test_unknown_fields_and_paths_are_refused(self):
        with self.assertRaises(DomainError) as refused:
            self.call(Request("POST", body={"view": "view-1", "events": [], "tab": TAB}), ["input"])
        self.assertEqual(refused.exception.code, "validation_error")
        for body in ({"view": "view-1"}, {"view": "view-1", "picture": 1, "tab": TAB}):
            with self.subTest(body=body), self.assertRaises(DomainError) as refused:
                self.call(Request("POST", body=body), ["received"])
            self.assertEqual(refused.exception.code, "validation_error")
        for request, tail in ((Request("POST"), ["stream"]), (Request(), ["input"]), (Request(), ["received"]), (Request(), ["other"])):
            with self.subTest(tail=tail), self.assertRaises(DomainError) as refused:
                self.call(request, tail)
            self.assertEqual(refused.exception.code, "not_found")


if __name__ == "__main__":
    unittest.main()
