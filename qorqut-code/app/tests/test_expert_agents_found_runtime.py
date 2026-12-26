"""A conversation found on disk, opened by Qorqbot's runtime: the takeover and the class-less folder.

The signal test uses a real child process this file starts and stops itself; nothing here touches a real client, a real
home or the service.
"""
import isolated_cli_environment  # noqa: F401 - keeps the real client homes out of the launch environment

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from qorqut_operations.contracts import DomainError
from qorqut.managed_runtime import state as layout

from qorqut.managed_runtime import claude_driver, codex_driver, launcher
from qorqut.expert_agents import found as found_module
from qorqut.expert_agents import prepare as prepare_module
from qorqut.expert_agents import runtime as runtime_module
from qorqut.expert_agents.store import FOUND_FIELDS

SESSION = "abc234"
OTHER_SESSION = "def567"
UUID = "11111111-1111-4111-8111-111111111111"
CLASS = "business-planner"
ENDPOINT = "http://127.0.0.1:1096"
CONVERSATION = "c0ffee00-1111-4111-8111-111111111111"


class FakeStore:
    """Only the store methods this runtime calls for a found conversation."""

    def __init__(self, row):
        self.row, self.calls = row, []

    def get(self, session_id):
        self.calls.append(("get", session_id))
        if session_id != self.row.get("id"):
            raise DomainError("not_found", "No session matches this identifier")
        return dict(self.row)

    def list(self):
        return [] if self.row.get("archived") else [dict(self.row)]


class FakeClient:
    def __init__(self, on_close=None):
        self.status_reply, self.sent, self.closed = {}, [], False
        self.on_close = on_close

    def command(self, name, **options):
        return {"status": "ok", "accepted": True}

    def status(self):
        return self.status_reply

    def events(self, since=0):
        return {"events": [], "next": since, "seq": since}

    def send(self, text, message_uuid, steer=False):
        self.sent.append((text, message_uuid, steer))
        return {"status": "ok"}

    def interrupt(self):
        return {"status": "ok", "sent": True}

    def close(self, mode="graceful"):
        self.closed = True
        if self.on_close is not None:
            self.on_close()
        return {"status": "ok"}


class FakeHost:
    def __init__(self, instance, client):
        self.agent_id, self.instance, self.state, self.held = UUID, instance, "ready", client

    def client(self):
        return self.held


class FakeLauncher:
    def __init__(self):
        self.hosts, self.specs = {}, []

    def inspect_host(self, state_dir):
        host = self.hosts.get(Path(state_dir).name)
        return SimpleNamespace(status="running" if host is not None else "absent", reason="", host=host)

    def start_host(self, state_dir, spec, timeout=None):
        name = Path(state_dir).name
        self.specs.append(dict(spec))
        if name not in self.hosts:
            client = FakeClient(on_close=lambda: self.hosts.pop(name, None))
            self.hosts[name] = FakeHost("instance-%d" % len(self.specs), client)
        return self.hosts[name]


