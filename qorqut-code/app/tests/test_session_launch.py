"""Launching a session by its model-list entry (``managed_runtime/session_models.py``, ``manager.py``): the list's loader and
seed, the executable and client home an entry decides, a wrapper that ``exec``s into the client, the live model change, and
the start-timing line. The stored session row is a stand-in for ``qorqut.sessions.store.get``; no real client or model runs."""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock

from qorqut.managed_runtime import session_models, session_timing
from qorqut_operations.contracts import DomainError
from qorqut.bootstrap.native_binding import HEADLESS

from test_managed_manager import AGENT, ManagerFixture

SESSION_PROFILE = {"agent_id": AGENT, "workspace": "/w", "profile_json": json.dumps({"role": {"id": "session"}})}


def executable(path, text="#!/bin/sh\nexec true\n"):
    Path(path).write_text(text)
    Path(path).chmod(0o755)
    return str(path)


class ModelListCase(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="session models ")).resolve()
        self.addCleanup(shutil.rmtree, self.base, True)
        (self.base / "config").mkdir()
        self.wrapper = executable(self.base / "claude-wrapper")

    def write(self, document):
        session_models.path(self.base).write_text(json.dumps(document))

    def document(self, **extra):
        return {"default": "sonnet", "models": [
            {"name": "sonnet", "client": "claude", "model": "claude-sonnet-5-5"},
            {"name": "terra", "client": "codex", "model": "gpt-6.1-terra"},
            {"name": "luna", "client": "codex", "model": "gpt-6-luna", "home": "/codex/home"},
            {"name": "glm", "client": "claude", "command": self.wrapper, "home": "/claude/home"}], **extra}


class LoaderTests(ModelListCase):
    def test_resolution_follows_the_name_then_the_client_then_the_default(self):
        self.write(self.document())
        self.assertEqual(session_models.resolve(self.base)["name"], "sonnet")
        self.assertEqual(session_models.resolve(self.base, "luna")["home"], "/codex/home")
        self.assertEqual(session_models.resolve(self.base, client="codex")["name"], "terra")
        self.assertEqual(session_models.resolve(self.base, client="claude")["name"], "sonnet")
        self.assertNotIn("model", session_models.resolve(self.base, "glm"))
        for name, client in (("terra", "claude"), ("nope", None), (None, "gemini")):
            with self.assertRaises(DomainError) as caught:
                session_models.resolve(self.base, name, client)
            self.assertEqual(caught.exception.code, "validation_error")

    def test_a_command_that_is_not_an_executable_file_disables_only_that_entry_at_load(self):
        document = self.document()
        name = document["models"][3]["name"]
        document["models"][3]["command"] = str(self.base / "missing")
        self.write(document)
        names = [item["name"] for item in session_models.load(self.base)["models"]]
        self.assertNotIn(name, names)
        self.assertEqual(len(names), len(document["models"]) - 1)
        with self.assertRaises(DomainError):
            session_models.resolve(self.base, name)
        with self.assertRaises(DomainError):            # writing stays strict
            session_models.validate(document)
        (self.base / "plain").write_text("x")
        document["models"][3]["command"] = str(self.base / "plain")
        self.write(document)
        self.assertNotIn(name, [item["name"] for item in session_models.load(self.base)["models"]])

    def test_a_missing_file_gives_the_two_defaults_and_a_malformed_one_is_unavailable(self):
        self.assertEqual([item["name"] for item in session_models.load(self.base)["models"]], ["sonnet", "haiku"])
        session_models.path(self.base).write_text("{not json")
        with self.assertRaises(DomainError) as caught:
            session_models.load(self.base)
        self.assertEqual(caught.exception.code, "operation_unavailable")

    def test_the_seed_keeps_claude_and_codex_entries_and_adds_the_two_defaults(self):
        source = {"models": {
            "gpt-6-luna": {"backend": "codex"},
            "acme-glm": {"backend": "claude-code", "claude_command": self.wrapper},
            "claude-opus-5-5": {"backend": "claude-code"},
            "pinned": {"backend": "claude-code", "model": "claude-x-1"},
            "gone": {"backend": "claude-code", "claude_command": str(self.base / "gone")},
            "gemini-4-neon": {"backend": "gemini"}, "ds": {"backend": "deepseek", "claude_command": "claude-deepseek"}}}
        seeded = session_models.seed_document(source)
        by_name = {item["name"]: item for item in seeded["models"]}
        self.assertEqual(seeded["default"], "sonnet")
        self.assertEqual(by_name["sonnet"], {"name": "sonnet", "client": "claude", "model": "claude-sonnet-5-6"})
        self.assertEqual(by_name["haiku"]["model"], "claude-haiku-5-5")
        self.assertEqual(by_name["gpt-6-luna"], {"name": "gpt-6-luna", "client": "codex", "model": "gpt-6-luna"})
        self.assertEqual(by_name["acme-glm"], {"name": "acme-glm", "client": "claude", "command": self.wrapper})
        self.assertEqual(by_name["claude-opus-5-5"]["model"], "claude-opus-5-5")
        self.assertEqual(by_name["pinned"]["model"], "claude-x-1")
        self.assertEqual(set(by_name), {"sonnet", "haiku", "gpt-6-luna", "acme-glm", "claude-opus-5-5", "pinned"})

    def test_an_entry_states_its_limits_as_plain_values(self):
        limited = {"name": "text", "client": "claude", "model": "x", "pictures": False, "web_search": False,
                   "context_tokens": 200_000, "note": "For long plain work."}
        self.assertEqual(session_models.validate({"default": "text", "models": [limited]})["models"], [limited])
        for bad in ({"pictures": "no"}, {"context_tokens": 5}, {"context_tokens": True}, {"note": "two\nlines"},
                    {"tool_search": "no"}):
            with self.subTest(bad), self.assertRaises(DomainError):
                session_models.validate({"default": "text", "models": [{**limited, **bad}]})
        # How the tool forms reach the client is not a limit of the work, and the client takes it at its start.
        plain = {"name": "text", "client": "claude", "model": "x"}
        self.assertEqual(session_models.limits({**plain, "tool_search": False}), [])
        host = Mock()
        host.close.return_value = {"status": "ok"}
        self.assertFalse(session_models.change(host, plain, {**plain, "name": "wrapped", "tool_search": False}))
        host.command.assert_not_called()


