"""A Qorqut tool that a listed, unread skill names is refused until that skill is read in this conversation."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import uuid4

from qorqut_agentic.behavior import instructions as policy
from qorqut_agentic.behavior.instructions import from_catalog, skill_front_matter
from qorqut.bootstrap import activity_hook as hook
from qorqut.bootstrap import preparation, qorqbot_guide

from test_preparation_modes import Fixture as PreparationFixture

ROOT = Path(__file__).resolve().parents[3]
DEFAULTS = ROOT / "qorqut-agentic/src/qorqut_agentic/resources/defaults"
INSTRUCTIONS = DEFAULTS / "operations/runtime-instructions"
SKILLS = DEFAULTS / "operations/imported-role-skills/native/skills"
HOST = DEFAULTS / "operations/source-instructions/host/app"
BROWSER = SKILLS / "managed-browser-control/SKILL.md"
REMINDERS = SKILLS / "reminders/SKILL.md"
PERSONAL = SKILLS / "personal-record/SKILL.md"
CONTEXT = SKILLS / "context-relationships/SKILL.md"
# The real get-set-up skill names no tool; this stand-in does, to prove it is left out where the start loads it.
GET_SET_UP = ("---\nname: qorqut-role-get-set-up\ndescription: The first conversation.\n"
              "read_for: The first conversation with a new owner (`settings_set`)\n---\n\nBody.\n")
OWNER_INPUT = SKILLS / "owner-input/SKILL.md"
SESSION = "00000000-0000-4000-8000-000000000001"
Q = hook.SKILL_GATE_PREFIX


def catalog():
    return from_catalog(lambda path: (INSTRUCTIONS / path).read_text())


def skill(name, read_for=None, description="Does a thing."):
    lines = ["---", "name: " + name, "description: " + description]
    if read_for is not None:
        lines.append("read_for: " + read_for)
    return "\n".join([*lines, "---", "", "Body of " + name + "."]) + "\n"


class Workspace:
    """A prepared Claude Code agent folder: registration, the prepared instruction helper and snapshot, and skills."""

    def __init__(self, case, *, intake=False, snapshot=True, helper=True):
        temporary = tempfile.TemporaryDirectory()
        case.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        qorqut = self.root / ".qorqut"
        qorqut.mkdir()
        self.registration = qorqut / "registration.json"
        self.registration.write_text(json.dumps({"registration_id": "reg", "agent_id": "a", "workspace": str(self.root),
                                                 "operational_intake_enabled": intake}))
        if helper:
            shutil.copyfile(policy.__file__, qorqut / "agentic-instructions.py")
        if snapshot:
            (qorqut / "runtime-instructions.json").write_bytes(catalog().bytes())

    def install(self, *sources):
        for source in sources:
            text = source.read_text() if isinstance(source, Path) else source
            folder = self.root / ".claude/skills" / skill_front_matter(text)["name"]
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text(text)
        return self

    def record(self):
        path = hook.skill_gate_record_path(self.root, SESSION)
        return json.loads(path.read_text()) if path.exists() else {}


def call(tool, session=SESSION):
    return {"hook_event_name": "PreToolUse", "session_id": session, "tool_name": tool, "tool_input": {}}


def read(name, session=SESSION):
    return {"hook_event_name": "PostToolUse", "session_id": session, "tool_name": "Skill",
            "tool_input": {"skill": name}, "tool_response": {"success": True}}


def reason(output):
    specific = output["hookSpecificOutput"]
    assert specific["hookEventName"] == "PreToolUse" and specific["permissionDecision"] == "deny"
    return specific["permissionDecisionReason"]


class MapTests(unittest.TestCase):
    def test_tokens_prefix_and_exact_several_in_one_line(self):
        self.assertEqual(policy.skill_gate_tools("Personal (`personal_get`, `personal_set`) and `reminders_*`"),
                         ("personal_get", "personal_set", "reminders_*"))
        self.assertTrue(policy.skill_gate_covers("reminders_*", "reminders_create"))
        self.assertFalse(policy.skill_gate_covers("reminders_*", "reminder"))
        self.assertTrue(policy.skill_gate_covers("personal_set", "personal_set"))
        self.assertFalse(policy.skill_gate_covers("personal_get", "personal_get_all"))
        self.assertEqual(policy.skill_gate_tools("A plain phrase, no tool; a `kebab-name` is not a tool"), ())
        self.assertEqual(policy.skill_gate_tools(None), ())

    def test_read_only_lookups_are_exempt_from_exact_and_prefix_patterns(self):
        for name in ("context_find", "context_object", "context_expand", "context_home", "personal_get"):
            with self.subTest(tool=name):
                self.assertFalse(policy.skill_gate_covers(name, name))
                self.assertFalse(policy.skill_gate_covers(name.split("_")[0] + "_*", name))
        for name in ("context_edit", "context_retract", "context_instruct", "context_find_more", "personal_set",
                     "personal_get_all"):
            with self.subTest(tool=name):
                self.assertTrue(policy.skill_gate_covers(name, name))
                self.assertTrue(policy.skill_gate_covers(name.split("_")[0] + "_*", name))

    def test_map_comes_from_the_installed_skills_the_section_lists(self):
        space = Workspace(self).install(BROWSER, REMINDERS, PERSONAL,
                                        skill("qorqut-plain", "Plain work, no tool named"),
                                        skill("qorqut-described", None, "Read for `browser_turn` in the description."))
        found = policy.skill_gate_map(space.root, "claude-code")
        self.assertEqual(sorted(found), sorted([
            ("browser_turn", "qorqut-role-browser-control"), ("schedules_message_*", "qorqut-role-reminders"),
            ("personal_get", "qorqut-role-personal-record"), ("personal_set", "qorqut-role-personal-record")]))
        listed = {name for name, _ in policy.discovery_entries(space.root, "claude-code")}
        self.assertTrue({name for _, name in found} <= listed)

    def test_loaded_skills_are_left_out(self):
        space = Workspace(self).install(BROWSER, OWNER_INPUT, GET_SET_UP)
        everything = {name for _, name in policy.skill_gate_map(space.root, "claude-code")}
        self.assertIn("qorqut-role-owner-input", everything)
        self.assertIn("qorqut-role-get-set-up", everything)
        loaded = (*policy.ALWAYS_SKILLS, *policy.FIRST_CONVERSATION_SKILLS)
        ordubashy = {name for _, name in policy.skill_gate_map(space.root, "claude-code", loaded)}
        self.assertEqual(ordubashy, {"qorqut-role-browser-control"})

    def test_the_start_file_loads_the_always_loaded_skills_and_lists_no_other(self):
        loaded = (*policy.ALWAYS_SKILLS, *policy.FIRST_CONVERSATION_SKILLS)
        files = {f".claude/skills/{name}/SKILL.md":
                 f"---\nname: {name}\ndescription: Work.\nread_for: Work of {name}\n---\nBody of {name}\n".encode()
                 for name in (*loaded, "qorqut-role-browser-control")}
        resolver = SimpleNamespace(management=SimpleNamespace(first_conversation=lambda principal: "FIRST"))
        parts = preparation.start_parts(resolver, {"agent_id": str(uuid4()), "mandatory_context": {}}, catalog(), files,
                                        always_skills=True, inbox_available=False)
        # The start file loads the always-loaded skills; the start hook loads the first-conversation one, with its line.
        for name in policy.ALWAYS_SKILLS:
            self.assertIn(f'<skill name="{name}"', parts["skills"])
        self.assertNotIn("qorqut-role-get-set-up", parts["skills"])
        self.assertNotIn("qorqut-role-browser-control", parts["skills"])
        # The file lists no skill it does not load; the gate still names an unread one when its tool is called.
        self.assertNotIn("discovery", parts)


class GateTests(unittest.TestCase):
    def test_ordubashy_can_pair_discovery_with_a_known_skill_but_must_still_read_it(self):
        space = Workspace(self, intake=True).install(REMINDERS)
        rules = policy.from_prepared(space.registration).render("ordubashy-core")
        self.assertIn("need a tool lookup and already know the required skill is not yet loaded", rules)
        self.assertIn("call `Skill` and `ToolSearch` together", rules)
        self.assertIn("Read the skill and check the schema before using the tool", rules)
        for name in ("ToolSearch", "Skill"):
            self.assertIsNone(hook.skill_gate(call(name), space.registration, now=1))
        operation = Q + "schedules_message_set"
        hook.skill_gate_read({**read("qorqut-role-reminders"), "tool_name": "ToolSearch",
                              "tool_input": {"query": "select:" + operation}}, space.registration)
        self.assertIn("qorqut-role-reminders", reason(hook.skill_gate(call(operation), space.registration, now=2)))
        hook.skill_gate_read(read("qorqut-role-reminders"), space.registration)
        self.assertIsNone(hook.skill_gate(call(operation), space.registration, now=3))

    def test_lookups_pass_without_a_skill_read_but_writes_still_refuse(self):
        space = Workspace(self).install(CONTEXT, PERSONAL)
        lookups = ("context_find", "context_object", "context_expand", "context_home", "personal_get")
        for name in lookups:
            with self.subTest(tool=name):
                self.assertIsNone(hook.skill_gate(call(Q + name), space.registration, now=1))
        self.assertEqual(space.record(), {})

        for name, skill_name in (("context_edit", "qorqut-role-context-relationships"),
                                 ("context_retract", "qorqut-role-context-relationships"),
                                 ("context_instruct", "qorqut-role-context-relationships"),
                                 ("context_other", "qorqut-role-context-relationships"),
                                 ("personal_set", "qorqut-role-personal-record")):
            with self.subTest(tool=name):
                self.assertIn(f"`{name}` is covered by the skill {skill_name},",
                              reason(hook.skill_gate(call(Q + name), space.registration, now=1)))

    def test_lookups_in_a_batch_pass_but_a_write_still_refuses(self):
        space = Workspace(self).install(CONTEXT, PERSONAL)

        def batch(*operations):
            entries = [{"id": str(index), "operation": operation, "arguments": {}}
                       for index, operation in enumerate(operations)]
            return {**call(Q + "operations_batch"), "tool_input": {"operations": entries}}

        lookups = ("context_find", "context_object", "context_expand", "context_home", "personal_get")
        self.assertIsNone(hook.skill_gate(batch(*lookups), space.registration, now=1))
        self.assertEqual(space.record(), {})
        self.assertIn("`context_edit` is covered by the skill qorqut-role-context-relationships,",
                      reason(hook.skill_gate(batch(*lookups, "context_edit"), space.registration, now=1)))

    def test_unread_refuses_and_names_the_skill_then_a_read_lets_it_through(self):
        space = Workspace(self).install(BROWSER)
        text = reason(hook.skill_gate(call(Q + "browser_turn"), space.registration, now=100))
        self.assertEqual(text, "Not run. `browser_turn` is covered by the skill qorqut-role-browser-control, which you "
                               "have not read in this conversation. Read it in full now with the Skill tool, by that "
                               "name, then make this call again.")
        hook.skill_gate_read(read("qorqut-role-browser-control"), space.registration)
        self.assertIsNone(hook.skill_gate(call(Q + "browser_turn"), space.registration, now=101))
        self.assertEqual(space.record()["read"], ["qorqut-role-browser-control"])

    def test_a_prefixed_skill_name_counts_as_read(self):
        space = Workspace(self).install(REMINDERS)
        hook.skill_gate_read(read("project:qorqut-role-reminders"), space.registration)
        self.assertIsNone(hook.skill_gate(call(Q + "schedules_message_set"), space.registration, now=1))

    def test_a_failed_skill_call_or_another_tool_records_nothing(self):
        space = Workspace(self).install(BROWSER)
        hook.skill_gate_read({**read("qorqut-role-browser-control"), "tool_response": {"success": False}}, space.registration)
        hook.skill_gate_read({**read("qorqut-role-browser-control"), "tool_name": "Read"}, space.registration)
        self.assertEqual(space.record(), {})

    def test_other_tools_and_uncovered_qorqut_tools_pass_without_a_record(self):
        space = Workspace(self).install(BROWSER, REMINDERS)
        for tool in ("Bash", "Read", "Skill", "mcp__claude_ai_Gmail__send_email", "mcp__other__browser_turn",
                     Q + "tasks_list", Q, "browser_turn"):
            with self.subTest(tool=tool):
                self.assertIsNone(hook.skill_gate(call(tool), space.registration, now=1))
        self.assertEqual(space.record(), {})

    def test_another_conversation_starts_unread(self):
        space = Workspace(self).install(BROWSER)
        hook.skill_gate_read(read("qorqut-role-browser-control"), space.registration)
        other = "00000000-0000-4000-8000-000000000002"
        self.assertIsNotNone(hook.skill_gate(call(Q + "browser_turn", other), space.registration, now=1))

    def test_several_unread_skills_are_all_named(self):
        space = Workspace(self).install(BROWSER, skill("qorqut-role-extra", "More browser work (`browser_*`)"))
        text = reason(hook.skill_gate(call(Q + "browser_turn"), space.registration, now=1))
        self.assertIn("the skills qorqut-role-browser-control and qorqut-role-extra,", text)
        self.assertIn("Read each of them in full now", text)
        hook.skill_gate_read(read("qorqut-role-extra"), space.registration)
        text = reason(hook.skill_gate(call(Q + "browser_turn"), space.registration, now=30))
        self.assertIn("the skill qorqut-role-browser-control,", text)
        self.assertNotIn("qorqut-role-extra", text)

    def test_ordubashy_loaded_skills_are_never_gated(self):
        space = Workspace(self, intake=True).install(OWNER_INPUT, GET_SET_UP, BROWSER)
        self.assertIsNone(hook.skill_gate(call(Q + "signoffs_input_create"), space.registration, now=1))
        self.assertIsNone(hook.skill_gate(call(Q + "settings_set"), space.registration, now=1))
        self.assertIsNotNone(hook.skill_gate(call(Q + "browser_turn"), space.registration, now=1))
        worker = Workspace(self).install(OWNER_INPUT)
        self.assertIsNotNone(hook.skill_gate(call(Q + "signoffs_input_create"), worker.registration, now=1))

    def test_a_batch_is_checked_by_the_calls_inside_it(self):
        space = Workspace(self).install(BROWSER, REMINDERS)

        def batch(*operations):
            entries = [{"id": str(index), "operation": operation, "arguments": {}}
                       for index, operation in enumerate(operations)]
            return {**call(Q + "operations_batch"), "tool_input": {"operations": entries}}

        self.assertIsNone(hook.skill_gate(batch("tasks_list", "inbox_list"), space.registration, now=1))
        self.assertEqual(space.record(), {})
        text = reason(hook.skill_gate(batch("tasks_list", "schedules_message_set", "browser_turn"), space.registration, now=1))
        self.assertIn("`schedules_message_set` is covered by the skill qorqut-role-reminders,", text)
        hook.skill_gate_read(read("qorqut-role-reminders"), space.registration)
        text = reason(hook.skill_gate(batch("tasks_list", "schedules_message_set", "browser_turn"), space.registration, now=2))
        self.assertIn("`browser_turn` is covered by the skill qorqut-role-browser-control,", text)
        hook.skill_gate_read(read("qorqut-role-browser-control"), space.registration)
        self.assertIsNone(hook.skill_gate(batch("tasks_list", "schedules_message_set", "browser_turn"), space.registration, now=3))
        for malformed in ({}, {"operations": "browser_turn"}, {"operations": [None, {"operation": 5}]}):
            with self.subTest(malformed=malformed):
                self.assertIsNone(hook.skill_gate({**call(Q + "operations_batch"), "tool_input": malformed},
                                                  space.registration, now=4))

    def test_a_call_whose_skill_is_read_writes_nothing(self):
        space = Workspace(self).install(BROWSER)
        hook.skill_gate_read(read("qorqut-role-browser-control"), space.registration)
        with mock.patch.object(hook, "skill_gate_save") as save:
            self.assertIsNone(hook.skill_gate(call(Q + "browser_turn"), space.registration, now=1))
        save.assert_not_called()

    def test_a_snapshot_without_the_message_uses_the_built_in_wording(self):
        space = Workspace(self, snapshot=False).install(BROWSER)
        self.assertIn("covered by the skill qorqut-role-browser-control",
                      reason(hook.skill_gate(call(Q + "browser_turn"), space.registration, now=1)))

    def test_the_built_in_wording_is_the_message_asset(self):
        for key, built_in in (("skill-gate-refusal", policy.SKILL_GATE_REFUSAL),
                              ("skill-gate-refusal-several", policy.SKILL_GATE_REFUSAL_SEVERAL)):
            with self.subTest(key=key):
                self.assertEqual((INSTRUCTIONS / "messages" / (key + ".md")).read_text(), built_in)
                self.assertIn(key, catalog().document["messages"])


class RoundTests(unittest.TestCase):
    def test_a_parallel_batch_is_one_round_and_three_rounds_then_the_calls_go_through(self):
        space = Workspace(self).install(BROWSER)
        gate = lambda now: hook.skill_gate(call(Q + "browser_turn"), space.registration, now=now)
        for now in (100, 100.2, 100.5, 109):  # Round 1, one batch.
            self.assertIsNotNone(gate(now))
        self.assertEqual(space.record()["refusals"]["qorqut-role-browser-control"]["rounds"], 1)
        self.assertIsNotNone(gate(111))  # Round 2.
        self.assertIsNotNone(gate(130))  # Round 3.
        self.assertIsNotNone(gate(135))  # Still round 3.
        self.assertEqual(space.record()["refusals"]["qorqut-role-browser-control"]["rounds"], 3)
        self.assertIsNone(gate(141))  # The valve opens and stays open, counted.
        self.assertIsNone(gate(142))
        entry = space.record()["refusals"]["qorqut-role-browser-control"]
        self.assertEqual((entry["released_at"], entry["passed"], entry["rounds"]), (141, 2, 3))

    def test_fast_repeated_retries_cannot_hold_a_round_open_forever(self):
        space = Workspace(self).install(BROWSER)
        results = [hook.skill_gate(call(Q + "browser_turn"), space.registration, now=100 + step * 5)
                   for step in range(12)]
        self.assertIsNone(results[-1])


class FailOpenTests(unittest.TestCase):
    def test_every_fault_lets_the_call_continue(self):
        space = Workspace(self).install(BROWSER)
        missing = space.root / ".qorqut/missing.json"
        broken = Workspace(self).install(BROWSER)
        broken.registration.write_text("{not json")
        no_helper = Workspace(self, helper=False).install(BROWSER)
        old_helper = Workspace(self).install(BROWSER)
        (old_helper.root / ".qorqut/agentic-instructions.py").write_text("ALWAYS_SKILLS = ()\n")
        bad_record = Workspace(self).install(BROWSER)
        path = hook.skill_gate_record_path(bad_record.root, SESSION)
        path.parent.mkdir(parents=True)
        path.write_text("[1, 2")
        cases = {"missing registration": (call(Q + "browser_turn"), missing),
                 "unreadable registration": (call(Q + "browser_turn"), broken.registration),
                 "no prepared helper": (call(Q + "browser_turn"), no_helper.registration),
                 "helper from before the gate": (call(Q + "browser_turn"), old_helper.registration),
                 "unreadable record": (call(Q + "browser_turn"), bad_record.registration),
                 "no session": ({**call(Q + "browser_turn"), "session_id": None}, space.registration),
                 "no tool name": ({"hook_event_name": "PreToolUse", "session_id": SESSION}, space.registration)}
        for label, (event, registration) in cases.items():
            with self.subTest(case=label):
                self.assertEqual(self.run_main(event, registration), "")
        for raw in ("", "{", "[]", "null", json.dumps({"hook_event_name": "PostToolUse", "session_id": SESSION,
                                                       "tool_name": "Skill", "tool_input": "x"})):
            with self.subTest(raw=raw):
                self.assertEqual(self.run_main(raw, space.registration), "")

    def run_main(self, event, registration):
        raw = event if isinstance(event, str) else json.dumps(event)
        with mock.patch.object(sys, "stdin", mock.Mock(read=lambda *_: raw)), \
                mock.patch.object(sys, "stdout", new_callable=__import__("io").StringIO) as out:
            hook.skill_gate_main(registration)
        return out.getvalue()

    def test_only_single_ungated_lookups_skip_skill_discovery(self):
        space = Workspace(self, intake=True).install(CONTEXT, PERSONAL)
        prepared = hook.agentic_policy(space.registration)
        lookup = call(Q + "context_find")
        batch = call(Q + "operations_batch")
        batch["tool_input"] = {"operations": [{"id": "1", "operation": "context_find", "arguments": {}}]}
        with mock.patch.object(hook, "agentic_policy", return_value=prepared) as load, \
                mock.patch.object(prepared, "installed_skills", wraps=prepared.installed_skills) as scan:
            for operation in prepared.SKILL_GATE_UNGATED:
                self.assertEqual(self.run_main(call(Q + operation), space.registration), "")
            self.assertEqual(load.call_count, len(prepared.SKILL_GATE_UNGATED))
            scan.assert_not_called()
            self.assertEqual(space.record(), {})

            # Even if a future policy exempts the wrapper, its inner operations still matter.
            prepared.SKILL_GATE_UNGATED |= {"operations_batch"}
            for event in ({**lookup, "tool_input": None}, batch):
                self.assertEqual(self.run_main(event, space.registration), "")
                scan.assert_called_once()
                scan.reset_mock()
            batch["tool_input"]["operations"].append({"id": "2", "operation": "context_edit", "arguments": {}})
            for event in (call(Q + "context_find_more"), batch):
                output = self.run_main(event, space.registration)
                self.assertIn("qorqut-role-context-relationships", reason(json.loads(output)))
                scan.assert_called_once()
                scan.reset_mock()

    def test_a_helper_without_an_exemption_set_still_applies_its_own_gate(self):
        space = Workspace(self).install(CONTEXT)
        prepared = hook.agentic_policy(space.registration)
        prepared.skill_gate_covers = lambda pattern, name: pattern == "context_*" and name.startswith("context_")
        with mock.patch.object(hook, "agentic_policy", return_value=prepared):
            for exemption in (None, "context_find", frozenset()):
                if exemption is None:
                    del prepared.SKILL_GATE_UNGATED
                else:
                    prepared.SKILL_GATE_UNGATED = exemption
                output = self.run_main(call(Q + "context_find"), space.registration)
                self.assertIn("qorqut-role-context-relationships", reason(json.loads(output)))

    def test_a_skill_folder_change_is_seen_at_the_next_call(self):
        space = Workspace(self).install(BROWSER)
        self.assertIsNone(hook.skill_gate(call(Q + "schedules_message_set"), space.registration, now=1))
        space.install(REMINDERS)  # As a bootstrap skill refresh would.
        self.assertIsNotNone(hook.skill_gate(call(Q + "schedules_message_set"), space.registration, now=2))


class StandaloneTests(unittest.TestCase):
    def test_the_prepared_hook_file_runs_isolated_with_the_standard_library_only(self):
        space = Workspace(self).install(BROWSER)
        script = space.root / ".qorqut/activity-hook.py"
        shutil.copyfile(hook.__file__, script)

        # -S proves the copy needs nothing but the standard library, which is the rule on Linux and Mac; Windows takes
        # the installed system layer for its lock, so the copy is run there as the installed helper runs it, with -I.
        isolated = ["-I"] if sys.platform == "win32" else ["-I", "-S"]

        def run(event):
            done = subprocess.run([sys.executable, *isolated, str(script), "--registration", str(space.registration),
                                   "--runtime", "claude-code", "--skill-gate"], input=json.dumps(event),
                                  capture_output=True, text=True, timeout=20)
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            return done.stdout
        first = json.loads(run(call(Q + "browser_turn")))
        self.assertIn("qorqut-role-browser-control", reason(first))
        self.assertEqual(run(read("qorqut-role-browser-control")), "")
        self.assertEqual(run(call(Q + "browser_turn")), "")


class RegistrationTests(PreparationFixture):
    def test_claude_code_gets_the_gate_and_codex_does_not(self):
        projection = self.build(False)
        local = json.loads(projection.files[".claude/settings.local.json"])["hooks"]
        pre = [entry for entry in local["PreToolUse"] if entry.get("matcher") == "mcp__qorqut__.*"]
        post = [entry for entry in local["PostToolUse"] if entry.get("matcher") == "Skill"]
        self.assertEqual(len(pre), 1)
        self.assertEqual(len(post), 1)
        for entry in (*pre, *post):
            (command,) = entry["hooks"]
            self.assertTrue(command["command"].endswith(" --runtime claude-code --skill-gate"))
            self.assertLessEqual(command["timeout"], 10)
        self.assertEqual(len([e for e in local["PreToolUse"] if e.get("matcher") == "mcp__claude_ai_.*"]), 1)
        self.assertEqual(len([e for e in local["PreToolUse"] if "matcher" not in e]), 1)  # The activity hook, unchanged.
        codex = projection.files[".codex/hooks.json"].decode() + projection.files[".qorqut/codex-hook"].decode()
        self.assertNotIn("skill-gate", codex)
        self.assertNotIn("mcp__qorqut__", codex)


class DefaultSkillTests(unittest.TestCase):
    """Every backticked tool in a default skill's `read_for` names a real Qorqut tool."""

    def known_tools(self):
        from qorqut.composition import policy as composition
        from qorqut.composition.catalog import builtin_registry
        names = {entry.name for entry in builtin_registry().entries()}
        # Tools installed later by their own contributions, not declared in the built-in catalog.
        names |= composition.ORDUBASHY_SETTINGS
        names |= composition.EXPERIENCE_WORK | composition.EXPERIENCE_READS
        names |= composition.SCHEDULES_SIGNOFF | composition.SCHEDULES_DIRECT
        names |= composition.SESSION_MANAGER_OPERATIONS | {"session_report"}
        return names

    def test_every_token_matches_a_real_tool(self):
        known = self.known_tools()
        texts = {path.relative_to(DEFAULTS).as_posix(): path.read_text()
                 for path in DEFAULTS.rglob("SKILL.md") if "instance-template" not in path.parts}
        texts["qorqbot_guide"] = qorqbot_guide.SKILL
        checked = 0
        for where, text in texts.items():
            for token in policy.skill_gate_tools(skill_front_matter(text).get("read_for")):
                checked += 1
                with self.subTest(skill=where, token=token):
                    self.assertTrue(token in known or any(policy.skill_gate_covers(token, name) for name in known))
        self.assertGreaterEqual(checked, 18)

    def test_every_backticked_token_is_read_as_a_tool(self):
        """No backticked text in a default `read_for` is silently dropped by the token pattern."""
        for path in DEFAULTS.rglob("SKILL.md"):
            phrase = skill_front_matter(path.read_text()).get("read_for", "")
            with self.subTest(skill=path.relative_to(DEFAULTS).as_posix()):
                self.assertEqual(len(policy.skill_gate_tools(phrase)), len(set(re.findall(r"`([^`]*)`", phrase))))


