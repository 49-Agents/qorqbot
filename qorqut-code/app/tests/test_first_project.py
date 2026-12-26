"""The first project of an installation.

The owner asks Ordubashy for a project, so a new installation gives him ``coordinate_projects``. The update's agents step
gives it to an installation that never had a project; one that has or had a project keeps its restrictions. The instances are
made from this checkout's last commit (``instance_template``), and the step is the command itself
(``qorqut.migration.package_adoption``), run on a stopped instance."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import InvocationOptions, new_id

from qorqut.migration import package_adoption
from qorqut.service.instance_arguments import add_instance_arguments, instance_arguments
from test_extension_runtime import REPOSITORY, _commit, remove_tree, stop_runtime

RIGHT = "coordinate_projects"
STAMP = "2026-12-01T10:00:00.000000Z"


class FirstProjectTest(unittest.TestCase):
    def setUp(self):
        commit = _commit()
        if commit is None:
            self.skipTest("needs a Git checkout of the repository")
        from instance_template import seeded_instance
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(remove_tree, root)
        self.export = root / "export"
        self.paths, self.created = seeded_instance(
            root / "instance", self.export, repository=REPOSITORY, commit=commit,
            removed=("openrouter", "slack", "whatsapp", "imessage", "google", "mail", "fastmail", "telegram"))

    def sql(self, statement, parameters=()):
        with closing(sqlite3.connect(self.paths.database)) as connection, connection:
            connection.create_function("inbox_actor", 0, lambda: None)   # the triggers of the store call it
            return connection.execute(statement, parameters).fetchall()

    def profiles(self):
        """The stored profile of each active agent, by its role."""
        found = [json.loads(value) for value, in self.sql("SELECT profile_json FROM agent_profiles WHERE status='active'")]
        return {profile["role"]["id"]: profile for profile in found}

    def rights(self, role="ordubashy"):
        return sorted(self.profiles()[role]["scope"]["global_capabilities"])

    def give(self, *rights):
        """Ordubashy's rights as an earlier version stored them."""
        profile = self.profiles()["ordubashy"]
        profile["scope"]["global_capabilities"] = list(rights)
        self.sql("UPDATE agent_profiles SET profile_json=? WHERE json_extract(profile_json, '$.role.id')='ordubashy'",
                 (json.dumps(profile),))

    def project(self, archived=None):
        self.sql("INSERT INTO projects(id, slug, name, workspace, created_at, updated_at, archived_at) VALUES(?,?,?,?,?,?,?)",
                 (new_id(), "first", "First", "first", STAMP, STAMP, archived))

    def step(self):
        """The update's agents step. Returns what it did to the stored profiles."""
        parser = argparse.ArgumentParser()
        add_instance_arguments(parser)
        options = parser.parse_args(instance_arguments(self.paths))
        options.command, options.workspace, options.extensions_config = "apply", self.export, None
        return package_adoption.run(options)["done"]["profiles"]

    def test_ordubashy_creates_the_first_project_of_a_new_installation(self):
        from qorqut.service.runtime import build_runtime
        self.assertEqual([role for role, profile in self.profiles().items()
                          if RIGHT in profile["scope"].get("global_capabilities", ())], ["ordubashy"])
        runtime = build_runtime(self.export, paths=self.paths, make_tables=True)
        self.addCleanup(stop_runtime, runtime)
        runtime.start()
        with runtime.database.read() as uow:
            identity = uow.repository("installation").get("service")["management_coordinator_id"]
            context = runtime.application.policy.context_for(identity, project_id=None, review_project_id=None, uow=uow)
        result = runtime.application.invoke(context, "project_create", {"name": "First project"},
                                            InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(result.status, "ok", result.error)
        self.assertEqual(self.sql("SELECT name FROM projects"), [("First project",)])

    def test_the_update_gives_the_right_where_there_never_was_a_project(self):
        self.give("read_global_context", "manage_ecosystem_agents")
        before = self.profiles()
        done = self.step()
        self.assertEqual([(item["name"], item["summary"]) for item in done],
                         [("ordubashy", ["capability coordinate_projects granted"])])
        self.assertEqual(self.rights(), sorted(["read_global_context", "manage_ecosystem_agents", RIGHT]))
        after = self.profiles()
        before["ordubashy"]["scope"]["global_capabilities"] = after["ordubashy"]["scope"]["global_capabilities"]
        self.assertEqual({role: (profile["scope"], profile["role"], profile["plugins"]) for role, profile in after.items()},
                         {role: (profile["scope"], profile["role"], profile["plugins"]) for role, profile in before.items()})
        self.assertEqual(self.step(), [])
        self.assertEqual(self.profiles(), after)

    def test_the_update_changes_nothing_where_there_is_or_was_a_project(self):
        self.give("read_global_context", "manage_ecosystem_agents")
        before = self.profiles()
        for archived in (STAMP, None):
            with self.subTest(archived=archived):
                self.sql("DELETE FROM projects")
                self.project(archived)
                self.assertEqual(self.step(), [])
                self.assertEqual(self.profiles(), before)

    def test_the_retired_right_goes_and_the_new_one_comes_in_one_update(self):
        self.give("read_global_context", "manage_delegated_assignments")
        done = self.step()
        self.assertEqual([item["summary"] for item in done], [["capability manage_delegated_assignments removed",
                                                               "capability coordinate_projects granted"]])
        self.assertEqual(self.rights(), sorted(["read_global_context", RIGHT]))


if __name__ == "__main__":
    unittest.main()
