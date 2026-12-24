"""A session's start text is in AGENTS.md, written at preparation. The start hook adds only what exists for one session:
the session id line, the inbox binding's outcome, the environment names and the start texts of extensions."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.bootstrap import compaction_opening
from qorqut.bootstrap.claude_session import CLAUDE_HOOK_LIMIT, handle_hook, run
from qorqut.catalog.packages import content_hash
from qorqut_agentic.behavior.instructions import ALWAYS_SKILLS, FIRST_CONVERSATION_SKILLS, SKILL_ROOTS, from_catalog
from qorqut_operations.contracts import DomainError

RULES = "## Core Working Rules\n" + "Managed instruction text. " * 4000
FACTS = "## Identity And Assignment\nYou are the test agent."
SESSION = "00000000-0000-4000-8000-000000000001"
RUNTIMES = ("claude-code", "codex")
DEFAULTS = Path(__file__).resolve().parents[3] / "qorqut-agentic/src/qorqut_agentic/resources/defaults"
GET_SET_UP = DEFAULTS / "operations/imported-role-skills/native/skills/get-set-up/SKILL.md"


class StartHookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.registration = {"registration_id": "synthetic", "workspace": str(self.root)}
        instruction_root = (Path(__file__).resolve().parents[3]
                            / "qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/runtime-instructions")
        self.instructions = from_catalog(lambda path: (instruction_root / path).read_text(encoding="utf-8"))
        self.registration_path = self.root / ".qorqut/registration.json"
        self.registration_path.parent.mkdir()
        self.registration_path.with_name("runtime-instructions.json").write_bytes(self.instructions.bytes())
        self.response = {"ready": True, "effective_config_id": "config-1", "activity_available": True,
                         "mandatory_context": {"rendered": RULES + "\n\n" + FACTS, "instructions": RULES, "context": FACTS},
                         "work_briefing": {"rendered": "## Saved handoff\nOpen work."},
                         "first_conversation": "FIRST CONVERSATION: welcome the owner.",
                         "environment": {"status": "ok", "items": [{"name": "SERVICE_KEY", "configured": True, "origin": "global"}],
                                         "has_more": False}}
        for target, value in (("qorqut.bootstrap.claude_session.load_registration", self.registration),
                              ("qorqut.bootstrap.native_binding.attest", None),
                              ("qorqut.bootstrap.handoff.request", None)):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def hook(self, runtime="claude-code", event="SessionStart", session=SESSION, **fields):
        client = SimpleNamespace(post=lambda *_args: self.response)
        if event == "SessionStart":
            fields.setdefault("source", "startup")
        return handle_hook({"hook_event_name": event, "session_id": session, **fields}, self.registration_path,
                           runtime=runtime, client_factory=lambda _: client)

    def start(self, runtime="claude-code", session=SESSION):
        return self.hook(runtime, session=session)[0]["hookSpecificOutput"]["additionalContext"]

    def seed_receipt(self, config="config-0", session=SESSION):
        receipt = self.root / ".qorqut/delivery" / (hashlib.sha256(session.encode()).hexdigest() + ".json")
        receipt.parent.mkdir(exist_ok=True)
        receipt.write_text(json.dumps({"registration_id": "synthetic", "session_id": session, "effective_config_id": config}))

    def install_skills(self, *names):
        for runtime, directory in SKILL_ROOTS.items():
            for name in names:
                skill = self.root / directory / name / "SKILL.md"
                skill.parent.mkdir(parents=True, exist_ok=True)
                skill.write_text(GET_SET_UP.read_text(encoding="utf-8") if name in FIRST_CONVERSATION_SKILLS
                                 else f"---\nname: {name}\ndescription: Work.\n---\nBODY of {name}\n", encoding="utf-8")

    def test_a_start_carries_no_rules_context_always_loaded_skills_or_discovery_in_either_client(self):
        self.registration["operational_intake_enabled"] = True
        self.install_skills(*ALWAYS_SKILLS, *FIRST_CONVERSATION_SKILLS)
        for runtime in RUNTIMES:
            with self.subTest(runtime=runtime):
                text = self.start(runtime)
                for part in ("Managed instruction text.", FACTS, "Saved handoff", "Skills to read first",
                             *(f"BODY of {name}" for name in ALWAYS_SKILLS)):
                    self.assertNotIn(part, text)
                self.assertLessEqual(len(text), CLAUDE_HOOK_LIMIT)

    def test_while_the_owner_is_new_a_start_opens_with_the_line_and_loads_the_get_set_up_skill(self):
        self.registration["operational_intake_enabled"] = True
        self.install_skills(*ALWAYS_SKILLS, *FIRST_CONVERSATION_SKILLS)
        body = GET_SET_UP.read_text(encoding="utf-8").split("---", 2)[2].strip()
        for runtime in RUNTIMES:
            with self.subTest(runtime=runtime):
                text = self.start(runtime)
                self.assertTrue(text.startswith("FIRST CONVERSATION: welcome the owner."))
                self.assertEqual(text.count(body), 1)
                self.assertIn(f'<skill name="{FIRST_CONVERSATION_SKILLS[0]}"', text)
                self.assertLess(text.index(body), text.index("SESSION ID"))
                # Nothing but the skill the line goes with, the session lines and the environment names, in the room Claude shows.
                self.assertLess(len(text), CLAUDE_HOOK_LIMIT - 2000)
        self.response.pop("first_conversation")
        for runtime in RUNTIMES:
            text = self.start(runtime)
            self.assertNotIn(body, text)
            self.assertNotIn("FIRST CONVERSATION", text)

    def test_a_resume_cut_note_is_first_at_start_and_absence_keeps_the_context_unchanged(self):
        note = "Your last call, inbox_list, was cut off at 11:05 UTC."
        for runtime in RUNTIMES:
            with self.subTest(runtime=runtime):
                baseline = self.start(runtime)
                self.response["resume_cut_note"] = note
                resumed = self.hook(runtime, source="resume")[0]["hookSpecificOutput"]["additionalContext"]
                self.assertEqual(resumed, note + "\n\n" + baseline)
                self.response.pop("resume_cut_note")
                self.assertEqual(self.hook(runtime, source="resume")[0]["hookSpecificOutput"]["additionalContext"], baseline)

    def test_a_start_says_the_session_id_and_the_environment_names(self):
        for runtime in RUNTIMES:
            with self.subTest(runtime=runtime):
                text = self.start(runtime)
                self.assertIn(f"SESSION ID: {SESSION}", text)
                self.assertIn("## Environment and credentials (names only)", text)
                self.assertIn("SERVICE_KEY (global, configured)", text)

    def test_a_start_says_when_inbox_notices_are_paused(self):
        self.response["inbox_binding_error"] = "inbox_binding_ambiguous"
        for runtime in RUNTIMES:
            with self.subTest(runtime=runtime):
                self.assertIn("Inbox notices are paused: inbox_binding_ambiguous.", self.start(runtime))

    def test_a_start_writes_no_startup_files_and_claude_still_reloads_skills(self):
        for runtime in RUNTIMES:
            output = self.hook(runtime)[0]["hookSpecificOutput"]
            self.assertEqual(output.get("reloadSkills"), True if runtime == "claude-code" else None)
        self.assertEqual(sorted(path.name for path in (self.root / ".qorqut").glob("startup-*")), [])

    def test_a_start_still_records_its_delivery(self):
        for runtime in RUNTIMES:
            with self.subTest(runtime=runtime):
                _, receipt, _ = self.hook(runtime)
                self.assertEqual(receipt["effective_config_id"], "config-1")
                self.assertEqual(receipt["bundle_hash"], content_hash((RULES + "\n\n" + FACTS).encode()))
                self.assertEqual(receipt["event"], "startup")
                self.assertNotIn("briefing_hash", receipt)

    def test_a_prompt_with_a_changed_configuration_delivers_no_rules_but_records_the_session_at_it(self):
        self.seed_receipt("config-0")
        for runtime in RUNTIMES:
            with self.subTest(runtime=runtime):
                output, receipt, _ = self.hook(runtime, "UserPromptSubmit")
                text = output.get("hookSpecificOutput", {}).get("additionalContext", "")
                for part in ("Managed instruction text.", FACTS, "Saved handoff", "Skills to read first", "SESSION ID"):
                    self.assertNotIn(part, text)
                self.assertEqual(receipt["effective_config_id"], "config-1")
                self.assertEqual(receipt["event"], "prompt")

    def test_a_prompt_that_recovers_a_missed_start_delivers_no_rules_and_records_the_session(self):
        self.seed_receipt("config-1")
        with mock.patch("qorqut.bootstrap.recovery.read", return_value={"failure_id": "f"}):
            output, receipt, _ = self.hook("codex", "UserPromptSubmit")
        self.assertNotIn("Managed instruction text.", output.get("hookSpecificOutput", {}).get("additionalContext", ""))
        self.assertEqual(receipt["effective_config_id"], "config-1")

    def test_a_prompt_with_the_same_configuration_records_nothing(self):
        self.seed_receipt("config-1")
        self.response["mandatory_context"] = None
        for runtime in RUNTIMES:
            with self.subTest(runtime=runtime):
                self.assertIsNone(self.hook(runtime, "UserPromptSubmit")[1])

    def test_a_prompt_names_the_first_conversation_line_and_the_intake_reminder_for_the_coordinator(self):
        self.registration["operational_intake_enabled"] = True
        self.seed_receipt("config-1")
        self.response["mandatory_context"] = None
        for runtime in RUNTIMES:
            with self.subTest(runtime=runtime):
                text = self.hook(runtime, "UserPromptSubmit")[0]["hookSpecificOutput"]["additionalContext"]
                self.assertTrue(text.startswith("FIRST CONVERSATION: welcome the owner."))
                self.assertIn(self.instructions.render("operational-intake"), text)

    def test_a_pending_start_tells_the_session_to_go_on_and_the_recovery_follows_without_rules(self):
        session = SESSION

        def deliver(event):
            stream = io.StringIO()
            client = SimpleNamespace(post=lambda *_args: self.response)
            with mock.patch("qorqut.bootstrap.claude_session.snapshot_transcript"):
                run({"hook_event_name": event, "session_id": session}, self.registration_path, runtime="codex",
                    stream=stream, diagnostics=io.StringIO(), client_factory=lambda _: client)
            return json.loads(stream.getvalue())

        with mock.patch("qorqut.bootstrap.claude_session.prepare_with_retry",
                        side_effect=DomainError("bootstrap_pending", "Preparation pending")):
            pending = deliver("SessionStart")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("bootstrap_pending", pending)
        self.assertIn("Your instructions are in AGENTS.md, which your client loaded at start.", pending)
        recovered = deliver("UserPromptSubmit")["hookSpecificOutput"]["additionalContext"]
        self.assertIn(self.instructions.render("startup-recovered").strip(), recovered)
        self.assertNotIn("Managed instruction text.", recovered)
        self.assertNotIn("Managed instruction text.", deliver("UserPromptSubmit")["hookSpecificOutput"]["additionalContext"])

    def test_an_early_prompt_is_blocked_until_the_exact_opening_and_no_role_text_is_added_to_it(self):
        closed = "00000000-0000-4000-8000-000000000002"
        successor = "00000000-0000-4000-8000-000000000003"
        opening = "<qorqut-handoff>\nResume only now.\n</qorqut-handoff>"
        compaction_opening.stage(self.root, "one-handoff", closed, opening)
        self.assertFalse(hasattr(compaction_opening, "role_context"))
        self.assertNotIn("Managed instruction text.", self.start("codex", successor))
        self.seed_receipt("config-1", successor)
        backend = SimpleNamespace(post=mock.Mock(return_value=self.response))

        def submit(text, session=successor):
            result = io.StringIO()
            with mock.patch("qorqut.bootstrap.claude_session.snapshot_transcript"):
                run({"hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": text},
                    self.registration_path, runtime="codex",
                    client_factory=lambda _: SimpleNamespace(post=backend.post),
                    stream=result, diagnostics=io.StringIO())
            return json.loads(result.getvalue())

        self.assertEqual(submit("An early owner message."), {"decision": "block", "reason": compaction_opening.WAIT})
        self.assertEqual(submit(opening.replace("only now", "earlier"))["decision"], "block")
        backend.post.assert_not_called()
        self.assertNotIn("decision", submit("The incumbent can still resume.", closed))
        self.assertFalse(compaction_opening.staged(self.root, "one-handoff").get("received"))
        self.assertEqual(submit("An early owner message.")["decision"], "block")
        # A refresh that is only pending does not hold the exact opening back: the instructions are in the start file.
        with mock.patch("qorqut.bootstrap.claude_session.prepare_with_retry",
                        side_effect=DomainError("bootstrap_pending", "Preparation pending")):
            admitted = submit(opening)
        self.assertNotIn("decision", admitted)
        actual = admitted.get("hookSpecificOutput", {}).get("additionalContext", "")
        for role_text in ('<skill name="role"', "invoke the `role` skill", "role skill in"):
            self.assertNotIn(role_text, actual)
        self.assertNotIn("Managed instruction text.", actual)
        self.assertEqual(compaction_opening.staged(self.root, "one-handoff")["received"], successor)
        self.assertEqual(submit(opening, "another-session")["decision"], "block")
        self.assertEqual(compaction_opening.staged(self.root, "one-handoff")["received"], successor)

    def test_an_admitted_opening_adds_no_text_and_extension_texts_keep_the_whole_hook(self):
        successor = "00000000-0000-4000-8000-000000000003"
        opening = "<qorqut-handoff>Exact expected opening</qorqut-handoff>"
        compaction_opening.stage(self.root, "handoff", "previous", opening)
        self.seed_receipt("config-1", successor)
        self.response["mandatory_context"] = None
        self.response["extension_hooks"] = {"owner_message": [
            {"extension_id": "network", "entry_id": "entry-0", "name": "Network", "text": "A long note. " * 2000}]}
        with mock.patch("qorqut.bootstrap.claude_session.message_turn", return_value=True):
            output, _, client = self.hook("claude-code", "UserPromptSubmit", session=successor, prompt=opening)
        text = output["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("`role` skill", text)
        self.assertNotIn('<skill name="role"', text)
        self.assertLessEqual(len(text), CLAUDE_HOOK_LIMIT)
        self.assertIn("extension-notes-owner_message.md", text)
        self.assertEqual(client.compaction_opening["handoff"], "handoff")
        self.assertEqual(sorted(path.name for path in (self.root / ".qorqut").glob("startup-*")), [])

    def test_opening_receipt_failure_blocks_with_a_single_hook_response(self):
        successor = "00000000-0000-4000-8000-000000000003"
        opening = "<qorqut-handoff>Exact expected opening</qorqut-handoff>"
        compaction_opening.stage(self.root, "handoff", "previous", opening)
        hook = {"hook_event_name": "UserPromptSubmit", "session_id": successor, "prompt": opening}
        result = io.StringIO()
        diagnostics = io.StringIO()
        backend = SimpleNamespace(post=lambda *_args: self.response)
        with (mock.patch("qorqut.bootstrap.claude_session.snapshot_transcript"),
              mock.patch.object(compaction_opening, "release", side_effect=OSError("Cannot write receipt"))):
            run(hook, self.registration_path, runtime="codex", client_factory=lambda _: backend,
                stream=result, diagnostics=diagnostics)
        self.assertEqual(len(result.getvalue().splitlines()), 1)
        self.assertEqual(json.loads(result.getvalue())["decision"], "block")
        self.assertIn("internal_error", diagnostics.getvalue())
        self.assertFalse(compaction_opening.staged(self.root, "handoff").get("received"))

    def test_a_pending_refresh_still_admits_the_exact_opening_once(self):
        successor = "00000000-0000-4000-8000-000000000003"
        opening = "<qorqut-handoff>Resume the open work.</qorqut-handoff>"
        compaction_opening.stage(self.root, "handoff", "previous", opening)
        backend = SimpleNamespace(post=lambda *_args: self.response)

        def submit(text):
            result = io.StringIO()
            with (mock.patch("qorqut.bootstrap.claude_session.snapshot_transcript"),
                  mock.patch("qorqut.bootstrap.claude_session.prepare_with_retry",
                             side_effect=DomainError("bootstrap_pending", "Preparation pending"))):
                run({"hook_event_name": "UserPromptSubmit", "session_id": successor, "prompt": text},
                    self.registration_path, runtime="claude-code", client_factory=lambda _: backend,
                    stream=result, diagnostics=io.StringIO())
            return json.loads(result.getvalue())

        self.assertEqual(submit("Another prompt first.")["decision"], "block")
        self.assertFalse(compaction_opening.staged(self.root, "handoff").get("received"))
        admitted = submit(opening)
        self.assertNotIn("decision", admitted)
        self.assertIn("bootstrap_pending", admitted["hookSpecificOutput"]["additionalContext"])
        marker = compaction_opening.staged(self.root, "handoff")
        self.assertEqual((marker["received"], marker.get("published")), (successor, True))
        self.assertIsNone(compaction_opening.pending(self.root, successor, "An ordinary follow-up."))

    def test_unconfirmed_output_does_not_release_other_prompts(self):
        class BrokenOutput(io.StringIO):
            def flush(self):
                raise OSError("Cannot confirm output publication")

        workspace = self.root
        successor = "00000000-0000-4000-8000-000000000003"
        opening = "Expected opening"
        compaction_opening.stage(workspace, "handoff", "previous", opening)
        hook = {"hook_event_name": "UserPromptSubmit", "session_id": successor, "prompt": opening}
        result = BrokenOutput()
        backend = SimpleNamespace(post=lambda *_args: self.response)
        self.assertEqual(run(hook, self.registration_path, runtime="codex", client_factory=lambda _: backend,
                             stream=result, diagnostics=io.StringIO()), 1)
        self.assertEqual(len(result.getvalue().splitlines()), 1)
        self.assertTrue(compaction_opening.waiting(workspace, successor))
        self.assertFalse(compaction_opening.pending(workspace, successor, opening))
        self.assertEqual(compaction_opening.staged(workspace, "handoff")["received"], successor)

    def test_invalid_marker_does_not_release_replacement_startup(self):
        (self.root / compaction_opening.PENDING).write_text('{"received": [42]}', encoding="utf-8")
        outcome, _, _ = handle_hook({"hook_event_name": "UserPromptSubmit", "session_id": "fresh", "prompt": "An early message."},
                                    self.registration_path, runtime="codex")
        self.assertEqual(outcome, {"decision": "block", "reason": compaction_opening.WAIT})


if __name__ == "__main__":
    unittest.main()
