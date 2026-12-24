"""The Watcher role (sections 1 and 5 of ``docs/WATCHER.md``): one supported global role, seeded read-only.

The role package is checked where the other three roles live, against the brief text the contract gives. The fresh
installation is the real ``qorqut.bootstrap.initialize.seed_instance`` over an export of this checkout's last commit
(``tools/export-unified.py``), as ``test_extension_runtime`` builds it, so the Watcher it leaves is the one an
installation gets. The offline release adoption step then creates the Watcher of an installation that has none, once.
Without a Git checkout the seeded half is skipped."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

import no_real_clients  # noqa: F401 - before every product import
import qorqut_agentic
from qorqut_operations.global_agents import REPEATABLE_GLOBAL_ROLES, SUPPORTED_GLOBAL_ROLES

from qorqut.agents.roles import WATCHER_ROLE, profile_role
from qorqut.bootstrap import codex_config
from qorqut.catalog.packages import load_package
from qorqut.composition.catalog import builtin_registry
from qorqut.managed_runtime import clients

REPOSITORY = Path(__file__).resolve().parents[3]
ROLE_SOURCE = Path(qorqut_agentic.__file__).resolve().parent / "resources/defaults"
MANIFEST = "roles/imported-roles/native/roles/watcher/role.yaml"
BRIEF = ROLE_SOURCE / "roles/imported-roles/native/roles/watcher/BRIEF.md"
CONTRACT = REPOSITORY / "qorqut-code/docs/WATCHER.md"
# What the fresh installation stores as the Watcher's assignment: the packaged line, not the role brief.
ASSIGNMENT = "Every 4 hours, find work that was dropped and tell Ordubashy. Read only."
ROLES_IN_THE_RELEASE = {"ordubashy", "session", "learning-applier", "watcher"}


class RolePackageTest(unittest.TestCase):
    def test_the_role_is_a_supported_singleton_release_role(self):
        self.assertIn(WATCHER_ROLE, SUPPORTED_GLOBAL_ROLES)
        self.assertNotIn(WATCHER_ROLE, REPEATABLE_GLOBAL_ROLES, "one active holder at most")
        manifest = yaml.safe_load((ROLE_SOURCE / MANIFEST).read_text(encoding="utf-8"))
        self.assertEqual((manifest["schema_version"], manifest["id"], manifest["version"]), (1, WATCHER_ROLE, "1.1.0"))
        self.assertEqual((manifest["scope_kinds"], manifest["scope_brief"]), (["ecosystem"], "ecosystem-agent"))
        self.assertEqual(manifest["skills"], [])
        self.assertEqual(manifest["default_tool_policy"], {}, "the role package decides no tool by itself")
        package = load_package(ROLE_SOURCE, MANIFEST, "role", builtin_registry())
        self.assertEqual((package.id, package.version, package.skills), (WATCHER_ROLE, "1.1.0", ()))

    def test_the_brief_is_the_contract_text(self):
        if not CONTRACT.is_file():
            self.skipTest("needs a checkout of the repository for the contract document")
        section = CONTRACT.read_text(encoding="utf-8").split("## 5.", 1)[1]
        self.assertEqual(section.split("```")[1].strip("\n"), BRIEF.read_text(encoding="utf-8").strip("\n"))

    def test_the_role_is_listed_where_the_other_three_are_listed(self):
        from qorqut.agentic.inventory import ROLE_IDS
        from qorqut.bootstrap.initialize import ROLES

        self.assertEqual(set(ROLE_IDS) - {"global-worker"}, ROLES_IN_THE_RELEASE)  # the retired role stays readable in older witnessed sources
        self.assertEqual(set(ROLES), ROLES_IN_THE_RELEASE)
        sources = json.loads((REPOSITORY / "qorqut-code/app/package-sources.json").read_text(encoding="utf-8"))
        self.assertEqual({name for name, entry in sources.items() if entry["kind"] == "role"}, ROLES_IN_THE_RELEASE)

    def test_the_assignment_is_the_packaged_line(self):
        from qorqut_agentic.behavior.seeds import runtime_text

        self.assertEqual(runtime_text("initial-watcher-assignment"), ASSIGNMENT)

    def test_each_client_starts_it_on_the_small_model_and_medium_effort(self):
        self.assertEqual(clients.role_defaults(clients.CLAUDE, WATCHER_ROLE), ("haiku", "medium"))
        self.assertEqual(codex_config.role_model_default(WATCHER_ROLE), (codex_config.LUNA_MODEL, "medium"))
        self.assertEqual(clients.role_defaults(clients.CODEX, WATCHER_ROLE), (None, None), "Codex's own table decides")


class SeededWatcherTest(unittest.TestCase):
    """A new instance seeded as ``qorqut.bootstrap.initialize`` seeds one, then the offline release adoption step."""

    @classmethod
    def setUpClass(cls):
        repository = REPOSITORY
        tool = repository / "qorqut-code/tools/export-unified.py"
        try:
            commit = subprocess.run(["git", "-C", str(repository), "rev-parse", "HEAD"],
                                    capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            commit = None
        if commit is None or not tool.is_file():
            raise unittest.SkipTest("needs a Git checkout of the repository")
        import test_extension_runtime as helper
        from instance_template import seeded_instance
        from qorqut.bootstrap.initialize import owner_context
        from qorqut.composition.assembly import host_assembly, open_database
        from qorqut.composition.extension_tables import recorded
        from qorqut.extensions import NO_EXTENSIONS
        from qorqut.service.changes import ChangeFeed
        from qorqut.service.runtime import build_runtime

        cls.helper = helper
        root = Path(tempfile.mkdtemp()).resolve()
        cls.addClassCleanup(helper.remove_tree, root)
        cls.export = root / "export"
        instance = root / "instance"
        cls.paths, cls.created = seeded_instance(instance, cls.export, repository=repository, commit=commit)
        cls.database = open_database(cls.paths, host_assembly(ChangeFeed(), NO_EXTENSIONS, tables=recorded(cls.paths.database)))
        cls.runtime = build_runtime(cls.export, paths=cls.paths, database=cls.database, extensions=NO_EXTENSIONS,
                                    extension_code=False)
        cls.context = owner_context(cls.created["owner_principal_id"])

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "runtime", None) is not None:
            cls.helper.stop_runtime(cls.runtime)
        if getattr(cls, "database", None) is not None:
            cls.database.close()

    def profile(self, agent_id):
        with self.runtime.database.read() as uow:
            row = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
        return json.loads(row["profile_json"])

    def set_status(self, agent_id, status):
        """An installation state, not an owner operation: a Watcher the previous release seeded, or one now retired."""
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET status=? WHERE agent_id=?", (status, agent_id))

    def test_a_fresh_installation_has_one_watcher_without_plugins_or_its_own_skills(self):
        watcher = self.created["agents"]["watcher"]
        self.assertEqual(profile_role({"profile_json": json.dumps(self.profile(watcher))}), WATCHER_ROLE)
        profile = self.profile(watcher)
        self.assertEqual((profile["name"], profile["display_name"], profile["status"]), ("watcher", "Watcher", "active"))
        self.assertEqual(profile["plugins"], [])
        self.assertEqual(profile["scope"], {"kind": "ecosystem", "global_capabilities": ["read_global_context"]})
        self.assertEqual(profile["assignment_brief"], ASSIGNMENT)
        self.assertEqual(profile["tool_policy"]["overrides"], {})
        # The Watcher follows Ordubashy's runtime at launch, like a global worker.
        self.assertEqual(profile["runtime"], self.profile(self.created["agents"]["ordubashy"])["runtime"])
        # The role package it pins holds no skills: the brief is all it reads.
        with self.runtime.database.read() as uow:
            published = self.runtime.resolver.catalog.get("role", profile["role"], connection=uow.connection)
        self.assertEqual((published.id, published.skills), (WATCHER_ROLE, ()))

    def test_a_fresh_install_has_the_three_global_agents_and_no_create_operation(self):
        from qorqut.bootstrap.initialize import AGENTS, AGENT_CAPABILITIES

        self.assertEqual(set(self.created["agents"]), {"ordubashy", "learning-applier", "watcher"})
        self.assertFalse(self.runtime.registry.known("agents_create"))
        for role, name, display_name, assignment in AGENTS:
            with self.subTest(role=role):
                identity = self.created["agents"][role]
                profile = self.profile(identity)
                self.assertEqual(profile["role"]["id"], role)
                self.assertEqual((profile["name"], profile["display_name"], profile["assignment_brief"]),
                                 (name, display_name, assignment))
                self.assertEqual(set(profile["scope"]["global_capabilities"]), set(AGENT_CAPABILITIES[role]))
                self.assertEqual(profile["status"], "active")
                self.assertTrue((self.paths.operations / "agents" / identity / "PLAN.md").is_file())

    def test_an_interrupted_create_is_completed_by_the_next_ensure_watcher(self):
        from qorqut.watcher.seed import ensure_watcher

        watcher = self.created["agents"]["watcher"]
        plan = self.paths.operations / "agents" / watcher / "PLAN.md"
        # The state a crash leaves between the profile transaction and the files: the profile row, no PLAN.md, no record.
        plan.unlink()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("DELETE FROM documents WHERE owning_agent_id=?", (watcher,))
        with self.runtime.owned_preparation():
            self.assertEqual(ensure_watcher(self.runtime, self.context, role_ref=self.profile(watcher)["role"]), watcher)
            self.assertEqual(ensure_watcher(self.runtime, self.context, role_ref=self.profile(watcher)["role"]), watcher)
        self.assertTrue(plan.is_file())
        with self.runtime.database.read() as uow:
            rows = uow.connection.execute("SELECT path FROM documents WHERE owning_agent_id=?", (watcher,)).fetchall()
        self.assertEqual([row["path"] for row in rows], [f"agents/{watcher}/PLAN.md"])

    def test_the_offline_adoption_step_creates_the_watcher_once_and_then_nothing(self):
        from qorqut.migration import package_adoption as adoption

        watcher = self.created["agents"]["watcher"]
        self.set_status(watcher, "inactive")              # the installation of a release that shipped no Watcher
        self.addCleanup(self.set_status, watcher, "active")
        with self.runtime.owned_preparation():
            wanted = adoption.plan(self.runtime, self.export, self.paths)
            self.assertEqual(wanted["watcher"], {"action": "create", "role": self.profile(watcher)["role"]})
            done = adoption.apply(self.runtime, self.context, wanted)
            self.assertEqual(done["watcher"]["action"], "created")
            created = done["watcher"]["agent_id"]
            self.assertNotEqual(created, watcher, "a retired Watcher is not revived")
            self.assertEqual(self.profile(created)["assignment_brief"], ASSIGNMENT)
            again = adoption.plan(self.runtime, self.export, self.paths)
            self.assertNotIn("watcher", again, "a second run has nothing to create")
            self.assertIsNone(adoption.apply(self.runtime, self.context, again)["watcher"])
        with self.runtime.database.read() as uow:
            holders = [row["agent_id"] for row in uow.connection.execute(
                "SELECT agent_id, profile_json FROM agent_profiles WHERE status='active'") if profile_role(row) == WATCHER_ROLE]
        self.assertEqual(holders, [created], "one Watcher was created, and no second one")
        self.addCleanup(self.set_status, created, "inactive")


if __name__ == "__main__":
    unittest.main()
