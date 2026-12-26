"""``ExpertRuntime`` (``expert_agents/runtime.py``) against a fake launcher, host and store.

Nothing here starts a host, a client or a driver: the launcher, the host client, the store, the class loader and the transcript
finder are stand-ins that record what they are asked, so the checks are about the launch specification, the events and the store
calls.
"""
import isolated_cli_environment  # noqa: F401 - keeps the real client homes out of the launch environment

import io
import json
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from qorqut_operations.contracts import DomainError

from qorqut.expert_agents import hook as hook_module
from qorqut.expert_agents import prepare as prepare_module
from qorqut.expert_agents.access import GroupSkills
from qorqut.expert_agents.store import SessionStore
from qorqut.expert_agents import runtime as runtime_module

SESSION = "abc234"
OTHER_SESSION = "def567"
UUID = "11111111-1111-4111-8111-111111111111"
CLASS = "business-planner"
ENDPOINT = "http://127.0.0.1:1096"
CONVERSATION = "c0ffee00-1111-4111-8111-111111111111"


class FakeStore:
    """Only the store methods this runtime calls; every call is kept in order."""

    def __init__(self, row, work):
        self.row, self.work = row, Path(work)
        self.calls = []

    def get(self, session_id):
        self.calls.append(("get", session_id))
        if session_id != self.row.get("id"):
            raise DomainError("not_found", "No session matches this identifier")
        return dict(self.row)

    def list(self):
        return [] if self.row.get("archived") else [dict(self.row)]

    def own_rows(self):
        return self.list()

    def work_folder(self, session_id):
        self.calls.append(("work_folder", session_id))
        return self.work

    def set_conversation(self, session_id, provider, conversation_id):
        self.calls.append(("set_conversation", session_id, provider, conversation_id))
        self.row["conversation_id"] = conversation_id

    def sync_session_file(self, session_id):
        self.calls.append(("sync_session_file", session_id))

    def mark_reply(self, session_id, at):
        self.calls.append(("mark_reply", session_id, at))


class FakeClient:
    """The ``HostClient`` surface the runtime uses."""

    def __init__(self, on_close=None):
        self.status_reply = {}
        self.event_pages = []
        self.sent, self.interrupted, self.closed = [], [], False
        self.commands, self.command_reply = [], {"status": "ok", "accepted": True}
        self.on_close = on_close

    def command(self, name, **options):
        self.commands.append((name, options))
        return dict(self.command_reply)

    def status(self):
        return self.status_reply

    def events(self, since=0):
        page = self.event_pages.pop(0) if self.event_pages else {"events": [], "next": since, "seq": since}
        return page

    def send(self, text, message_uuid, steer=False):
        self.sent.append((text, message_uuid, steer))
        return {"status": "ok", "mode": "started", "turn_started": True, "duplicate": False}

    def interrupt(self):
        self.interrupted.append(True)
        return {"status": "ok", "sent": True}

    def close(self, mode="graceful"):
        self.closed = True
        if self.on_close is not None:
            self.on_close()
        return {"status": "ok"}


class FakeHost:
    def __init__(self, instance, client):
        self.agent_id, self.instance, self.state = UUID, instance, "ready"
        self.held = client

    def client(self):
        return self.held


class FakeLauncher:
    """The module functions of ``launcher.py`` the runtime uses, over a dict keyed by the state folder's name."""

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


