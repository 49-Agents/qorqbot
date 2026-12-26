"""AGENTS.md is the one start file of both clients, composed at preparation from the configuration and the skill files being
written; CLAUDE.md is its own paragraph and the inbox guidance, and imports it.

The resolver and the agent configuration are the small stand-ins of ``test_preparation_modes``; the runtime instructions
are the packaged ones, and every path is a temporary folder."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import uuid4

from qorqut.agentic import text
from qorqut.agents import context, role_workflow
from qorqut.bootstrap import preparation
from qorqut.catalog.packages import content_hash
from qorqut.instance_paths import InstancePaths
from qorqut_agentic.behavior import instructions as policy
from qorqut_agentic.behavior import sources as instruction_sources
from qorqut_agentic.behavior import workspace
from qorqut_operations.contracts import DomainError

from test_preparation_modes import Fixture as PreparationFixture

INSTRUCTIONS = (Path(__file__).resolve().parents[3]
                / "qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/runtime-instructions")
# The fixture stands in for ``documents``; this test composes the real one.
DOCUMENTS = workspace.documents
AGENT = str(uuid4())
RULES = "## Core Working Rules\nManaged rule text."
FACTS = "# Qorqut Configuration c1\n## Identity And Assignment\nYou are the test agent."
NOTE = "Inbox: nothing needs to be started."
FIRST = "FIRST CONVERSATION: welcome the owner."
ON_DEMAND = "qorqut-role-reminders"


def skill(name, body, read_for=None):
    front = f"---\nname: {name}\ndescription: Work that uses {name}.\n" + (f"read_for: {read_for}\n" if read_for else "")
    return (front + f"---\n{body}\n").encode()


def skill_files():
    files = {}
    for name in (*policy.ALWAYS_SKILLS, *policy.FIRST_CONVERSATION_SKILLS):
        files[name] = skill(name, f"BODY of {name}", f"Work of {name}")
    files[ON_DEMAND] = skill(ON_DEMAND, f"BODY of {ON_DEMAND}", "Reminders (`reminders_*`)")
    return {f"{directory}/{name}/SKILL.md": body for name, body in files.items() for directory in policy.SKILL_ROOTS.values()}


class StartFile(PreparationFixture):
    def setUp(self):
        super().setUp()
        self.instructions = policy.from_catalog(lambda path: (INSTRUCTIONS / path).read_text(encoding="utf-8"))
        view = SimpleNamespace(runtime_instructions=lambda: self.instructions)
        self.resolver.require_agentic_view = lambda: view
        self.data.update(agent_id=AGENT, inbox_session_note=NOTE,
                         mandatory_context={"rendered": RULES + "\n\n" + FACTS, "instructions": RULES, "context": FACTS})
        self.files = skill_files()
        self.coordinator = AGENT
        for target, replacement in (
                ("qorqut_agentic.behavior.workspace.documents", DOCUMENTS),
                ("qorqut.bootstrap.preparation.skill_projection", lambda resolver, data, originals=None: (dict(self.files), {})),
                ("qorqut.management.identity.configured_ordubashy", lambda uow: self.coordinator)):
            patch = mock.patch(target, replacement)
            patch.start()
            self.addCleanup(patch.stop)

    def agents(self, role="ordubashy", **changes):
        self.data["role"] = {"id": role}
        self.data.update(changes)
        return preparation.build_projection(self.resolver, self.config, registration_id="reg-1",
                                            endpoint="http://127.0.0.1:1096", interpreter=sys.executable).files["AGENTS.md"].decode()

    def test_ordubashys_agents_md_holds_the_rules_once_then_the_context_and_the_skills_and_lists_no_other_skill(self):
        core = self.instructions.render("ordubashy-core")
        self.data["mandatory_context"] = {"rendered": "", "instructions": "## Core Working Rules\n" + core, "context": FACTS}
        agents = self.agents()
        self.assertEqual(agents.count(core), 1)
        self.assertEqual(agents.count(FACTS), 1)
        for name in policy.ALWAYS_SKILLS:
            self.assertEqual(agents.count(f"BODY of {name}"), 1, name)
            self.assertIn(f'<skill name="{name}" path=".claude/skills/{name}/SKILL.md (Claude Code) or '
                          f'.agents/skills/{name}/SKILL.md (Codex)">', agents)
        self.assertEqual(agents.count(self.instructions.render("skills-header")), 1)
        # A skill that is not loaded in full is not listed either: each client lists the agent's skill folders itself.
        self.assertNotIn("# Skills to read first", agents)
        self.assertNotIn(f"read {ON_DEMAND}.", agents)
        self.assertNotIn("read qorqut-role-get-set-up.", agents)
        self.assertNotIn(f"BODY of {ON_DEMAND}", agents)
        self.assertNotIn("BODY of qorqut-role-get-set-up", agents)
        self.assertNotIn("read role.", agents)
        order = [agents.index(part) for part in ("Prepared Agent:", core, "# Qorqut Configuration c1", "# Always-loaded skills")]
        self.assertEqual(order, sorted(order))

    def test_a_workers_agents_md_holds_its_rules_and_context_and_no_coordinator_rules(self):
        self.coordinator = str(uuid4())
        agents = self.agents(role="worker")
        self.assertEqual(agents.count(RULES), 1)
        self.assertEqual(agents.count(FACTS), 1)
        for part in ("# Always-loaded skills", "BODY of qorqut-role-owner-input", "Operational delegation",
                     self.instructions.render("workspace-global-coordination").strip()):
            self.assertNotIn(part, agents)
        # No skill is listed in the file: the client lists the worker's skill folders itself.
        self.assertNotIn("# Skills to read first", agents)
        self.assertNotIn("read qorqut-role-owner-input.", agents)

    def test_claude_md_imports_agents_md_and_holds_nothing_else_of_the_start_text(self):
        for role, coordinator in (("ordubashy", AGENT), ("worker", str(uuid4()))):
            with self.subTest(role=role):
                self.coordinator = coordinator
                self.agents(role=role)
                files = preparation.build_projection(self.resolver, self.config, registration_id="reg-1",
                                                     endpoint="http://127.0.0.1:1096", interpreter=sys.executable).files
                claude = files["CLAUDE.md"].decode()
                self.assertIn("\n@AGENTS.md\n", claude)
                self.assertEqual(claude.count("@"), 1)
                for part in ("startup-instructions", "Prepared Agent:", "Managed rule text.", "Always-loaded skills",
                             "Skills to read first", "Operational delegation"):
                    self.assertNotIn(part, claude)
                self.assertIn("Prepared Agent:", files["AGENTS.md"].decode())
                self.assertLess(len(claude), 1000)

    def real_work_loop(self):
        """The packaged work loop text instead of the fixture's one-word stand-in for every rendered instruction."""
        patch = mock.patch("qorqut.agentic.text.render", lambda view, source, path, **values: text.bundled(source, path, **values))
        patch.start()
        self.addCleanup(patch.stop)

    def test_agents_md_ends_with_the_work_loop_section_once_for_both_roles(self):
        self.real_work_loop()
        for role, coordinator in (("ordubashy", AGENT), ("worker", str(uuid4()))):
            with self.subTest(role=role):
                self.coordinator = coordinator
                agents = self.agents(role=role)
                loop = role_workflow.work_loop(None, ordubashy=role == "ordubashy")
                self.assertEqual(agents.count("# Work loop"), 1)
                self.assertTrue(agents.endswith(loop), "the work loop is the last section")
                self.assertEqual(agents.count(loop), 1)
                # The rules hold no second copy: the fixture's rules and the managed ones carry no work loop section.
                self.assertNotIn("Role Work Loop", agents)
                flat = " ".join(agents.split())
                self.assertEqual(flat.count("This work loop applies from the start of every conversation and after a handoff opening."), 1)

    def test_a_sessions_start_file_has_no_work_loop_and_no_inbox_text(self):
        self.real_work_loop()
        self.coordinator = str(uuid4())
        self.data["tools"] = [{"canonical_operation": "inbox_list", "available": True, "exposed_aliases": []}]
        worker = self.agents(role="worker")
        self.assertIn("# Work loop", worker)
        session = self.agents(role="session")
        for part in ("# Work loop", "Agent inbox", "queued responsibilities", NOTE, "agent_work_update", "todo_get"):
            self.assertNotIn(part, session)
        self.assertEqual(session.count(RULES), 1)
        self.assertEqual(session.count(FACTS), 1)
        self.assertIn("BRIEF.md", session)
        files = preparation.build_projection(self.resolver, self.config, registration_id="reg-1",
                                             endpoint="http://127.0.0.1:1096", interpreter=sys.executable).files
        claude = files["CLAUDE.md"].decode()
        self.assertIn("\n@AGENTS.md\n", claude)
        for part in ("work loop", "Inbox", "inbox"):
            self.assertNotIn(part, claude)

    def test_only_a_claude_session_is_left_to_find_the_code_paths_in_its_working_directories(self):
        self.resolver.paths = InstancePaths(self.root, {})
        self.connection.execute("INSERT INTO projects VALUES ('p1','alpha',NULL)")
        code = self.root / "operations" / "projects" / "alpha" / "code"
        code.mkdir(parents=True)
        self.coordinator = str(uuid4())
        listed = self.instructions.render("workspace-code-roots")
        short = self.instructions.render("workspace-code-roots-listed")
        for role, runtime, printed in (("session", "claude-code", False), ("session", "codex", True),
                                       ("worker", "claude-code", True)):
            with self.subTest(role=role, runtime=runtime):
                self.data["role"], self.data["runtime"] = {"id": role}, runtime
                files = preparation.build_projection(self.resolver, self.config, registration_id="reg-1",
                                                     endpoint="http://127.0.0.1:1096", interpreter=sys.executable).files
                agents = files["AGENTS.md"].decode()
                granted = json.loads(files[".claude/settings.local.json"])["permissions"]["additionalDirectories"]
                self.assertEqual(granted, [str(code)])
                self.assertEqual(agents.count(f"- `{code}`"), int(printed))
                self.assertEqual(agents.count(str(code)), int(printed))
                self.assertIn(listed if printed else short, agents)
                self.assertIn("\n\nProject code workspaces", agents)

    def projects_with_descriptions(self):
        """Three projects, one below another, and a context that holds their whole directory."""
        view = self.resolver.require_agentic_view()
        view.resource = lambda source, path, symbol=None: {
            "encoding": "utf-8", "content": instruction_sources.seed_bytes(source, path).decode()}
        self.resolver.paths = InstancePaths(self.root, {})
        for column in ("name", "parent_id", "config_json"):
            self.connection.execute(f"ALTER TABLE projects ADD COLUMN {column}")
        self.connection.execute("CREATE TABLE tasks (id TEXT, project_id TEXT)")
        rows = []
        for identity, parent in (("p-shop", None), ("p-stall", "p-shop"), ("p-blog", None)):
            row = {"id": identity, "slug": identity[2:], "name": identity[2:].title(), "parent_id": parent,
                   "config_json": json.dumps({"one_liner": f"What {identity} is for.", "aliases": [f"the {identity}"]})}
            self.connection.execute("INSERT INTO projects (id,slug,name,parent_id,config_json) VALUES (?,?,?,?,?)",
                                    tuple(row.values()))
            rows.append(row)
        complete = context.project_directory(rows, agentic_view=view)
        self.data["mandatory_context"] = {"rendered": "", "instructions": RULES,
                                          "context": f"{FACTS}\n\n## Projects\n{complete}\n\n## Context Home\nGraph."}
        return complete

    def prepared(self, role="session", **values):
        self.data["role"] = {"id": role}
        return preparation.build_projection(self.resolver, self.config, registration_id="reg-1",
                                            endpoint="http://127.0.0.1:1096", interpreter=sys.executable, **values)

    def task(self, identity, project):
        self.connection.execute("INSERT INTO tasks VALUES (?,?)", (identity, project))
        return identity

    def test_a_session_reads_the_descriptions_of_its_tasks_projects_and_the_rest_in_projects_md(self):
        complete = self.projects_with_descriptions()
        self.connection.execute("INSERT INTO sessions VALUES (?,?)",
                                (AGENT, json.dumps([self.task("t1", "p-stall")])))
        session = self.prepared()
        agents = session.files["AGENTS.md"].decode()
        for identity in ("p-shop", "p-stall", "p-blog"):
            self.assertIn(f"({identity}).", agents)
            self.assertIn(f"the {identity}", agents)
        self.assertEqual([agents.count(f"What {name} is for.") for name in ("p-shop", "p-stall", "p-blog")], [1, 1, 0])
        self.assertIn(self.instructions.render("workspace-project-index").strip(), agents)
        self.assertEqual(session.files["PROJECTS.md"].decode(), complete + "\n")
        self.assertIn("PROJECTS.md)", " ".join(json.loads(
            session.files[".claude/settings.local.json"])["permissions"]["deny"]))
        # The choice is recorded and kept, so a Task moved later does not change the start file.
        self.assertEqual(session.metadata["described_projects"], ["p-shop", "p-stall"])
        self.connection.execute("UPDATE tasks SET project_id='p-blog'")
        again = self.prepared(described_projects=session.metadata["described_projects"])
        self.assertEqual((again.files["AGENTS.md"], again.files["PROJECTS.md"]),
                         (session.files["AGENTS.md"], session.files["PROJECTS.md"]))
        # Every other role keeps the whole directory, without the line and the file.
        other = self.prepared(role="worker")
        self.assertIn(complete, other.files["AGENTS.md"].decode())
        self.assertNotIn("PROJECTS.md", other.files)
        self.assertNotIn("PROJECTS.md", other.files["AGENTS.md"].decode())
        self.assertNotIn("described_projects", other.metadata)

    def test_a_session_whose_projects_are_not_known_keeps_every_description(self):
        complete = self.projects_with_descriptions()
        of_shop, without, archived = self.task("t1", "p-shop"), self.task("t2", None), self.task("t3", "p-old")
        self.connection.execute("INSERT INTO projects (id,slug,name,archived_at) VALUES ('p-old','old','Old','2026-01-01')")
        for name, tasks in (("no Task", []), ("a Task without a project", [of_shop, without]),
                            ("a Task that is gone", [of_shop, "gone"]), ("a Task of an archived project", [archived])):
            with self.subTest(name):
                self.connection.execute("DELETE FROM sessions")
                self.connection.execute("INSERT INTO sessions VALUES (?,?)", (AGENT, json.dumps(tasks)))
                projection = self.prepared()
                self.assertIn(complete, projection.files["AGENTS.md"].decode())
                self.assertNotIn("PROJECTS.md", projection.files)
                self.assertEqual(projection.metadata["described_projects"], [])

    def test_the_work_loop_for_ordubashy_leaves_out_what_is_addressed_to_the_other_agents(self):
        self.real_work_loop()
        self.coordinator = AGENT
        his = self.agents(role="ordubashy")
        self.assertNotIn("other than Ordubashy", his.split("# Work loop")[1])
        self.coordinator = str(uuid4())
        worker = self.agents(role="worker")
        self.assertIn("For agents other than Ordubashy", worker.split("# Work loop")[1])
        self.assertIn("agent_work_update", worker.split("# Work loop")[1])
        self.assertNotIn("agent_work_update", his.split("# Work loop")[1])

    def test_a_retired_role_skill_is_not_listed_as_a_skill_an_owner_added(self):
        for root in policy.SKILL_ROOTS.values():
            path = self.workspace / root / "role"
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text("---\nname: role\ndescription: Start or resume work.\n---\nOld body\n")
        self.data["workspace"] = str(self.workspace)
        agents = self.agents()
        self.assertNotIn("read role.", agents)

    def test_both_clients_are_named_where_a_client_command_is_meant(self):
        agents = self.agents()
        self.assertIn("Your work loop is the last section of this file and applies from the start of every conversation.", agents)
        self.assertNotIn("/role", agents)
        self.assertNotIn("$role", agents)
        for gone in ("startup-instructions", "startup-context", "startup-skills", "kept current by the session hook"):
            self.assertNotIn(gone, agents)

    def test_agents_md_carries_neither_the_first_conversation_line_nor_the_get_set_up_skill(self):
        self.resolver.management = SimpleNamespace(first_conversation=lambda principal: "  " + FIRST + "  ")
        agents = self.agents()
        self.assertNotIn(FIRST, agents)
        self.assertNotIn("BODY of qorqut-role-get-set-up", agents)
        self.assertNotIn("read qorqut-role-get-set-up.", agents)
        # The same once the owner has written to him.
        self.resolver.management = SimpleNamespace(first_conversation=lambda principal: "")
        later = self.agents()
        self.assertNotIn(FIRST, later)
        self.assertNotIn("BODY of qorqut-role-get-set-up", later)
        self.assertNotIn("read qorqut-role-get-set-up.", later)

    def test_a_skill_an_owner_added_by_hand_is_not_listed_in_the_file(self):
        folder = self.workspace / ".claude/skills" / "my-own"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("---\nname: my-own\ndescription: Mine.\nread_for: Filing my receipts\n---\nBody\n")
        agents = self.agents()
        self.assertNotIn("my-own", agents)
        self.assertNotIn("Filing my receipts", agents)

    def test_the_inbox_note_and_the_briefing_pointer_are_part_of_the_context(self):
        self.resolver.start_briefing = lambda principal, data: {"rendered": "## Startup inventory\nOpen work.", "compact": True}
        self.data["tools"] = [{"canonical_operation": "inbox_list", "available": True, "exposed_aliases": []}]
        pointer = self.instructions.render("startup-briefing-pointer").strip()
        agents = self.agents()
        self.assertEqual(agents.count(NOTE), 1)
        order = [agents.index(part) for part in (RULES, NOTE, FACTS, pointer, "# Always-loaded skills")]
        self.assertEqual(order, sorted(order))
        # The live briefing is not in the file: it reaches the agent in the opening message and through its tools.
        self.assertNotIn("## Startup inventory\nOpen work.", agents)
        self.data["tools"] = []
        without_note = self.agents()
        self.assertNotIn(NOTE, without_note)
        self.assertIn(pointer, without_note)

    def test_the_briefing_pointer_is_indexed_and_declared_as_a_runtime_instruction(self):
        index = json.loads((INSTRUCTIONS / 'index.json').read_text())
        manifest = json.loads((INSTRUCTIONS / 'agentic.yaml').read_text())
        indexed = [entry for entry in index['entries'] if entry['id'] == 'startup-briefing-pointer']
        declared = [entry for entry in manifest['entries'] if entry['id'] == 'startup-briefing-pointer']
        self.assertEqual(len(indexed), 1)
        self.assertEqual(len(declared), 1)
        self.assertEqual(indexed[0]['path'], declared[0]['path'])
        body = (INSTRUCTIONS / indexed[0]['path']).read_text()
        self.assertEqual(self.instructions.render('startup-briefing-pointer'), body)
        from qorqut_agentic.behavior.seeds import runtime_defaults
        self.assertEqual(runtime_defaults().render('startup-briefing-pointer'), body)

    def test_preparation_never_asks_for_the_briefing(self):
        calls = []

        def start_briefing(principal, data):
            calls.append((principal, data))
            raise DomainError("context_unavailable", "Working context is unavailable")
        self.resolver.start_briefing = start_briefing
        self.assertEqual(self.agents().count(FACTS), 1)
        self.assertEqual(calls, [])

    def test_preparing_again_refreshes_the_context_in_agents_md(self):
        first = self.agents()
        self.assertIn(FACTS, first)
        newer = "# Qorqut Configuration c2\n## Identity And Assignment\nYou now work on something else."
        second = self.agents(mandatory_context={"rendered": "", "instructions": RULES, "context": newer})
        self.assertIn(newer, second)
        self.assertNotIn("You are the test agent.", second)

    def test_an_agents_md_over_what_codex_reads_is_refused_in_plain_words(self):
        with mock.patch("qorqut.managed_runtime.clients.CODEX_PROJECT_DOC_MAX_BYTES", 1000):
            with self.assertRaises(DomainError) as caught:
                self.agents()
        self.assertEqual(caught.exception.code, "preparation_error")
        self.assertIn("AGENTS.md would be", caught.exception.message)
        self.assertIn("more than the 1,000 bytes Codex reads from it", caught.exception.message)
        self.assertGreater(caught.exception.details["bytes"], 1000)
        self.assertEqual(caught.exception.details["limit"], 1000)

    def test_the_projection_keeps_agents_md_for_both_clients_and_notices_a_changed_copy(self):
        self.assertIsNone(preparation.file_runtime("AGENTS.md"))
        self.assertEqual(preparation.file_runtime("CLAUDE.md"), "claude-code")
        self.assertEqual(preparation.file_runtime(".qorqut/codex-hook"), "codex")
        agents = self.agents().encode()
        projection = {"files": {"AGENTS.md": content_hash(agents)}}
        (self.workspace / "AGENTS.md").write_bytes(agents)
        for runtime in ("claude-code", "codex"):
            self.assertEqual(preparation.inspect_projection(self.workspace, projection, runtime=runtime), [])
        (self.workspace / "AGENTS.md").write_bytes(agents + b"\nEdited.")
        for runtime in ("claude-code", "codex"):
            self.assertEqual(preparation.inspect_projection(self.workspace, projection, runtime=runtime), ["AGENTS.md"])


if __name__ == "__main__":
    unittest.main()