class SessionLaunchTests(ManagerFixture, ModelListCase):
    def setUp(self):
        ManagerFixture.setUp(self)
        ModelListCase.setUp(self)
        self.paths.instance_root = self.base
        self.row = {"client": "claude", "model": "sonnet", "effort": "high", "started_at": None}
        self.manager._session_row_source = lambda agent_id: self.row
        self.write(self.document())

    def spec(self):
        self.manager.ensure_open(SESSION_PROFILE, 30)
        return self.launcher.started[-1][1]

    def test_an_entry_with_a_model_starts_the_standard_client_with_that_model_and_effort(self):
        spec = self.spec()
        self.assertEqual(spec["executable"], str(self.cli))
        self.assertEqual((spec["client"], spec["model"], spec["effort"]), ("claude", "claude-sonnet-5-5", "high"))
        self.assertEqual(spec["args"][spec["args"].index("--model") + 1], "claude-sonnet-5-5")
        self.assertNotIn("--append-system-prompt", spec["args"])                   # an entry without limits: as before

    def test_a_model_with_limits_is_started_without_what_it_cannot_do_and_told_so(self):
        document = self.document()
        document["models"] += [
            {"name": "text", "client": "claude", "model": "x", "pictures": False, "web_search": False, "note": "Plain work."},
            {"name": "codex-text", "client": "codex", "model": "x", "web_search": False}]
        self.write(document)
        self.row.update(model="text")
        args = self.spec()["args"]
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertIn("WebSearch", settings["permissions"]["deny"])
        self.assertEqual({"PreToolUse", "PostToolUse"} - set(settings["hooks"]), set())
        self.assertIn("takes no pictures and no PDF pages; has no web search; Plain work.",
                      args[args.index("--append-system-prompt") + 1])
        prepared = self.base / "prepared.json"
        prepared.write_text(json.dumps({"permissions": {"deny": ["TodoWrite"]}, "hooks": {"Stop": []}}))
        args = session_models.limited_arguments("claude", document["models"][-2], ["--settings", str(prepared)])
        settings = json.loads(args[1])
        self.assertEqual((settings["permissions"]["deny"], "Stop" in settings["hooks"]), (["TodoWrite", "WebSearch"], True))
        args = session_models.limited_arguments("codex", document["models"][-1], [])
        self.assertEqual(args[:3], ["-c", 'web_search="disabled"', "-c"])
        self.assertIn("has no web search", args[3])

    def test_a_picture_never_reaches_a_model_that_takes_none(self):
        def hook(event):
            done = subprocess.run([sys.executable, "-I", "-S", str(session_models.PICTURE_HOOK)], input=json.dumps(event),
                                  capture_output=True, text=True, timeout=30, check=True)
            return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout else None
        read = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "/w/Shot.PNG"}}
        self.assertEqual(hook(read)["permissionDecision"], "deny")
        self.assertIsNone(hook({**read, "tool_input": {"file_path": "/w/notes.md"}}))
        text = {"type": "text", "text": "Saved."}
        after = {"hook_event_name": "PostToolUse", "tool_name": "mcp__x__shot",
                 "tool_response": [text, {"type": "image", "source": {"type": "base64", "data": "aGk="}}]}
        kept, replaced = hook(after)["updatedToolOutput"]
        self.assertEqual((kept, replaced["type"]), (text, "text"))
        self.assertIn("takes no pictures", replaced["text"])
        self.assertIsNone(hook({**after, "tool_response": [text]}))

    def test_a_wrapper_entry_runs_its_command_with_its_home_and_passes_no_model(self):
        self.row.update(model="glm", effort=None)
        spec = self.spec()
        self.assertEqual(spec["executable"], self.wrapper)
        self.assertEqual(spec["env"]["CLAUDE_CONFIG_DIR"], "/claude/home")
        self.assertNotIn("--model", spec["args"])
        self.assertIsNone(spec["model"])

    def test_a_codex_entry_decides_the_client_and_the_codex_home(self):
        self.row.update(client="codex", model="luna", effort="medium")
        executable(self.base / "codex")
        self.manager._executable = str(self.base / "codex")
        spec = self.spec()
        self.assertEqual((spec["client"], spec["env"]["CODEX_HOME"]), ("codex", "/codex/home"))
        self.assertEqual(spec["args"][spec["args"].index("--model") + 1], "gpt-6-luna")

    def test_a_client_that_differs_from_the_entry_is_refused_and_nothing_starts(self):
        self.row.update(client="codex", model="sonnet")
        with self.assertRaises(Exception):
            self.manager.ensure_open(SESSION_PROFILE, 30)
        self.assertEqual(self.launcher.started, [])

    def test_a_wrapper_that_execs_into_the_client_has_the_clients_process_name(self):
        """The wrapper replaces itself with ``claude``, so the process (same pid) keeps the name the identity checks accept."""
        real = executable(self.base / "claude", "#!/bin/sh\nexec sleep 30\n")
        os.remove(real)
        os.symlink(shutil.which("sleep"), real)
        wrapper = executable(self.base / "wrap", f"#!/bin/sh\nexec '{real}' 30\n")
        process = subprocess.Popen([wrapper])
        self.addCleanup(process.kill)
        deadline = time.time() + 5
        name = None
        while time.time() < deadline:
            name = Path(f"/proc/{process.pid}/comm").read_text().strip() if Path("/proc").exists() else "claude"
            if name == "claude":
                break
            time.sleep(0.05)
        self.assertIn(name, HEADLESS["claude-code"])


class TimingTests(unittest.TestCase):
    def test_the_line_names_both_times_once(self):
        lines = []
        timing = session_timing.StartTiming(lambda agent: "2026-12-18T10:00:00.000Z", lines.append)
        timing.feed("s1", [{"type": "host_state", "ts": "2026-12-18T10:00:01.000Z"},
                           {"type": "turn_started", "ts": "2026-12-18T10:00:02.500Z"},
                           {"type": "usage", "ts": "2026-12-18T10:00:07.000Z"}])
        timing.feed("s1", [{"type": "assistant", "ts": "2026-12-18T10:00:09.000Z"}])
        self.assertEqual(lines, ["session_start_timing session=s1 to_turn_started_ms=2500 to_first_response_ms=7000"])

    def test_an_agent_that_is_not_a_session_costs_one_lookup(self):
        calls = []
        timing = session_timing.StartTiming(lambda agent: calls.append(agent))
        for _ in range(3):
            timing.feed("w", [{"type": "turn_started", "ts": "2026-12-18T10:00:00Z"}])
        self.assertEqual(calls, ["w"])


if __name__ == "__main__":
    unittest.main()