class Fixture(unittest.TestCase):
    def setUp(self):
        isolated_cli_environment.isolate(self)
        self.base = Path(tempfile.mkdtemp(prefix="expert-runtime-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, True)
        self.operations = self.base / "operations"
        self.work = self.operations / "expert-agents/work" / CLASS / SESSION
        self.work.mkdir(parents=True)
        self.row = {"id": SESSION, "uuid": UUID, "class": CLASS, "name": "", "name_by": None, "summary": "",
                    "state": "open", "archived": False, "provider": "claude", "model": None, "effort": None,
                    "conversation_id": None}
        self.store = FakeStore(self.row, self.work)
        self.launcher = FakeLauncher()
        self.credentials = []
        self.defaults = lambda provider: ({"claude": ("opus", "medium"), "codex": ("gpt-6-luna", "high")})[provider]
        self.class_def = SimpleNamespace(instructions="Plan your work in {work folder}.", message_hook="Hook.",
                                         tools=SimpleNamespace(web="full"))
        self.transcripts = {}
        for name, replacement in (
                ("load_class", lambda root, class_id: self.class_def),
                ("find_executable", lambda program, env: "/opt/" + program),
                ("transcript_path", lambda provider, conversation_id, folder, env:
                    self.transcripts.get(str(conversation_id)))):
            patcher = mock.patch.object(runtime_module, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.runtime = runtime_module.ExpertRuntime(
            operations_root=self.operations, store=self.store, classes_root=self.base / "loaded-classes", endpoint=ENDPOINT,
            issue_credential=self.issue, defaults=self.defaults, launcher=self.launcher)

    def issue(self, session_id, class_id):
        self.credentials.append((session_id, class_id))
        return "token-%d" % len(self.credentials)

    def state_dir(self):
        return self.runtime.runtime_root / UUID

    # -- opening ------------------------------------------------------------------------------------------------------

    def test_open_prepares_the_folder_and_starts_the_client_at_creation(self):
        status = self.runtime.open(SESSION)
        spec = self.launcher.specs[0]
        self.assertEqual(spec["agent_id"], UUID)
        self.assertEqual(spec["folder"], str(self.work))
        self.assertEqual(spec["client"], "claude")
        self.assertEqual(spec["driver"], "qorqut.managed_runtime.claude_driver:ClaudeSession")
        self.assertEqual(spec["permission_mode"], "bypass")
        self.assertEqual((spec["model"], spec["effort"]), ("opus", "medium"))
        self.assertEqual(spec["idle_seconds"], runtime_module.IDLE_SECONDS)
        self.assertIn("--settings", spec["args"])
        self.assertIn(str(self.work / ".expert/launch-settings.json"), spec["args"])
        self.assertIsNone(spec["resume_session_id"])
        for name in ("AGENTS.md", "CLAUDE.md", ".mcp.json", ".claude/settings.local.json", ".codex/config.toml",
                     ".codex/hooks.json", ".expert/credential", ".expert/launch-settings.json"):
            self.assertTrue((self.work / name).is_file(), name)
        self.assertEqual((self.work / "AGENTS.md").read_text(), "Plan your work in %s.\n\n%s\n\n%s\n\n%s\n" %
                         (self.work, prepare_module.WORKING_RULES, prepare_module.FILE_LINKS, prepare_module.EXPERT_MESSAGING))
        self.assertEqual((self.work / ".expert/credential").read_text(), "token-1")
        # The bearer the open issued is the one both client entries carry, so the first request is authorized.
        self.assertEqual(json.loads((self.work / ".mcp.json").read_text())["mcpServers"]["qorqbot"]["headers"],
                         {"Authorization": "Bearer token-1"})
        self.assertTrue(self.state_dir().is_dir())
        self.assertEqual(json.loads((self.state_dir() / "session.json").read_text())["session_id"], SESSION)
        self.assertEqual(status, {"session_id": SESSION, "open": True, "turn_running": False, "activity": None, "client": "claude",
                                  "conversation_id": None})

    def test_open_twice_uses_the_running_host_and_keeps_the_credential(self):
        self.runtime.open(SESSION)
        self.runtime.open(SESSION)
        self.assertEqual(len(self.launcher.specs), 1)
        self.assertEqual(len(self.launcher.hosts), 1)
        self.assertEqual(self.credentials, [(SESSION, CLASS)])
        self.assertEqual((self.work / ".expert/credential").read_text(), "token-1")
        self.assertEqual(json.loads((self.work / ".mcp.json").read_text())["mcpServers"]["qorqbot"]["headers"],
                         {"Authorization": "Bearer token-1"})

    def test_a_message_to_a_running_host_does_not_rebuild_the_startup_block(self):
        built = []
        self.runtime.startup_context = lambda class_object: built.append(1) or "# Startup context"
        self.runtime.send(SESSION, "first", "message-1")
        self.runtime.send(SESSION, "second", "message-2")
        self.assertEqual((len(built), len(self.launcher.specs)), (1, 1))
        self.assertEqual(self.launcher.hosts[UUID].held.sent, [("first", "message-1", True), ("second", "message-2", True)])

    def group_source(self):
        """Group skills a test can change: ``marker`` is the signal, ``reads`` counts the reads."""
        source = {"body": "one", "digit": "a", "marker": 1, "fail": False, "reads": 0}

        def skills(class_object):
            source["reads"] += 1
            if source["fail"]:
                raise DomainError("agentic_unavailable", "The layer cannot be read")
            if source["body"] is None:
                return GroupSkills(signal=source["marker"])
            text = "---\nname: send\ndescription: Send.\n---\n" + source["body"]
            rules = {"send": "sha256:" + source["digit"] * 64} if source["digit"] else {}
            return GroupSkills({"send": {"SKILL.md": text.encode()}}, rules, source["marker"])

        self.runtime.skills, self.runtime.skills_signal = skills, lambda class_object: source["marker"]
        return source

    def held_skill(self):
        """What both client folders and the snapshot hold of the group skill."""
        bodies = {path.read_text().rsplit("\n", 1)[1] if path.is_file() else None for path in
                  (self.work / directory / "send/SKILL.md" for directory in prepare_module.SKILL_FOLDERS)}
        rules = json.loads((self.work / prepare_module.RULES_SNAPSHOT).read_text())["rules"]
        self.assertEqual(len(bodies), 1)
        return bodies.pop(), rules.get("send", "")[-1:]

    def test_a_running_host_has_the_changed_group_skills_before_a_message_and_after_a_tick(self):
        source = self.group_source()
        self.runtime.send(SESSION, "first", "message-1")
        self.runtime.send(SESSION, "second", "message-2")
        self.runtime.tick()
        self.assertEqual((source["reads"], self.held_skill()), (1, ("one", "a")))
        source.update(body="two", digit="b", marker=2)
        self.runtime.send(SESSION, "third", "message-3")
        self.assertEqual(self.held_skill(), ("two", "b"))
        source.update(body="three", digit="c", marker=3, fail=True)
        self.runtime.send(SESSION, "fourth", "message-4")
        self.assertEqual(self.held_skill(), ("two", "b"), "a failed read changes neither files nor snapshot")
        source["fail"] = False
        self.runtime.tick()
        self.assertEqual(self.held_skill(), ("three", "c"))
        source.update(body=None, marker=4)
        self.runtime.tick()
        self.assertEqual(self.held_skill(), (None, ""))
        self.assertEqual(len(self.launcher.specs), 1, "no host was started again")
        self.assertEqual(len(self.launcher.hosts[UUID].held.sent), 4)

    def test_without_a_signal_a_tick_reads_the_skills_again_only_after_a_while(self):
        now = [100.0]
        self.runtime._clock = lambda: now[0]
        source = self.group_source()
        source["marker"] = None
        self.runtime.open(SESSION)
        source.update(body="two", digit="b")
        now[0] += runtime_module.SKILLS_REFRESH_SECONDS - 1
        self.runtime.tick()
        self.assertEqual((source["reads"], self.held_skill()), (1, ("one", "a")))
        now[0] += 1
        self.runtime.tick()
        self.assertEqual((source["reads"], self.held_skill()), (2, ("two", "b")))
        self.runtime.send(SESSION, "first", "message-1")
        self.assertEqual(source["reads"], 3, "a message does not wait")

    # -- class folders no host reads

    def real_store(self):
        store = SessionStore(self.operations / "expert-agents")
        self.runtime.store = store
        return store

    def prepared_folder(self, store, class_id=CLASS):
        """A new session's work folder as an open leaves it, holding no group skill yet."""
        session_id = store.create(class_id, "claude")["id"]
        prepare_module.prepare(Path(store.work_folder(session_id)), self.class_def, endpoint=ENDPOINT,
                               session_id=session_id, instance_root=self.base, extension_skills=GroupSkills())
        return Path(store.work_folder(session_id))

    def prompt(self, session_id, event="UserPromptSubmit"):
        """What a terminal conversation in the session's folder is told: the folder's own hook, run on its files."""
        given = {"hook_event_name": event, "session_id": CONVERSATION, "source": "startup"}
        out = io.StringIO()
        hook_module.run(io.StringIO(json.dumps(given)), session_id=session_id, instance_root=self.base, out=out)
        found = json.loads(out.getvalue())
        return found["hookSpecificOutput"]["additionalContext"] if found else ""

    def test_a_folder_no_host_reads_follows_an_edited_and_a_deleted_rule(self):
        store, source = self.real_store(), self.group_source()
        session_id = store.create(CLASS, "claude")["id"]
        self.runtime.open(session_id)
        self.runtime.close(session_id)
        self.launcher.hosts.clear()
        self.assertNotIn(session_id, self.runtime._sessions, "no ready host is left")
        self.work = Path(store.work_folder(session_id))
        credential = (self.work / ".expert/credential").read_bytes()
        (self.work / "AGENTS.md").write_text("the owner's edit")
        self.assertIn("Preferences apply in these skills: send.", self.prompt(session_id, "SessionStart"))
        source.update(body="two", digit="b", marker=2)
        self.runtime.tick()
        self.assertEqual(self.held_skill(), ("two", "b"))
        self.assertIn("Preferences changed in: send.", self.prompt(session_id))
        source.update(body="three", digit="", marker=3)
        self.runtime.tick()
        self.assertEqual(self.held_skill(), ("three", ""))
        self.assertIn("Preferences changed in: send.", self.prompt(session_id))
        self.assertNotIn("Preferences ", self.prompt(session_id))
        self.assertEqual(len(self.launcher.specs), 1, "no host was started")
        self.assertEqual((self.work / "AGENTS.md").read_text(), "the owner's edit")
        self.assertEqual((self.work / ".expert/credential").read_bytes(), credential)

    def test_many_folders_are_written_over_several_ticks_from_one_read_per_class(self):
        store, source = self.real_store(), self.group_source()
        folders = []
        for class_id, count in ((CLASS, 23), ("designer", 4)):
            for _ in range(count):
                folders.append(self.prepared_folder(store, class_id))
        bare = Path(store.work_folder(store.create(CLASS, "claude")["id"]))

        def written():
            return sum((folder / ".claude/skills/send/SKILL.md").is_file()
                       and (folder / ".claude/skills/send/SKILL.md").read_text().endswith(source["body"])
                       for folder in folders)

        self.runtime.tick()                                 # the first tick of a service run
        self.assertLessEqual(written(), runtime_module.SKILLS_FOLDERS_PER_TICK)
        self.assertGreaterEqual(written(), runtime_module.SKILLS_FOLDERS_PER_TICK - 1)      # the bare one is looked at too
        self.runtime.tick()
        self.assertEqual((written(), source["reads"]), (27, 2))
        self.runtime.tick()
        self.assertEqual(source["reads"], 2)
        source.update(body="two", digit="b", marker=2)
        self.runtime.tick()
        self.runtime.tick()
        self.assertEqual((written(), source["reads"]), (27, 4))
        self.assertFalse((bare / ".claude").exists(), "a folder never prepared is left as it is")
        self.assertEqual(self.launcher.specs, [])

    def test_a_folder_whose_first_read_failed_is_written_over_a_later_tick(self):
        store, source = self.real_store(), self.group_source()
        session_id = store.create(CLASS, "claude")["id"]
        self.runtime.tick()                                 # looks at the folder before it was ever opened
        source["fail"] = True
        self.runtime.open(session_id)
        self.runtime.close(session_id)
        self.launcher.hosts.clear()
        source["fail"] = False
        self.runtime.tick()
        self.work = Path(store.work_folder(session_id))
        self.assertEqual(self.held_skill(), ("one", "a"))

    def test_a_folder_that_cannot_be_written_costs_only_itself_and_waits_a_while(self):
        now = [100.0]
        self.runtime._clock = lambda: now[0]
        store, source = self.real_store(), self.group_source()
        for _ in range(2):
            self.prepared_folder(store)
        broken, whole = (Path(store.work_folder(row["id"])) for row in store.own_rows())
        in_the_way = broken / ".claude/skills"
        in_the_way.write_text("a file where the skill folders go")

        def body(folder):
            path = folder / ".claude/skills/send/SKILL.md"
            return path.read_text().rsplit("\n", 1)[1] if path.is_file() else None

        self.runtime.tick()
        self.assertEqual(body(whole), "one")
        in_the_way.unlink()
        now[0] += runtime_module.SKILLS_REFRESH_SECONDS - 1
        source.update(body="two", digit="b", marker=2)
        self.runtime.tick()
        self.assertEqual((body(broken), body(whole)), (None, "two"), "not tried again this soon")
        now[0] += 1
        self.runtime.tick()
        self.assertEqual((body(broken), source["reads"]), ("two", 2))
        # A message does not wait: it retries a folder whose last write failed a moment ago.
        self.runtime._skills_failed[broken.name] = now[0]
        source.update(body="three", digit="c", marker=3)
        self.runtime._refresh_skills(broken.name, before_prompt=True)
        self.assertEqual(body(broken), "three")

    def test_a_host_that_is_not_ready_is_waited_for_and_the_folder_prepared(self):
        self.runtime.open(SESSION)
        self.launcher.hosts[UUID].state = "starting"
        with mock.patch.object(self.runtime, "_started", return_value=self.launcher.hosts[UUID]) as started:
            self.runtime.open(SESSION)
        started.assert_called_once()

    def test_send_opens_and_hands_the_message_to_the_client(self):
        reply = self.runtime.send(SESSION, "hello", "message-1")
        self.assertEqual(self.launcher.hosts[UUID].held.sent, [("hello", "message-1", True)])
        self.assertEqual(reply["status"], "ok")

    def test_the_client_of_the_session_is_the_one_creation_chose(self):
        self.row["provider"] = "codex"
        self.runtime.open(SESSION)
        spec = self.launcher.specs[0]
        self.assertEqual(spec["client"], "codex")
        self.assertEqual(spec["driver"], "qorqut.managed_runtime.codex_driver:CodexSession")
        self.assertEqual(spec["permission_mode"], "bypass")
        self.assertIn("--bypass-permissions", spec["args"])
        self.assertEqual((spec["model"], spec["effort"]), ("gpt-6-luna", "high"))

    def test_the_row_model_and_effort_win_over_the_role_defaults(self):
        self.row.update(model="sonnet", effort="high")
        self.runtime.open(SESSION)
        self.assertEqual((self.launcher.specs[0]["model"], self.launcher.specs[0]["effort"]), ("sonnet", "high"))

    def test_an_archived_session_is_not_opened(self):
        self.row["archived"] = True
        with self.assertRaises(DomainError) as caught:
            self.runtime.open(SESSION)
        self.assertEqual(caught.exception.code, "not_found")
        self.assertEqual(self.launcher.specs, [])

    # -- resume ------------------------------------------------------------------------------------------------------

    def test_a_stored_conversation_is_resumed_while_its_transcript_is_there(self):
        self.row["conversation_id"] = CONVERSATION
        self.transcripts[CONVERSATION] = self.base / "transcript.jsonl"
        self.transcripts[CONVERSATION].write_text("")
        self.runtime.open(SESSION)
        self.assertEqual(self.launcher.specs[0]["resume_session_id"], CONVERSATION)

    def test_a_stored_conversation_without_its_transcript_starts_fresh(self):
        self.row["conversation_id"] = CONVERSATION
        self.runtime.open(SESSION)
        self.assertIsNone(self.launcher.specs[0]["resume_session_id"])

    # -- the service thread -------------------------------------------------------------------------------------------

    def test_a_finished_turn_syncs_the_session_file_and_marks_the_reply(self):
        self.runtime.open(SESSION)
        client = self.launcher.hosts[UUID].held
        client.event_pages.append({"events": [{"type": "turn_finished", "ts": "2026-12-08T10:00:00.000Z",
                                               "status": "completed"}], "next": 1, "seq": 1})
        self.runtime.tick()
        self.assertIn(("sync_session_file", SESSION), self.store.calls)
        self.assertIn(("mark_reply", SESSION, "2026-12-08T10:00:00.000Z"), self.store.calls)
        calls = list(self.store.calls)
        self.runtime.tick()
        self.assertEqual(self.store.calls, calls, "the same events are not processed twice")

    def test_a_started_session_stores_its_conversation(self):
        self.runtime.open(SESSION)
        client = self.launcher.hosts[UUID].held
        client.event_pages.append({"events": [{"type": "session_started", "session_id": CONVERSATION}], "next": 2, "seq": 2})
        self.runtime.tick()
        self.assertIn(("set_conversation", SESSION, "claude", CONVERSATION), self.store.calls)

    def test_a_host_that_outlived_the_service_stores_its_conversation(self):
        self.runtime.open(SESSION)
        client = self.launcher.hosts[UUID].held
        client.event_pages.append({"events": [{"type": "session_started", "session_id": CONVERSATION}], "next": 2, "seq": 2})
        restarted = runtime_module.ExpertRuntime(
            operations_root=self.operations, store=self.store, classes_root=self.base / "loaded-classes", endpoint=ENDPOINT,
            issue_credential=self.issue, defaults=self.defaults, launcher=self.launcher)
        self.assertTrue(restarted.status(SESSION)["open"])
        restarted.tick()
        self.assertIn(("set_conversation", SESSION, "claude", CONVERSATION), self.store.calls)

    # -- what another piece tells the session -------------------------------------------------------------------------

    def test_missing_tools_reach_the_instructions(self):
        asked = []
        self.runtime.missing_tools = lambda class_object: asked.append(class_object) or ("late_tool",)
        self.runtime.open(SESSION)
        self.assertEqual(asked, [self.class_def])
        self.assertIn("This class names tools that this installation does not have: late_tool. You do not have them.",
                      (self.work / "AGENTS.md").read_text())

    def test_no_missing_tools_or_no_catalog_leaves_the_note_out(self):
        self.runtime.open(SESSION)
        self.assertNotIn("This class names tools", (self.work / "AGENTS.md").read_text())
        self.runtime.missing_tools = lambda class_object: ()
        self.runtime.open(SESSION)
        self.assertNotIn("This class names tools", (self.work / "AGENTS.md").read_text())

    def test_the_startup_context_block_follows_the_instructions(self):
        self.runtime.startup_context = lambda class_object: "# Startup context\n\n## Projects\nAlpha."
        self.runtime.open(SESSION)
        self.assertEqual((self.work / "AGENTS.md").read_text(),
                         "Plan your work in %s.\n\n%s\n\n%s\n\n%s\n\n# Startup context\n\n## Projects\nAlpha.\n" %
                         (self.work, prepare_module.WORKING_RULES, prepare_module.FILE_LINKS, prepare_module.EXPERT_MESSAGING))

    def test_a_startup_context_that_raises_still_opens(self):
        def explode(class_object):
            raise RuntimeError("the snapshot could not be read")

        self.runtime.startup_context = explode
        self.assertTrue(self.runtime.open(SESSION)["open"])
        self.assertEqual((self.work / "AGENTS.md").read_text(), "Plan your work in %s.\n\n%s\n\n%s\n\n%s\n" %
                         (self.work, prepare_module.WORKING_RULES, prepare_module.FILE_LINKS, prepare_module.EXPERT_MESSAGING))

    def test_tick_ignores_sessions_that_were_never_opened(self):
        self.runtime.tick()
        self.assertEqual(self.store.calls, [])

    # -- status and control -------------------------------------------------------------------------------------------

    def test_status_reports_a_running_turn(self):
        self.runtime.open(SESSION)
        self.launcher.hosts[UUID].held.status_reply = {"inflight": ["message-1"], "pending": []}
        status = self.runtime.status(SESSION)
        self.assertTrue(status["open"])
        self.assertTrue(status["turn_running"])
        self.launcher.hosts[UUID].held.status_reply = {"inflight": [], "pending": [{"kind": "question"}]}
        self.assertTrue(self.runtime.status(SESSION)["turn_running"])

    def test_the_last_activity_is_the_status_line_while_a_turn_runs(self):
        self.runtime.open(SESSION)
        held = self.launcher.hosts[UUID].held
        held.status_reply = {"inflight": ["message-1"], "pending": []}
        held.event_pages = [{"events": [{"type": "turn_started"}, {"type": "activity", "text": "Thinking"},
                                        {"type": "activity", "text": "  Using   context_find (qorqbot)\n"}], "next": 3}]
        self.runtime.tick()
        self.assertEqual(self.runtime.status(SESSION)["activity"], "Using context_find (qorqbot)")
        # A batch with no activity news keeps the line; a long line is clipped.
        held.event_pages = [{"events": [{"type": "usage"}], "next": 4}]
        self.runtime.tick()
        self.assertEqual(self.runtime.status(SESSION)["activity"], "Using context_find (qorqbot)")
        held.event_pages = [{"events": [{"type": "activity", "text": "x" * 500}], "next": 5}]
        self.runtime.tick()
        self.assertEqual(len(self.runtime.status(SESSION)["activity"]), runtime_module.ACTIVITY_CHARACTERS)
        # The turn ends: no line, and none while no turn runs.
        held.event_pages = [{"events": [{"type": "turn_finished"}], "next": 6}]
        self.runtime.tick()
        held.status_reply = {"inflight": [], "pending": []}
        self.assertIsNone(self.runtime.status(SESSION)["activity"])

    # -- after an update -----------------------------------------------------------------------------------------------

    def closed_host(self, *events):
        state = self.state_dir()
        state.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"seq": index + 1, **event}) for index, event in enumerate(events)]
        state.chmod(0o700)
        (state / "events.jsonl").write_text("\n".join(lines) + "\n")
        (state / "events.jsonl").chmod(0o600)

    CLOSE_TS, CLOSE_EPOCH = "2026-12-13T13:27:22.000Z", 1797168442.0

    def test_a_turn_cut_by_a_recent_close_is_told_to_carry_on_once(self):
        self.closed_host({"type": "turn_started"}, {"type": "activity", "text": "Writing"},
                         {"type": "host_state", "state": "closing", "reason": "requested", "ts": self.CLOSE_TS},
                         {"type": "turn_finished", "status": "interrupted"},
                         {"type": "host_state", "state": "closed", "reason": "requested"})
        told = self.runtime.resume_cut_turns(now=self.CLOSE_EPOCH + 60)
        self.assertEqual(told, [SESSION])
        (text, key, _steer), = self.launcher.hosts[UUID].held.sent
        self.assertEqual(text, runtime_module.RESUME_TEXT)
        self.assertTrue(text.startswith('<qorqut-system-input id="expert-resume-after-update"'))
        self.assertEqual(key, str(uuid.uuid5(uuid.NAMESPACE_URL,
                                              f"qorqut-expert-resume:{SESSION}:{self.CLOSE_EPOCH}")))
        # The host now running is left alone on a second pass.
        self.assertEqual(self.runtime.resume_cut_turns(now=self.CLOSE_EPOCH + 60), [])

    def test_a_notice_that_could_not_be_sent_at_start_is_sent_on_a_retry(self):
        # While the service itself is starting, the first open may outlast its timeout.
        self.closed_host({"type": "turn_started"},
                         {"type": "host_state", "state": "closing", "reason": "requested", "ts": self.CLOSE_TS})
        real_open, calls = self.runtime.open, []

        def slow_first_open(session_id):
            calls.append(session_id)
            if len(calls) == 1:
                raise DomainError("open_timeout", "The session did not become ready in time", retryable=True)
            return real_open(session_id)

        with mock.patch.object(self.runtime, "open", slow_first_open):
            with self.assertLogs(runtime_module.LOG, "WARNING"):
                self.assertEqual(self.runtime.resume_cut_turns(now=self.CLOSE_EPOCH + 60), [])
            self.assertTrue(self.runtime.owes_resumes())
            self.assertEqual(self.runtime.retry_resumes(now=self.CLOSE_EPOCH + 90), [SESSION])
        self.assertFalse(self.runtime.owes_resumes())
        (text, _key, _steer), = self.launcher.hosts[UUID].held.sent
        self.assertEqual(text, runtime_module.RESUME_TEXT)

    def test_a_notice_is_given_up_after_its_tries_or_its_window(self):
        self.closed_host({"type": "turn_started"},
                         {"type": "host_state", "state": "closing", "reason": "requested", "ts": self.CLOSE_TS})
        with mock.patch.object(self.runtime, "open", side_effect=DomainError("open_timeout", "late", retryable=True)):
            with self.assertLogs(runtime_module.LOG, "WARNING"):
                self.runtime.resume_cut_turns(now=self.CLOSE_EPOCH + 60)
                for _ in range(runtime_module.RESUME_TRIES):
                    self.runtime.retry_resumes(now=self.CLOSE_EPOCH + 60)
        self.assertFalse(self.runtime.owes_resumes())

    def test_an_idle_close_an_old_close_and_an_archived_session_are_left_alone(self):
        self.closed_host({"type": "turn_started"}, {"type": "turn_finished"},
                         {"type": "host_state", "state": "closing", "reason": "idle", "ts": self.CLOSE_TS})
        self.assertEqual(self.runtime.resume_cut_turns(now=self.CLOSE_EPOCH + 60), [])
        self.closed_host({"type": "turn_started"},
                         {"type": "host_state", "state": "closing", "reason": "requested", "ts": self.CLOSE_TS})
        self.assertEqual(self.runtime.resume_cut_turns(now=self.CLOSE_EPOCH + 31 * 60), [])
        self.row["archived"] = True
        self.assertEqual(self.runtime.resume_cut_turns(now=self.CLOSE_EPOCH + 60), [])
        self.assertEqual(self.launcher.specs, [])

    def test_status_of_a_session_whose_host_is_gone_is_closed(self):
        status = self.runtime.status(SESSION)
        self.assertEqual(status, {"session_id": SESSION, "open": False, "turn_running": False, "activity": None, "client": "claude",
                                  "conversation_id": None})

    def test_interrupt_and_close_reach_the_host(self):
        self.runtime.open(SESSION)
        client = self.launcher.hosts[UUID].held
        self.assertEqual(self.runtime.interrupt(SESSION), {"open": True, "sent": True})
        self.assertEqual(len(client.interrupted), 1)
        self.assertEqual(self.runtime.close(SESSION), {"closed": True, "open": False})
        self.assertTrue(client.closed)
        self.assertFalse(self.runtime.status(SESSION)["open"])
        self.assertEqual(self.runtime.interrupt(SESSION), {"open": False, "sent": False})
        self.assertEqual(self.runtime.close(SESSION), {"closed": False, "open": False})

    # -- the model and effort -----------------------------------------------------------------------------------------

    def test_the_defaults_are_the_clients_own(self):
        # The one rule the start and the options screen read: without a choice of its own, a row starts on Ordubashy's
        # role defaults for its client.
        self.assertEqual(self.runtime.option_defaults({"provider": "claude"}), ("opus", "medium"))
        self.assertEqual(self.runtime.option_defaults({"provider": "codex"}), ("gpt-6-luna", "high"))

    def test_a_set_model_and_effort_reach_an_open_host_and_no_host_is_started_for_them(self):
        # No host: nothing is started, and the stored value applies at the next start.
        self.assertFalse(self.runtime.apply_options(SESSION, "sonnet", "high"))
        self.assertEqual((self.launcher.specs, self.launcher.hosts), ([], {}))
        self.runtime.open(SESSION)
        client = self.launcher.hosts[UUID].held
        self.assertTrue(self.runtime.apply_options(SESSION, "sonnet", "high"))
        self.assertEqual(client.commands, [("model", {"model": "sonnet", "effort": "high"})])
        # Nothing set is not sent: a cleared value applies from the next start.
        self.assertFalse(self.runtime.apply_options(SESSION, None, None))
        self.assertEqual(len(client.commands), 1)
        # A host that did not take it leaves the stored value to the next start.
        client.command_reply = {"status": "ok", "accepted": False}
        self.assertFalse(self.runtime.apply_options(SESSION, None, "low"))
        self.assertEqual(client.commands[-1], ("model", {"model": None, "effort": "low"}))


if __name__ == "__main__":
    unittest.main()