class FoundOpen(unittest.TestCase):
    def setUp(self):
        isolated_cli_environment.isolate(self)
        base = Path(tempfile.mkdtemp(prefix="expert-found-open-")).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        self.base = base
        self.operations = base / "operations"
        self.root = self.operations / "expert-agents"
        self.root.mkdir(parents=True)
        self.claude = base / "claude"
        self.claude_b = base / "claude-b"
        self.claude.mkdir()
        self.claude_b.mkdir()
        self.work = self.root / "work" / CLASS / SESSION
        self.work.mkdir(parents=True)
        self.transcripts = {}
        for name, replacement in (
                ("load_class", lambda root, class_id: SimpleNamespace(instructions="Work.", message_hook="Hook.",
                                                                      tools=SimpleNamespace(web="none"))),
                ("find_executable", lambda program, env: "/opt/" + program),
                ("transcript_path", lambda provider, conversation_id, folder, env:
                    self.transcripts.get(str(conversation_id)))):
            patcher = mock.patch.object(runtime_module, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.discovery = found_module.FoundConversations(
            self.root, homes=lambda: [(found_module.CLAUDE, str(self.claude), True)])
        self.row = self.found_row()
        self.store = FakeStore(self.row)
        self.launcher = FakeLauncher()
        self.runtime = runtime_module.ExpertRuntime(
            operations_root=self.operations, store=self.store, classes_root=self.root, endpoint=ENDPOINT,
            issue_credential=lambda session_id, class_id: "token", defaults=lambda provider: ("opus", "medium"),
            launcher=self.launcher, discovery=self.discovery)

    # -- a conversation as the store keeps it, and the file behind it

    def transcript(self, cwd=None, conversation=CONVERSATION, model="claude-sonnet-5"):
        folder = self.base / "projects" / "conversation"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (conversation + ".jsonl")
        path.write_text("\n".join(json.dumps(record) for record in (
            {"type": "user", "cwd": str(cwd or self.work), "timestamp": "2026-12-15T10:00:00.000Z",
             "message": {"role": "user", "content": [{"type": "text", "text": "Plan the quarter"}]}},
            {"type": "assistant", "cwd": str(cwd or self.work), "timestamp": "2026-12-15T10:00:05.000Z",
             "message": {"role": "assistant", "model": model, "content": [{"type": "text", "text": "Working"}]}})) + "\n",
            encoding="utf-8")
        self.transcripts[conversation] = path
        return path

    def codex_transcript(self, cwd=None, conversation=CONVERSATION):
        folder = self.base / "projects" / "codex"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2026-12-15T10-00-00-{conversation}.jsonl"
        path.write_text("\n".join(json.dumps(record) for record in (
            {"timestamp": "2026-12-15T10:00:00.000Z", "type": "session_meta", "payload": {"cwd": str(cwd or self.root)}},
            {"timestamp": "2026-12-15T10:00:01.000Z", "type": "turn_context",
             "payload": {"cwd": str(cwd or self.root), "model": "gpt-6"}},
            {"timestamp": "2026-12-15T10:00:02.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Build"}]}})) + "\n",
            encoding="utf-8")
        self.transcripts[conversation] = path
        return path

    def found_row(self, **overrides):
        conversation = overrides.pop("conversation", CONVERSATION)
        path = self.transcript(overrides.get("cwd"), conversation)
        row = {"id": SESSION, "uuid": UUID, "client": "claude", "conversation_id": conversation,
               "home": str(self.claude), "default_home": True, "path": str(path), "cwd": str(self.work),
               "class": CLASS, "group": None, "name": "", "title": "Quarter plan", "first_message": "Plan the quarter",
               "state": "open", "archived": False, "model": None, "effort": None,
               "created_at": "2026-12-15T09:00:00.000Z", "updated_at": "2026-12-15T09:00:00.000Z",
               "last_active_at": "2026-12-15T10:00:05.000Z", "last_reply_at": None, "seen_at": None}
        row.update(overrides)
        self.assertEqual(set(row), set(FOUND_FIELDS))
        return row

    def child(self, command=("sleep", "60")):
        process = subprocess.Popen(list(command))
        self.addCleanup(_stop, process)
        return process

    def live_record(self, process, status="idle", started=None, entrypoint="claude-desktop", conversation=CONVERSATION):
        folder = self.claude / "sessions"
        folder.mkdir(parents=True, exist_ok=True)
        ticks = started if started is not None else int(layout.process_ticks(layout.process_identity(process.pid)))
        record = {"pid": process.pid, "sessionId": conversation, "cwd": str(self.work), "procStart": ticks,
                  "name": "Quarter", "nameSource": "user", "entrypoint": entrypoint, "status": status}
        (folder / f"{process.pid}.json").write_text(json.dumps(record), encoding="utf-8")
        return record

    def state_dir(self):
        return self.runtime.runtime_root / UUID

    # -- the takeover

    def test_an_idle_client_is_closed_and_the_host_starts_on_the_same_conversation(self):
        held, control = self.child(), self.child()
        self.live_record(held)
        status = self.runtime.open(SESSION)
        self.assertTrue(status["open"])
        held.wait(5)
        self.assertIsNotNone(held.returncode, "the idle client that held the conversation was asked to end")
        self.assertIsNone(control.poll(), "no other process is signalled")
        (spec,) = self.launcher.specs
        self.assertEqual(spec["resume_session_id"], CONVERSATION, "the same conversation goes on")
        self.assertEqual(spec["folder"], str(self.work))
        self.assertEqual(spec["client"], "claude")
        self.assertEqual(spec["model"], "claude-sonnet-5", "the model the transcript used last")
        self.assertIsNone(spec["env"]["CLAUDE_CONFIG_DIR"], "the default home is reached with the variable removed")
        self.assertEqual(json.loads((self.state_dir() / "session.json").read_text())["session_id"], SESSION)

    def test_the_default_home_is_removed_from_the_environment_the_client_process_gets(self):
        # The service runs with its own CLAUDE_CONFIG_DIR, and the host inherits it: leaving the variable out of the
        # session's environment would leave the client on the service's home.
        self.assertTrue(os.environ.get("CLAUDE_CONFIG_DIR"), "the service runs with a home of its own")
        env = self.runtime._environment("claude", self.row)
        self.assertIn("CLAUDE_CONFIG_DIR", env, "a default home is an empty value, not an absent key")
        self.assertIsNone(env["CLAUDE_CONFIG_DIR"])
        with mock.patch.object(runtime_module, "find_executable", lambda program, env: "/opt/claude"):
            spec = self.runtime._spec(self.row, self.work, self.state_dir(), provider="claude", env=env)
        state_dir = self.state_dir()
        state_dir.mkdir(parents=True)
        launcher.prepare_launch(state_dir, spec)
        stored = json.loads((state_dir / layout.LAUNCH_FILE).read_text())
        self.assertIsNone(stored["env"]["CLAUDE_CONFIG_DIR"], "launch.json keeps the removal")
        driver = claude_driver.ClaudeSession(self.work, "/opt/claude", env=stored["env"])
        self.assertNotIn("CLAUDE_CONFIG_DIR", driver._env, "the client process does not get the service's home")
        self.assertEqual(driver._env["HOME"], os.environ["HOME"])
        # The readers on the way take the empty value: the client search and Claude's own transcript path fall back to the
        # home the process has.
        from qorqut import agent_cli_launch
        self.assertIn("PATH", agent_cli_launch.search_environment(env))
        self.assertEqual(Path(claude_driver._transcript_path(str(self.work), CONVERSATION, env)).parent.parent,
                         Path(os.environ["HOME"]) / ".claude" / "projects")

        # A home of its own travels by value, and reaches the client.
        other = self.row | {"default_home": False, "home": str(self.claude_b)}
        driver = claude_driver.ClaudeSession(self.work, "/opt/claude", env=self.runtime._environment("claude", other))
        self.assertEqual(driver._env["CLAUDE_CONFIG_DIR"], str(self.claude_b))

        # The options screen reads the model by the same rule the start uses: the transcript's last model for a found
        # row without a choice of its own, never the role's default it will not run on.
        self.assertEqual(self.runtime.option_defaults(self.row), ("claude-sonnet-5", "medium"))
        self.assertEqual(self.runtime.option_defaults({**self.row, "model": "haiku"}), ("claude-sonnet-5", "medium"))

        # Codex follows the same road: its variable is removed for the default home and passed for another one.
        codex_row = self.row | {"client": "codex", "default_home": True, "home": str(self.claude),
                                "conversation_id": CONVERSATION}
        env = self.runtime._environment("codex", codex_row)
        self.assertIsNone(env["CODEX_HOME"])
        self.assertNotIn("CODEX_HOME", codex_driver.CodexSession(self.work, "/opt/codex", env=env)._env)
        codex_row.update(default_home=False, home=str(self.claude_b))
        self.assertEqual(codex_driver.CodexSession(self.work, "/opt/codex",
                                                  env=self.runtime._environment("codex", codex_row))._env["CODEX_HOME"],
                         str(self.claude_b))

    def test_a_conversation_of_another_home_is_resumed_with_that_home(self):
        self.row.update(home=str(self.claude_b), default_home=False)
        self.runtime.open(SESSION)
        (spec,) = self.launcher.specs
        self.assertEqual(spec["env"]["CLAUDE_CONFIG_DIR"], str(self.claude_b))

    def test_a_busy_client_is_refused_and_nothing_is_signalled(self):
        held = self.child()
        self.live_record(held, status="busy")
        with self.assertRaises(DomainError) as raised:
            self.runtime.open(SESSION)
        self.assertEqual((raised.exception.code, raised.exception.retryable), ("busy_elsewhere", True))
        self.assertEqual(raised.exception.message, "This session is answering in the Claude app.")
        self.assertEqual(dict(raised.exception.details), {"app": "claude-app"},
                         "the refusal names the client that holds it")
        time.sleep(0.2)
        self.assertIsNone(held.poll(), "the client is answering: it is never interrupted")
        self.assertEqual(self.launcher.specs, [])

    def test_a_reused_pid_whose_start_time_differs_is_never_signalled(self):
        other = self.child()
        record = self.live_record(other, started=0)
        self.assertEqual(record["procStart"], 0)
        self.runtime.open(SESSION)
        time.sleep(0.2)
        self.assertIsNone(other.poll(), "a pid that carries another start time is another process")
        self.assertEqual(len(self.launcher.specs), 1)

    def test_a_client_that_does_not_go_in_time_is_refused_and_no_host_starts(self):
        ready = self.base / "ready"
        held = self.child(("bash", "-c", "trap '' TERM; : > \"$0\"; sleep 60", str(ready)))
        while not ready.exists():                 # signalled before its trap is set, the child would end after all
            self.assertIsNone(held.poll())
            time.sleep(0.01)
        self.live_record(held)
        with mock.patch.object(runtime_module, "TAKEOVER_SECONDS", 0.3), \
                mock.patch.object(runtime_module, "TAKEOVER_POLL_SECONDS", 0.02):
            with self.assertRaises(DomainError) as raised:
                self.runtime.open(SESSION)
        self.assertEqual((raised.exception.code, raised.exception.retryable), ("still_open_elsewhere", True))
        self.assertEqual(raised.exception.message,
                         "The session is still open in the Claude app. Close it there and send again.")
        self.assertEqual(dict(raised.exception.details), {"app": "claude-app"})
        self.assertEqual(self.launcher.specs, [], "no host is started while another client still holds it")

    def test_a_takeover_in_a_class_folder_keeps_the_extension_skills_of_the_own_session(self):
        own = {"id": SESSION, "uuid": str(uuid.uuid4()), "class": CLASS, "provider": "claude", "archived": False,
               "conversation_id": None, "model": None, "effort": None}
        self.row["id"] = OTHER_SESSION
        rows = {SESSION: own, OTHER_SESSION: self.row}
        self.store.get = lambda session_id: dict(rows[session_id])
        self.store.work_folder = lambda session_id: self.work
        self.runtime.skills = lambda class_def: {"crm": {"SKILL.md": b"---\nname: crm\ndescription: Use it\n---\n"}}
        self.runtime.open(SESSION)
        delivered = sorted(self.work.rglob("SKILL.md"))
        self.assertTrue(delivered, "the own session's open delivers the skill")
        self.runtime.open(OTHER_SESSION)
        self.assertEqual(self.launcher.specs[-1]["resume_session_id"], CONVERSATION)
        self.assertEqual(sorted(self.work.rglob("SKILL.md")), delivered)

    # -- a host that was running before the service started

    def restarted(self):
        """The runtime of a service that started again: the hosts and the store are the same, its own memory is empty."""
        return runtime_module.ExpertRuntime(
            operations_root=self.operations, store=self.store, classes_root=self.root, endpoint=ENDPOINT,
            issue_credential=lambda session_id, class_id: "token", defaults=lambda provider: ("opus", "medium"),
            launcher=self.launcher, discovery=self.discovery)

    def test_after_a_restart_an_idle_host_is_released_once_another_client_opens_its_conversation(self):
        self.runtime.open(SESSION)
        host = self.launcher.hosts[UUID].held
        runtime = self.restarted()
        runtime.tick()
        self.assertFalse(host.closed, "no other client holds the conversation")
        other = self.child()
        self.live_record(other)
        host.status_reply = {"inflight": ["message-1"], "pending": []}
        runtime.tick()
        self.assertFalse(host.closed, "a running turn is never cut")
        with mock.patch.object(host, "status", side_effect=TimeoutError):
            runtime.tick()
        self.assertFalse(host.closed, "a host that does not answer may be in a turn")
        host.status_reply = {}
        runtime.tick()
        self.assertTrue(host.closed)
        self.assertEqual(self.launcher.hosts, {})
        self.assertIsNone(other.poll(), "the other client keeps the conversation")

    def test_after_a_restart_the_host_of_an_own_session_is_never_released(self):
        own = {"id": SESSION, "uuid": UUID, "class": CLASS, "provider": "claude", "archived": False,
               "conversation_id": CONVERSATION, "model": None, "effort": None}
        self.store.row = own
        self.store.work_folder = lambda session_id: self.work
        self.runtime.open(SESSION)
        self.live_record(self.child())
        runtime = self.restarted()
        runtime.status(SESSION)
        runtime.tick()
        self.assertFalse(self.launcher.hosts[UUID].held.closed)

    # -- a class-less conversation

    def test_nothing_is_written_into_the_main_folder_when_a_class_less_conversation_opens(self):
        self.row.update(cwd=str(self.root), **{"class": None, "class_id": None})
        self.row.pop("class_id", None)
        before = sorted(str(path) for path in self.root.rglob("*"))
        status = self.runtime.open(SESSION)
        self.assertTrue(status["open"])
        self.assertEqual(sorted(str(path) for path in self.root.rglob("*")), before, "the main folder is not written to")
        (spec,) = self.launcher.specs
        self.assertEqual(spec["folder"], str(self.root))
        self.assertEqual(spec["resume_session_id"], CONVERSATION)
        settings = self.state_dir() / ".expert" / "launch-settings.json"
        self.assertTrue(settings.is_file())
        self.assertIn(str(settings), spec["args"])
        self.assertEqual(spec["permission_mode"], "bypass", "the launch settings of the state folder are the ones read")

    def test_the_main_folder_of_a_codex_conversation_gets_the_same_launch_settings(self):
        self.row.update(cwd=str(self.root), **{"class": None})
        self.row.update(client="codex")
        self.row["path"] = str(self.codex_transcript())
        before = sorted(str(path) for path in self.root.rglob("*"))
        self.runtime.open(SESSION)
        (spec,) = self.launcher.specs
        self.assertEqual((spec["client"], spec["permission_mode"]), ("codex", "bypass"))
        self.assertTrue((self.state_dir() / ".codex" / "config.toml").is_file())
        self.assertEqual(sorted(str(path) for path in self.root.rglob("*")), before,
                         "nothing is written into the main folder")

    def test_a_class_folder_conversation_reopens_with_the_group_skills_of_its_own_session(self):
        own = {"id": SESSION, "class": CLASS}
        self.row = self.found_row(id=OTHER_SESSION)
        self.store.get = lambda session_id: dict(own if session_id == SESSION else self.row)

        def given(body):
            return {"send": {"SKILL.md": b"---\nname: send\ndescription: Send.\n---\n" + body}}

        def held():
            return [(self.work / directory / "send/SKILL.md").read_bytes() for directory in prepare_module.SKILL_FOLDERS]

        prepare_module.session_skills(self.work, SimpleNamespace(), given(b"first"))
        self.runtime.skills = lambda class_def: given(b"second")
        self.runtime.open(OTHER_SESSION)
        self.assertTrue(all(body.endswith(b"second") for body in held()))

        def unreadable(class_def):
            raise DomainError("agentic_unavailable", "The layer cannot be read")

        self.launcher.hosts.clear()
        self.runtime.skills = unreadable
        self.runtime.open(OTHER_SESSION)
        self.assertEqual(len(self.launcher.specs), 2)
        self.assertTrue(all(body.endswith(b"second") for body in held()))

    # -- what the sessions route says about a row

    def test_the_sessions_list_groups_and_draws_both_kinds_of_row(self):
        from qorqut.expert_agents.http import ExpertHttp
        own = {"id": OTHER_SESSION, "uuid": str(uuid.uuid4()), "class": CLASS, "name": "Quarter plan",
               "name_by": "owner", "summary": "", "state": "open", "archived": False, "provider": "claude",
               "model": None, "effort": None, "conversation_id": None, "created_at": "2026-12-15T09:05:00.000Z",
               "updated_at": "2026-12-15T09:06:00.000Z", "last_reply_at": None, "seen_at": None}

        class Store:
            def list(self, include_archived=False):
                return [own, self_row]

            def get(self, session_id):
                return next(item for item in (own, self_row) if item["id"] == session_id)

        class Runtime:
            def status(self, session_id):
                return {"open": False, "turn_running": False}

            def elsewhere(self, session_id):
                return {"app": "claude-app", "busy": False}

        self_row = dict(self.row)
        surface = ExpertHttp(store=Store(), runtime=Runtime(), classes_root=self.root, providers=lambda: {})
        answer = surface._sessions()
        rows = {row["id"]: row for row in answer["sessions"]}
        self.assertEqual(answer["groups"], [], "no class is loaded here")
        found_row, own_row = rows[SESSION], rows[OTHER_SESSION]
        self.assertEqual((found_row["origin"], found_row["group"], found_row["display_name"], found_row["movable"]),
                         ("found", CLASS, "Quarter plan", False))
        self.assertEqual((found_row["folder"], found_row["active_at"]), ("expert-agents/work/%s/%s" % (CLASS, SESSION),
                                                                        "2026-12-15T10:00:05.000Z"))
        self.assertEqual(found_row["elsewhere"], {"app": "claude-app", "busy": False})
        self.assertEqual((own_row["origin"], own_row["group"], own_row["display_name"], own_row["movable"]),
                         ("own", CLASS, "Quarter plan", False))
        self.assertEqual((own_row["folder"], own_row["active_at"]), ("expert-agents/work/%s/%s" % (CLASS, OTHER_SESSION),
                                                                     "2026-12-15T09:05:00.000Z"))
        # The name a found conversation reads as: its name, its first message, then "Untitled".
        self_row.update(name="", title="", first_message="Plan the quarter")
        self.assertEqual(surface._present(self_row)["display_name"], "Plan the quarter")
        self_row.update(first_message="")
        self.assertEqual(surface._present(self_row)["display_name"], "Untitled")
        # A conversation in the main folder is movable, and its folder is the folder it ran in.
        self_row.update(**{"class": None}, cwd=str(self.root), name="Mine")
        presented = surface._present(self_row)
        self.assertEqual((presented["display_name"], presented["folder"], presented["movable"]),
                         ("Mine", "expert-agents", True))
        self_row.update(group=CLASS)
        self.assertEqual(surface._present(self_row)["group"], CLASS)


def _stop(process):
    if process.poll() is None:
        process.kill()
    try:
        process.wait(5)
    except subprocess.TimeoutExpired:  # pragma: no cover - a child that cannot be killed
        pass


if __name__ == "__main__":
    unittest.main()