class ManagedSkillMetadataTests(unittest.TestCase):
    def test_managed_role_metadata_keeps_the_read_for_line(self):
        from qorqut.agents import cleanup_workflow
        from qorqut.agents.resolver import AgentConfigResolver

        name = "qorqut-role-personal-record"
        role = SimpleNamespace(kind="role", id="worker", version="1.0.0", digest="role",
                               skills=[{"id": "personal-record", "name": name}])
        view = SimpleNamespace(consistent=lambda read: read(),
                               _bindings={("role", "worker"): {"enabled": True, "template": False, "skills":
                                   [{"native_skill_id": "personal-record", "canonical_entry": "test/personal"}]}},
                               layer=SimpleNamespace(catalog=SimpleNamespace(
                                   read_entry=lambda ref: {"resources": [], "frontmatter": {"name": name}})),
                               skill_files=lambda *args, **kwargs: {"SKILL.md": PERSONAL.read_bytes()})
        resolver = SimpleNamespace(require_agentic_view=lambda: view, packages_for_profile=lambda profile: [role],
                                   _extension_skills=lambda *args, **kwargs: ())
        profile = SimpleNamespace(data={"role": {"id": role.id, "version": role.version}},
                                  scope=SimpleNamespace(global_capabilities=()))
        with (mock.patch.object(cleanup_workflow, "skill_metadata", return_value={"name": "cleanup"}),
              mock.patch.object(cleanup_workflow, "skill_files", return_value={"SKILL.md": b"cleanup"})):
            metadata, _ = AgentConfigResolver.managed_skills(resolver, profile, selection={})
        found = next(item for item in metadata if item["name"] == name)
        self.assertEqual(found["read_for"], skill_front_matter(PERSONAL.read_text())["read_for"])

    def test_managed_extension_metadata_keeps_the_read_for_line(self):
        from qorqut.agents.resolver import AgentConfigResolver

        front = {"description": "Test work.", "read_for": "Test work (`sample_*`)"}
        body = {"SKILL.md": b"test skill"}
        view = SimpleNamespace(extension_skills=lambda package, selection: (
            [("qorqut-plugin-sample", front, {"entry_id": "sample"}, body)], None))
        resolver = AgentConfigResolver.__new__(AgentConfigResolver)
        resolver.extensions = SimpleNamespace()
        [(item, _)] = resolver._extension_skills(view, {"package_ids": ["sample"]},
                                                  [("sample", "1.0.0", "digest")], taken=())
        self.assertEqual(item["read_for"], front["read_for"])

    def test_cleanup_metadata_keeps_the_read_for_line(self):
        from qorqut.agents import cleanup_workflow

        metadata = cleanup_workflow.skill_metadata()
        front = skill_front_matter(cleanup_workflow.skill_files()["SKILL.md"].decode())
        self.assertEqual(metadata["read_for"], front["read_for"])


if __name__ == "__main__":
    unittest.main()
