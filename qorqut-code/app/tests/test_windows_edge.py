"""The selected tab and its handoff are authoritative for both MCP calls and the owner's live view."""
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import threading

from qorqut.browser.windows_edge import WindowsEdge
from qorqut_operations.contracts import DomainError


class WindowsEdgeTest(TestCase):
    def setUp(self):
        self.log = []
        self.pages = [dict(id="A" * 32, title="First", url="https://a.test"),
                      dict(id="B" * 32, title="Second", url="https://b.test")]
        self.actor = SimpleNamespace(principal=SimpleNamespace(id="agent"), registration_id="r",
                                     credential_id="c", delegation_assignment_id=None)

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

    def select(self, expected=None, index=0, agent="agent"):
        return self.edge.update(agent, "select", expected, self.pages[index]["id"])["handle"]

    def run_command(self, handle):
        return self.edge.tool(self.actor, "command", {"handle": handle, "command": ["get", "title"]})

    def test_local_default_waits_for_owner_and_allows_shared_override(self):
        with TemporaryDirectory() as directory, patch("platform.system", return_value="Linux"), patch(
                "platform.release", return_value="microsoft-standard-WSL2"):
            root = Path(directory)
            (root / "config").mkdir()
            (root / "config/windows-edge-default-agent").write_text("agent\n")
            self.edge = WindowsEdge(self.edge.call, instance_root=root)
        self.assertTrue(self.edge.preferred("agent"))
        self.assertFalse(self.edge.preferred("other"))
        with self.assertRaises(DomainError) as error:
            self.edge.tool(self.actor, "acquire", {})
        self.assertEqual(error.exception.code, "browser_not_ready")
        self.assertEqual(self.log, [])
        self.assertIsNone(self.edge.tool(self.actor, "acquire", {"browser_id": "other"}))
        self.edge.update("agent", "shared", None)
        self.assertFalse(self.edge.preferred("agent"))
        self.assertIsNone(self.edge.tool(self.actor, "acquire", {}))
        handle = self.select()
        self.assertEqual(self.edge.tool(self.actor, "acquire", {})["handle"], handle)
        self.edge.update("agent", "disconnect", handle)
        self.assertTrue(self.edge.preferred("agent"))

    def test_normal_browser_and_selected_page(self):
        self.assertIsNone(self.edge.tool(self.actor, "acquire", {}))
        handle = self.select()
        self.assertEqual(self.edge.tool(self.actor, "acquire", {})["handle"], handle)
        self.assertEqual(self.run_command(handle)["stdout"], self.pages[0]["id"])
        with self.assertRaises(DomainError):
            self.select(agent="other")
        second = self.select(handle, 1)
        with self.assertRaises(DomainError):
            self.run_command(handle)
        self.assertEqual(self.run_command(second)["stdout"], self.pages[1]["id"])
        self.edge.update("agent", "disconnect", second)
        with self.assertRaises(DomainError):
            self.run_command(second)

    def test_browser_grant_acquires_switches_and_pauses_across_tabs(self):
        self.edge.supported = True
        self.edge.browser_agent = self.edge.default_agent = "agent"
        other_handle = self.select(agent="other")
        acquired = self.edge.tool(self.actor, "acquire", {})
        handle = acquired["handle"]
        self.assertEqual(self.log[-1], ("browser-acquire", {"tab":None, "exclude":[self.pages[0]["id"]]}))
        self.edge.update("other", "disconnect", other_handle)
        self.assertEqual(self.run_command(handle)["stdout"], self.pages[1]["id"])
        self.edge.update("agent", "disconnect", handle)
        self.assertIsNone(self.edge.tool(self.actor, "acquire", {}))
        handle = self.edge.update("agent", "connect", None)["handle"]
        view = self.edge.open_view("agent", handle, self.pages[0]["id"], 500)
        actions = [["tab-select", self.pages[1]["id"]], ["get", "title"]]
        result = self.edge.tool(self.actor, "command", {"handle":handle, "commands":actions})
        self.assertEqual(result["results"][1]["stdout"], self.pages[1]["id"])
        with self.assertRaises(DomainError):
            view.send([{"type":"text", "text":"stale view"}])
        paused = self.edge.update("agent", "pause", handle)
        self.assertTrue(self.edge.tool(self.actor, "acquire", {})["paused"])
        with self.assertRaises(DomainError):
            self.edge.tool(self.actor, "command", {"handle":paused["handle"], "command":["tab-close"]})
        self.actor.principal.id = "other"
        self.assertIsNone(self.edge.tool(self.actor, "acquire", {}))
        with self.assertRaises(DomainError):
            self.edge.update("other", "connect", None)

    def test_takeover_serializes_with_in_flight_action_and_revokes_old_view(self):
        handle = self.select()
        view = self.edge.open_view("agent", handle, self.pages[0]["id"], 500)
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
            self.edge.update("agent", "pause", handle)
            paused.set()
        handoff = threading.Thread(target=pause)
        handoff.start()
        self.assertFalse(paused.wait(.05))
        proceed.set()
        command.join(3)
        handoff.join(3)
        self.assertTrue(paused.is_set())
        current = self.edge.state("agent")["handle"]
        with self.assertRaises(DomainError):
            self.run_command(current)
        with self.assertRaises(DomainError):
            view.send([{"type": "text", "text": "stale"}])
        view.close()
        owner_view = self.edge.open_view("agent", current, self.pages[0]["id"], 500)
        owner_view.send([{"type": "text", "text": "manual"}])
        self.assertEqual(self.log[-1][1]["method"], "Input.insertText")
        resumed = self.edge.update("agent", "resume", current)["handle"]
        with self.assertRaises(DomainError):
            owner_view.send([{"type": "text", "text": "stale"}])
        owner_view.close()
        self.assertEqual(self.run_command(resumed)["exit_code"], 0)

    def test_revoked_wrong_agent_and_delegated_handles(self):
        handle = self.select()
        self.actor.principal.id = "other"
        with self.assertRaises(DomainError):
            self.run_command(handle)
        self.actor.principal.id = "agent"
        self.actor.delegation_assignment_id = "assignment"
        with self.assertRaises(DomainError):
            self.run_command(handle)
        self.assertIsNone(self.edge.tool(self.actor, "acquire", {}))
