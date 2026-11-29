"""The owner's controls in the live view: the page sized to the dashboard, Back, Forward, Reload, closing a tab for good, which
agent uses each tab, and taking the Shared browser over so that agents may only read its pages until it is handed back.

Chrome is a scripted DevTools connection; the take-over is the real file in a temporary state directory, and the agents'
commands go through the real ``BrowserAccess`` with a stand-in runner (``test_browser_command_batch``)."""

import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError
from qorqut.browser import agent_browsers, idle_tabs, live, setup, takeover
from qorqut.transport.results import http_status

import test_browser_command_batch as batch_tests
import test_browser_live as live_tests

AGENT, TAB, ATLAS, Request, Socket, actor = (live_tests.AGENT, live_tests.TAB, batch_tests.ATLAS, live_tests.Request,
                                             live_tests.Socket, batch_tests.actor)

OTHER = "B61A88157A879FBF6E4EFFB3355F8F17"


class Chrome(Socket):
    """A DevTools connection that answers each command from ``answers`` (method -> result, or a function of the params)."""

    def __init__(self, answers):
        super().__init__()
        self.answers = answers

    def send(self, text):
        super().send(text)
        sent = self.sent[-1]
        answer = self.answers.get(sent["method"], {})
        result = answer(sent["params"]) if callable(answer) else answer
        self.incoming.append({"id": sent["id"], **({"error": result["error"]} if "error" in result else {"result": result})})

    def calls(self):
        return [(item["method"], item["params"]) for item in self.sent]


def window(width=756, height=556, state="normal"):
    return {"windowId": 7, "bounds": {"left": 22, "top": 22, "width": width, "height": height, "windowState": state}}


def metrics(width=756, height=469):
    return {"cssLayoutViewport": {"clientWidth": width, "clientHeight": height}}


class PageSizeTest(unittest.TestCase):
    def test_the_stage_size_is_kept_within_the_bounds_a_page_can_use(self):
        self.assertIsNone(live.page_size(None))
        self.assertEqual(live.page_size([1200, 900]), (1200, 900))
        self.assertEqual(live.page_size((640, 400)), (800, 600))          # a small stage: the dashboard draws the picture smaller
        self.assertEqual(live.page_size([700, 1000]), (800, 1000))
        self.assertEqual(live.page_size([9000, 5000]), (3840, 2400))

    def test_anything_but_two_whole_numbers_is_refused(self):
        for value in ([1200], [1200, 900, 1], ["1200", "900"], [1200.5, 900], [True, 900], [0, 900], [1200, 40000], {"w": 1}, "1200x900"):
            with self.subTest(value=value), self.assertRaises(DomainError) as refused:
                live.page_size(value)
            self.assertEqual(refused.exception.code, "validation_error")


