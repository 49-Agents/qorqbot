"""The selected tab and its handoff are authoritative for both MCP calls and the owner's live view."""
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import threading

from qorqut.browser.access import BrowserAccess
from qorqut.browser.windows_edge import WindowsEdge
from qorqut.transport.auth import AuthenticatedPrincipal
from qorqut_operations.contracts import DomainError, Principal


AGENT, OTHER, SESSION, OWNER = (f"{number:08d}-0000-4000-8000-000000000000" for number in range(1, 5))


def signed_in(identity):
    """What sign-in returns for an agent. A session is an agent of its own, with its own ID."""
    return AuthenticatedPrincipal(Principal(identity, "agent", "Agent"), "credential", "registration")


class WindowsEdgeTest(TestCase):
    def setUp(self):
        self.log = []
        self.pages = [dict(id="A" * 32, title="First", url="https://a.test"),
                      dict(id="B" * 32, title="Second", url="https://b.test")]
        self.actor = signed_in(AGENT)

        def rpc(op, **fields):
            self.log.append((op, fields))
            if op == "tabs":
                return self.pages
            if op == "browser-acquire":
                return next(page for page in self.pages if page["id"] not in fields["exclude"]
                            and (not fields["tab"] or page["id"] == fields["tab"]))
            if op == "tab-command":
                return {"tab": self.pages[1], "output":"selected"}
            if op == "attach":
                return "view"
            if op == "command":
                return fields["tab"]
        self.edge = WindowsEdge(rpc)

    def select(self, expected=None, index=0, agent=AGENT):
        return self.edge.update(agent, "select", expected, self.pages[index]["id"])["handle"]

    def run_command(self, handle):
        return self.edge.tool(self.actor, "command", {"handle": handle, "command": ["get", "title"]})

    def test_local_default_waits_for_owner_and_allows_shared_override(self):
        with TemporaryDirectory() as directory, patch("qorqut.browser.windows_edge.host_kind", return_value="wsl"):
            root = Path(directory)
            (root / "config").mkdir()
            (root / "config/windows-edge-default-agent").write_text(AGENT + "\n")
            self.edge = WindowsEdge(self.edge.call, instance_root=root)
        self.assertTrue(self.edge.preferred(AGENT))
        self.assertFalse(self.edge.preferred(OTHER))
        with self.assertRaises(DomainError) as error:
            self.edge.tool(self.actor, "acquire", {})
        self.assertEqual(error.exception.code, "browser_not_ready")
        self.assertEqual(self.log, [])
        self.assertIsNone(self.edge.tool(self.actor, "acquire", {"browser_id": "other"}))
        self.edge.update(AGENT, "shared", None)
        self.assertFalse(self.edge.preferred(AGENT))
        self.assertIsNone(self.edge.tool(self.actor, "acquire", {}))
        handle = self.select()
        self.assertEqual(self.edge.tool(self.actor, "acquire", {})["handle"], handle)
        self.edge.update(AGENT, "disconnect", handle)
        self.assertTrue(self.edge.preferred(AGENT))

    def test_normal_browser_and_selected_page(self):
        self.assertIsNone(self.edge.tool(self.actor, "acquire", {}))
        handle = self.select()
        self.assertEqual(self.edge.tool(self.actor, "acquire", {})["handle"], handle)
        self.assertEqual(self.run_command(handle)["stdout"], self.pages[0]["id"])
        with self.assertRaises(DomainError):
            self.select(agent=OTHER)
        second = self.select(handle, 1)
        with self.assertRaises(DomainError):
            self.run_command(handle)
        self.assertEqual(self.run_command(second)["stdout"], self.pages[1]["id"])
        self.edge.update(AGENT, "disconnect", second)
        with self.assertRaises(DomainError):
            self.run_command(second)

    def test_browser_grant_acquires_switches_and_pauses_across_tabs(self):
        self.edge.supported = True
        self.edge.browser_agent = self.edge.default_agent = AGENT
        other_handle = self.select(agent=OTHER)
        acquired = self.edge.tool(self.actor, "acquire", {})
        handle = acquired["handle"]
        self.assertEqual(self.log[-1], ("browser-acquire", {"tab":None, "exclude":[self.pages[0]["id"]]}))
        self.edge.update(OTHER, "disconnect", other_handle)
        self.assertEqual(self.run_command(handle)["stdout"], self.pages[1]["id"])
        self.edge.update(AGENT, "disconnect", handle)
        self.assertIsNone(self.edge.tool(self.actor, "acquire", {}))
        handle = self.edge.update(AGENT, "connect", None)["handle"]
        view = self.edge.open_view(AGENT, handle, self.pages[0]["id"], 500)
        actions = [["tab-select", self.pages[1]["id"]], ["get", "title"]]
        result = self.edge.tool(self.actor, "command", {"handle":handle, "commands":actions})
        self.assertEqual(result["results"][1]["stdout"], self.pages[1]["id"])
        with self.assertRaises(DomainError):
            view.send([{"type":"text", "text":"stale view"}])
        paused = self.edge.update(AGENT, "pause", handle)
        self.assertTrue(self.edge.tool(self.actor, "acquire", {})["paused"])
        with self.assertRaises(DomainError):
            self.edge.tool(self.actor, "command", {"handle":paused["handle"], "command":["tab-close"]})
        self.assertIsNone(self.edge.tool(signed_in(OTHER), "acquire", {}))
        with self.assertRaises(DomainError):
            self.edge.update(OTHER, "connect", None)

    def test_takeover_serializes_with_in_flight_action_and_revokes_old_view(self):
        handle = self.select()
        view = self.edge.open_view(AGENT, handle, self.pages[0]["id"], 500)
        dispatch, proceed, paused = threading.Event(), threading.Event(), threading.Event()
        original = self.edge.call

        def wait_for_action(op, **fields):
            if op == "command":
                dispatch.set()
                self.assertTrue(proceed.wait(3))
            return original(op, **fields)
        self.edge.call = wait_for_action
        command = threading.Thread(target=self.run_command, args=(handle,))
        command.start()
        self.assertTrue(dispatch.wait(3))
        def pause():
            self.edge.update(AGENT, "pause", handle)
            paused.set()
        handoff = threading.Thread(target=pause)
        handoff.start()
        self.assertFalse(paused.wait(.05))
        proceed.set()
        command.join(3)
        handoff.join(3)
        self.assertTrue(paused.is_set())
        current = self.edge.state(AGENT)["handle"]
        with self.assertRaises(DomainError):
            self.run_command(current)
        with self.assertRaises(DomainError):
            view.send([{"type": "text", "text": "stale"}])
        view.close()
        owner_view = self.edge.open_view(AGENT, current, self.pages[0]["id"], 500)
        owner_view.send([{"type": "text", "text": "manual"}])
        self.assertEqual(self.log[-1][1]["method"], "Input.insertText")
        resumed = self.edge.update(AGENT, "resume", current)["handle"]
        with self.assertRaises(DomainError):
            owner_view.send([{"type": "text", "text": "stale"}])
        owner_view.close()
        self.assertEqual(self.run_command(resumed)["exit_code"], 0)

    def test_a_shared_tab_reaches_only_the_agent_it_was_shared_with(self):
        handle = self.select()
        session = signed_in(SESSION)
        expert = AuthenticatedPrincipal(Principal(OWNER, "human", "Owner"), "credential", expert_session_id="expert")
        for caller, code in ((session, "stale_browser_handle"), (expert, "forbidden")):
            with self.subTest(caller=caller.principal.id):
                with self.assertRaises(DomainError) as error:
                    self.edge.tool(caller, "command", {"handle": handle, "command": ["get", "title"]})
                self.assertEqual(error.exception.code, code)
                self.assertIsNone(self.edge.tool(caller, "acquire", {}))
        with self.assertRaises(DomainError) as error:
            self.edge.tool(expert, "acquire", {"browser_id": "windows-edge"})
        self.assertEqual(error.exception.code, "forbidden")
        self.assertEqual(self.log, [("tabs", {})])
        own = self.select(index=1, agent=SESSION)
        self.assertEqual(self.edge.tool(session, "acquire", {})["handle"], own)
        self.assertEqual(self.run_command(handle)["stdout"], self.pages[0]["id"])

    def test_browser_calls_reach_the_shared_browser_and_the_edge_tab(self):
        access = BrowserAccess(SimpleNamespace())
        access.edge = self.edge
        with patch.object(access, "worker", return_value={"status": "shared browser"}):
            self.assertEqual(access.tool(self.actor, "acquire", {}), {"status": "shared browser"})
            handle = self.select()
            self.assertEqual(access.tool(self.actor, "acquire", {})["handle"], handle)
            self.assertEqual(access.tool(signed_in(SESSION), "acquire", {}), {"status": "shared browser"})