class FitWindowTest(unittest.TestCase):
    def test_the_window_is_sized_so_its_page_has_the_size_asked_for(self):
        # A headless window counts 87 pixels for a toolbar it does not draw: the window is made that much taller.
        # The page takes its new size a moment after the window: fit_window returns once it has it, so the next picture does.
        sizes = iter([metrics(), metrics(), metrics(756, 469), metrics(1000, 700)])
        chrome = Chrome({"Browser.getWindowForTarget": window(), "Page.getLayoutMetrics": lambda _params: next(sizes)})
        result = live.fit_window(20400, TAB, 1000, 700, connect=lambda _port, tab: chrome if tab == TAB else None)
        self.assertEqual(result, (7, {"left": 22, "top": 22, "width": 756, "height": 556}))
        methods = [method for method, _params in chrome.calls()]
        self.assertEqual(methods, ["Browser.getWindowForTarget", "Page.getLayoutMetrics", "Browser.setWindowBounds",
                                   "Page.getLayoutMetrics", "Page.getLayoutMetrics", "Page.getLayoutMetrics"])
        self.assertEqual(chrome.calls()[2], ("Browser.setWindowBounds", {"windowId": 7, "bounds": {"width": 1000, "height": 787}}))
        self.assertTrue(chrome.closed)

    def test_a_page_that_never_takes_the_size_does_not_hold_the_view_for_long(self):
        chrome = Chrome({"Browser.getWindowForTarget": window(), "Page.getLayoutMetrics": metrics()})
        with mock.patch.object(live, "FIT_WAIT_EVERY", 0):
            self.assertEqual(live.fit_window(20400, TAB, 1000, 700, connect=lambda *_: chrome)[0], 7)
        self.assertEqual(sum(method == "Page.getLayoutMetrics" for method, _ in chrome.calls()), 1 + live.FIT_WAIT_LOOKS)

    def test_a_maximized_or_minimized_window_is_made_normal_first(self):
        chrome = Chrome({"Browser.getWindowForTarget": window(state="minimized"), "Page.getLayoutMetrics": metrics()})
        with mock.patch.object(live, "FIT_WAIT_EVERY", 0):
            live.fit_window(20400, TAB, 1000, 700, connect=lambda *_: chrome)
        self.assertEqual([params for method, params in chrome.calls() if method == "Browser.setWindowBounds"],
                         [{"windowId": 7, "bounds": {"windowState": "normal"}}, {"windowId": 7, "bounds": {"width": 1000, "height": 787}}])

    def test_a_refusal_from_chrome_is_an_error_and_the_connection_is_closed(self):
        chrome = Chrome({"Browser.getWindowForTarget": {"error": {"message": "no window"}}})
        with self.assertRaises(OSError):
            live.fit_window(20400, TAB, 1000, 700, connect=lambda *_: chrome)
        self.assertTrue(chrome.closed)


class ViewSizeTest(unittest.TestCase):
    def setUp(self):
        for table in (live._views, live._slots, live._windows):
            self.addCleanup(table.clear)
        self.fits, self.restored = [], []
        restore = mock.patch.object(live, "_on_tab", lambda _port, _tab, work, **_: work(
            lambda method, params=None: self.restored.append((method, params))))
        restore.start()
        self.addCleanup(restore.stop)

    def fit(self, _port, tab, width, height):
        self.fits.append((tab, width, height))
        return 7, {"width": 756, "height": 556}

    def open(self, page=None, tab=TAB):
        view = live.View(AGENT, 20400, tab, page=page, connect=lambda *_: Socket(), fit=self.fit)
        self.addCleanup(view.close)
        return view

    def test_a_view_sizes_the_page_to_the_stage_when_it_opens_and_when_the_stage_changes(self):
        view = self.open([1200, 800])
        view.confirm(0, None, [1200, 800])           # the same size again changes nothing
        view.confirm(0, None, [500, 300])            # below the minimum: the page keeps a usable size
        self.assertEqual(self.fits, [(TAB, 1200, 800), (TAB, 800, 600)])

    def test_the_pictures_start_at_the_new_size_and_start_again_after_a_resize(self):
        # A page that stands still sends no picture of itself at its new size, and the dashboard maps the pointer by the
        # size of the last picture: the first screencast starts after the first resize, and a later resize restarts it.
        socket = Socket()
        order = []
        view = live.View(AGENT, 20400, TAB, page=[1200, 800], connect=lambda *_: socket,
                         fit=lambda *args: order.append("fit") or self.fit(*args))
        self.addCleanup(view.close)
        screencast = lambda: [item["method"] for item in socket.sent if "Screencast" in item["method"]]
        self.assertEqual(order, ["fit"])
        self.assertEqual(screencast(), ["Page.startScreencast"])
        view.confirm(0, None, [1000, 700])
        self.assertEqual(screencast(), ["Page.startScreencast", "Page.stopScreencast", "Page.startScreencast"])
        view.confirm(0, 900, [1100, 700])            # a new width as well: restarted once, not twice
        self.assertEqual(len(screencast()), 5)

    def test_a_view_without_a_size_leaves_the_page_alone(self):
        self.open()
        self.assertEqual(self.fits, [])

    def test_the_window_gets_its_own_size_back_when_the_last_view_of_it_closes(self):
        first, second = self.open([1200, 800]), self.open([1000, 700], tab=OTHER)
        first.close()
        self.assertEqual(self.restored, [])
        second.close()
        self.assertEqual(self.restored, [("Browser.setWindowBounds", {"windowId": 7, "bounds": {"width": 756, "height": 556}})])
        second.close()
        self.assertEqual(len(self.restored), 1)

    def test_a_size_chrome_cannot_set_does_not_disturb_the_view(self):
        def broken(*_args):
            raise OSError("gone")
        view = live.View(AGENT, 20400, TAB, page=[1200, 800], connect=lambda *_: Socket(), fit=broken)
        self.addCleanup(view.close)
        self.assertIn(view.id, live._views)
        view.close()
        self.assertEqual(self.restored, [])

    def test_a_wrong_size_is_refused(self):
        view = self.open()
        with self.assertRaises(DomainError) as refused:
            view.confirm(0, None, [1200])
        self.assertEqual(refused.exception.code, "validation_error")


class NavigationTest(unittest.TestCase):
    def setUp(self):
        self.runtime = SimpleNamespace()
        for name, value in (("port", lambda _runtime, _agent: 20400),
                            ("tabs", lambda _port: [{"id": TAB, "title": "Inbox", "url": "https://mail.example/"}])):
            patcher = mock.patch.object(live, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def history(self, index, count=3):
        return {"Page.getNavigationHistory": {"currentIndex": index, "entries": [{"id": 10 + n} for n in range(count)]}}

    def test_back_and_forward_move_through_the_tabs_history_and_reload_loads_it_again(self):
        for action, index, entry in (("back", 1, 10), ("forward", 1, 12)):
            chrome = Chrome(self.history(index))
            with self.subTest(action=action):
                self.assertEqual(live.navigate(self.runtime, AGENT, TAB, action, connect=lambda *_: chrome),
                                 {"tab": TAB, "action": action, "moved": True})
                self.assertEqual(chrome.calls()[-1], ("Page.navigateToHistoryEntry", {"entryId": entry}))
        chrome = Chrome({})
        self.assertTrue(live.navigate(self.runtime, AGENT, TAB, "reload", connect=lambda *_: chrome)["moved"])
        self.assertEqual(chrome.methods(), ["Page.reload"])

    def test_at_the_end_of_the_history_nothing_happens(self):
        for action, index in (("back", 0), ("forward", 2)):
            chrome = Chrome(self.history(index))
            with self.subTest(action=action):
                self.assertFalse(live.navigate(self.runtime, AGENT, TAB, action, connect=lambda *_: chrome)["moved"])
                self.assertEqual(chrome.methods(), ["Page.getNavigationHistory"])

    def test_a_wrong_action_or_tab_is_refused_and_a_closed_tab_is_not_found(self):
        for tab, action, code in ((TAB, "home", "validation_error"), (TAB, None, "validation_error"),
                                  ("../x", "back", "validation_error"), (None, "back", "validation_error"),
                                  (OTHER, "back", "not_found")):
            with self.subTest(tab=tab, action=action), self.assertRaises(DomainError) as refused:
                live.navigate(self.runtime, AGENT, tab, action, connect=lambda *_: self.fail("Chrome was asked"))
            self.assertEqual(refused.exception.code, code)

    def test_closing_a_tab_closes_it_in_chrome(self):
        chrome = Chrome({"Target.closeTarget": {"success": True}})
        self.assertEqual(live.close_tab(self.runtime, AGENT, TAB, connect=lambda _port, tab: chrome if tab is None else None),
                         {"tab": TAB, "closed": True})
        self.assertEqual(chrome.calls(), [("Target.closeTarget", {"targetId": TAB})])

    def test_closing_a_tab_that_is_not_open_is_not_found_and_asks_chrome_nothing(self):
        with self.assertRaises(DomainError) as refused:
            live.close_tab(self.runtime, AGENT, OTHER, connect=lambda *_: self.fail("Chrome was asked"))
        self.assertEqual(refused.exception.code, "not_found")

    def test_a_tab_chrome_would_not_close_is_reported(self):
        for answer in ({"success": False}, {"error": {"message": "No target"}}):
            with self.subTest(answer=answer), self.assertRaises(DomainError) as refused:
                live.close_tab(self.runtime, AGENT, TAB, connect=lambda *_: Chrome({"Target.closeTarget": answer}))
            self.assertEqual(refused.exception.code, "browser_not_ready")


class OwnersTest(unittest.TestCase):
    def test_each_tab_is_named_by_the_agent_whose_session_is_bound_to_it(self):
        with tempfile.TemporaryDirectory() as folder:
            root, sessions = Path(folder, "runtime"), Path(folder, "sessions")
            sessions.mkdir()
            agents = [{"agent_id": AGENT, "name": "Ordubashy"}, {"agent_id": ATLAS, "name": "Atlas"}]
            for agent, session, tab in ((AGENT, "qorqut-aaa", TAB), (ATLAS, "qorqut-bbb", OTHER), (ATLAS, "qorqut-ccc", None)):
                (root / "browser-turns" / agent / "handle" / "work/browser" / session).mkdir(parents=True)
                if tab:
                    (sessions / f"{session}.target").write_text(json.dumps({"targetId": tab}))
            runtime = SimpleNamespace(paths=SimpleNamespace(runtime=root))
            with mock.patch.object(setup, "targets", return_value=("owner", agents)), \
                    mock.patch.object(idle_tabs, "session_directories", return_value=[sessions]):
                self.assertEqual(live.owners(runtime), {TAB: "Ordubashy", OTHER: "Atlas"})
                listed = [{"id": TAB, "title": "", "url": ""}, {"id": "C" * 32, "title": "", "url": ""}]
                self.assertEqual(live.labelled(runtime, listed), [{**listed[0], "agent": "Ordubashy"}, listed[1]])


class TakeoverTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.paths = SimpleNamespace(runtime=Path(folder.name).resolve())     # a private file is never written through a link
        self.file = agent_browsers.agent_state(self.paths, agent_browsers.SHARED_ID) / takeover.FILE

    def test_taking_over_is_kept_in_the_browsers_state_directory_and_handing_back_ends_it(self):
        self.assertIsNone(takeover.state(self.paths))
        state = takeover.take(self.paths, TAB, now=1000.0)
        self.assertEqual((state["owner_control"], state["tab"]), (True, TAB))
        self.assertTrue(self.file.is_file())
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(takeover.state(self.paths, now=1000.0 + 60)["since"], state["since"])
        takeover.hand_back(self.paths)
        takeover.hand_back(self.paths)                          # handing back twice is the same as once
        self.assertIsNone(takeover.state(self.paths))

    def test_taking_over_again_keeps_its_start_and_renews_it(self):
        first = takeover.take(self.paths, now=1000.0)
        again = takeover.take(self.paths, OTHER, now=2000.0)
        self.assertEqual((again["since"], again["tab"]), (first["since"], OTHER))
        self.assertIsNotNone(takeover.state(self.paths, now=2000.0 + takeover.EXPIRY - 1))

    def test_it_ends_by_itself_half_an_hour_after_the_owners_last_input(self):
        takeover.take(self.paths, now=1000.0)
        self.assertIsNotNone(takeover.state(self.paths, now=1000.0 + takeover.EXPIRY - 1))
        self.assertIsNone(takeover.state(self.paths, now=1000.0 + takeover.EXPIRY))
        self.assertFalse(self.file.exists())

    def test_the_owners_input_renews_it_but_writes_at_most_twice_a_minute(self):
        takeover.take(self.paths, now=1000.0)
        takeover.renew(self.paths, now=1010.0)
        self.assertEqual(json.loads(self.file.read_text())["last_input"], 1000.0)
        takeover.renew(self.paths, now=1000.0 + takeover.EXPIRY - 10)
        self.assertIsNotNone(takeover.state(self.paths, now=1000.0 + takeover.EXPIRY + 60))

    def test_input_without_a_take_over_writes_nothing(self):
        takeover.renew(self.paths, now=1000.0)
        self.assertFalse(self.file.exists())

    def test_a_damaged_file_counts_as_no_take_over(self):
        self.file.parent.mkdir(parents=True)
        for text in ("{", "[]", json.dumps({"owner_control": True}), json.dumps({"owner_control": "yes", "last_input": 1})):
            self.file.write_text(text)
            with self.subTest(text=text):
                self.assertIsNone(takeover.state(self.paths))

    def test_only_commands_that_read_count_as_reading(self):
        reading = [["tab-list"], ["tab", "list"], ["read"], ["observe", "overview"], ["snapshot", "-i"], ["get", "title"],
                   ["screenshot"], ["console"], ["find", "Sign in"], ["find", "role", "button", "text"],
                   ["find", "nth", "2", "a.link", "text"], ["tab-reference"]]
        acting = [["goto", "https://example.com"], ["open", "https://example.com"], ["click", "e1"], ["fill", "e1", "x"],
                  ["type", "x"], ["press", "Enter"], ["scroll", "down"], ["go-back"], ["back"], ["reload"], ["tab-new"],
                  ["tab-close"], ["tab-select", TAB], ["tab", TAB], ["eval", "1"], ["find", "role", "button", "click"],
                  ["find", "label", "Email", "fill", "a@b.c"], ["find", "nth", "2", "a.link", "click"], ["find", "role", "button"],
                  ["wait", "1000"], ["captcha"], ["upload", "e1", "f"], ["dialog", "accept"], ["frame", "e1"], [], ["keyboard"]]
        for command in reading:
            with self.subTest(command=command):
                self.assertTrue(takeover.read_only(command))
        for command in acting:
            with self.subTest(command=command):
                self.assertFalse(takeover.read_only(command))


class GateTest(batch_tests.BatchCase):
    """An agent's commands through the real access path while the owner holds the browser."""

    def setUp(self):
        super().setUp()
        self.access.runtime.paths = SimpleNamespace(runtime=self.root.resolve(), instance_root=self.root.resolve())
        # Which agents are on the Shared browser: the saved choice ``_shared_target`` also holds the target to.
        self.shared = {ATLAS}
        patcher = mock.patch.object(agent_browsers, "uses_shared", lambda _paths, agent_id: agent_id in self.shared)
        patcher.start()
        self.addCleanup(patcher.stop)

    def command(self, command):
        return self.access.tool(actor(ATLAS), "command", {"action": "command", "handle": self.handle, "command": command})

    def test_an_agent_on_its_own_browser_is_not_held_by_a_take_over_of_the_shared_one(self):
        takeover.take(self.access.runtime.paths, TAB)
        self.shared = set()
        self.assertEqual(self.command(["click", "e1"])["exit_code"], 0)
        self.assertEqual(self.batch([["goto", "https://example.com"], ["click", "e1"]])["exit_code"], 0)
        self.assertEqual([call["command"][0] for call in self.ran], ["click", "goto", "click"])
        self.shared = {ATLAS}
        self.ran.clear(), self.resolved.clear()
        self.refused(lambda: self.command(["click", "e1"]))

    def test_ordubashy_acting_in_a_workers_tabs_is_held_when_that_worker_is_on_the_shared_browser(self):
        handle = self.access.tool(batch_tests.actor(batch_tests.ORDUBASHY), "acquire",
                                  {"action": "acquire", "protocol": "handles", "browser_id": ATLAS})["handle"]
        self.resolved.clear()
        takeover.take(self.access.runtime.paths, TAB)
        call = lambda: self.access.tool(batch_tests.actor(batch_tests.ORDUBASHY), "command",
                                        {"action": "command", "handle": handle, "command": ["click", "e1"]})
        self.refused(call)
        self.shared = set()
        self.assertEqual(call()["exit_code"], 0)

    def refused(self, call):
        with self.assertRaises(DomainError) as caught:
            call()
        self.assertEqual(caught.exception.code, takeover.CODE)
        self.assertIn("Do not retry", caught.exception.message)
        self.assertEqual(self.ran, [])
        self.assertEqual(self.resolved, [])                     # nothing was looked up, locked or started

    def test_a_command_that_acts_is_refused_before_anything_runs_and_one_that_reads_still_runs(self):
        takeover.take(self.access.runtime.paths, TAB)
        self.refused(lambda: self.command(["click", "e1"]))
        self.assertEqual(self.command(["snapshot", "-i"])["exit_code"], 0)
        self.assertEqual([call["command"] for call in self.ran], [["snapshot", "-i"]])

    def test_a_batch_with_one_command_that_acts_is_refused_whole_before_any_of_it_runs(self):
        takeover.take(self.access.runtime.paths, TAB)
        self.refused(lambda: self.batch([["snapshot", "-i"], ["read"], ["click", "e1"]]))
        self.assertEqual(self.batch([["snapshot", "-i"], ["get", "url"]])["exit_code"], 0)

    def test_a_take_over_during_a_batch_holds_the_commands_after_it_and_reports_what_ran(self):
        paths = self.access.runtime.paths
        self.script = [batch_tests.step(writes=lambda _folder: takeover.take(paths, TAB)), batch_tests.step()]
        reply = self.batch([["wait", "4000"], ["goto", "https://example.com"], ["click", "e1"]])
        self.assertEqual([call["command"][0] for call in self.ran], ["wait"])
        self.assertEqual(reply["stopped"]["reason"], takeover.CODE)
        self.assertEqual((reply["stopped"]["index"], reply["stopped"]["not_run"]), (1, 2))
        self.assertIn("Do not retry", reply["stopped"]["message"])

    def test_after_handing_back_or_expiry_the_agents_act_again(self):
        paths = self.access.runtime.paths
        takeover.take(paths, TAB)
        self.refused(lambda: self.command(["goto", "https://example.com"]))
        takeover.hand_back(paths)
        self.assertEqual(self.command(["goto", "https://example.com"])["exit_code"], 0)
        takeover.take(paths, TAB, now=time.time() - takeover.EXPIRY - 1)
        self.assertEqual(self.batch([["click", "e1"]])["exit_code"], 0)

    def test_the_refusal_reaches_the_agent_as_its_own_error_code(self):
        self.assertEqual(http_status(SimpleNamespace(status="error", error={"code": takeover.CODE})), 422)


class ControlRouteTest(live_tests.RouteTest):
    """The owner's new routes under ``browser-live``: owner only, from this dashboard only, checked bodies."""

    def setUp(self):
        super().setUp()
        self.navigated, self.closed_tabs = [], []
        for name, value in (("navigate", lambda _runtime, agent, tab, action: self.navigated.append((agent, tab, action)) or
                             {"tab": tab, "action": action, "moved": True}),
                            ("close_tab", lambda _runtime, agent, tab: self.closed_tabs.append((agent, tab)) or
                             {"tab": tab, "closed": True})):
            patcher = mock.patch.object(live, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, tail, body, **extra):
        return self.call(Request("POST", body=body, **extra), [tail])

    def refusal(self, tail, body, **extra):
        with self.assertRaises(DomainError) as refused:
            self.post(tail, body, **extra)
        return refused.exception

    def test_back_forward_reload_and_close_tab_reach_the_browser(self):
        self.assertEqual(self.post("navigate", {"tab": TAB, "action": "back"})["data"], {"tab": TAB, "action": "back", "moved": True})
        self.assertEqual(self.post("close-tab", {"tab": TAB})["data"], {"tab": TAB, "closed": True})
        self.assertEqual((self.navigated, self.closed_tabs), ([(AGENT, TAB, "back")], [(AGENT, TAB)]))

    def test_take_over_and_hand_back(self):
        taken = self.post("control", {"action": "take", "tab": TAB})["data"]["control"]
        self.assertEqual((taken["owner_control"], taken["tab"]), (True, TAB))
        self.assertEqual(self.post("control", {"action": "take"})["data"]["control"]["since"], taken["since"])
        self.assertEqual(self.call(Request(), [])["data"]["control"]["owner_control"], True)
        self.assertEqual(self.post("control", {"action": "hand_back"})["data"], {"control": None})
        self.assertEqual(self.post("control", {"action": "hand_back"})["data"], {"control": None})
        self.assertIsNone(self.call(Request(), [])["data"]["control"])

    def test_the_owners_input_renews_a_take_over(self):
        takeover.take(self.paths, TAB, now=time.time() - takeover.EXPIRY + 5)
        with mock.patch.object(live, "view", return_value=SimpleNamespace(send=lambda events, order: None)):
            self.post("input", {"view": "view-1", "events": [{"type": "text", "text": "a"}]})
        self.assertGreater(takeover.state(self.paths)["expires_in"], takeover.EXPIRY - 60)

    def test_wrong_bodies_are_refused_as_validation_errors(self):
        for tail, body in (("navigate", {"tab": TAB}), ("navigate", {"tab": TAB, "action": "back", "url": "x"}),
                           ("close-tab", {}), ("close-tab", {"tab": TAB, "force": True}),
                           ("control", {}), ("control", {"action": "steal"}), ("control", {"action": "take", "tab": "../x"}),
                           ("control", {"action": ["take"]})):
            with self.subTest(tail=tail, body=body):
                error = self.refusal(tail, body)
                self.assertEqual((error.code, http_status(SimpleNamespace(status="error", error={"code": error.code}))),
                                 ("validation_error", 422))
        self.assertEqual((self.navigated, self.closed_tabs), ([], []))
        self.assertIsNone(takeover.state(self.paths))

    def test_a_body_that_is_not_an_object_is_an_invalid_request(self):
        for tail in ("navigate", "close-tab", "control"):
            with self.subTest(tail=tail):
                error = self.refusal(tail, [TAB])
                self.assertEqual((error.code, http_status(SimpleNamespace(status="error", error={"code": error.code}))),
                                 ("invalid_request", 400))

    def test_only_the_owners_dashboard_may_use_them(self):
        for tail, body in (("navigate", {"tab": TAB, "action": "reload"}), ("close-tab", {"tab": TAB}), ("control", {"action": "take"})):
            for context in (SimpleNamespace(principal_kind="agent", principal_id="owner"),
                            SimpleNamespace(principal_kind="human", principal_id="someone-else")):
                with self.subTest(tail=tail, context=context), self.assertRaises(DomainError) as refused:
                    self.call(Request("POST", body=body), [tail], context)
                self.assertEqual(refused.exception.code, "forbidden")
            with self.subTest(tail=tail, bearer=True):
                self.assertEqual(self.refusal(tail, body, headers={"authorization": "Bearer x"}).code, "forbidden")
                self.assertEqual(self.refusal(tail, body, headers={"sec-fetch-site": "cross-site"}).code, "csrf_required")
        self.assertEqual((self.navigated, self.closed_tabs), ([], []))
        self.assertIsNone(takeover.state(self.paths))

    def test_they_take_only_post(self):
        for tail in ("navigate", "close-tab", "control"):
            with self.subTest(tail=tail), self.assertRaises(DomainError) as refused:
                self.call(Request(), [tail])
            self.assertEqual(refused.exception.code, "not_found")

    def test_the_stream_asks_for_the_page_size_of_the_stage_and_says_when_the_browser_is_taken_over(self):
        takeover.take(self.paths, TAB)
        chunks = self.call(Request(query={"tab": TAB, "page": "1200x800"}, disconnect_after=1), ["stream"])
        self.assertEqual(self.pages, [[1200, 800]])
        self.assertIn("event: control", self.names(chunks))
        for page in ("1200", "1200x", "x800", "1200x800x1", "-5x800", "1e3x800"):
            with self.subTest(page=page), self.assertRaises(DomainError) as refused:
                self.call(Request(query={"tab": TAB, "page": page}), ["stream"])
            self.assertEqual(refused.exception.code, "validation_error")


# RouteTest's own tests run once, from its own module.
for _name in [name for name in vars(live_tests.RouteTest) if name.startswith("test_")]:
    setattr(ControlRouteTest, _name, None)


if __name__ == "__main__":
    unittest.main()
