"""The update's agents step for a role the owner changed (``qorqut.migration.role_adoption``).

The instances are made from this checkout's last commit (``instance_template``). A newer release is the same export with a
changed ``role.yaml``, and the step is the command itself (``qorqut.migration.package_adoption``), run on a stopped instance.
"""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

import yaml

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id

from qorqut.migration import package_adoption, role_adoption, role_carry
from qorqut.service.instance_arguments import add_instance_arguments, instance_arguments
from test_extension_runtime import REPOSITORY, _commit, remove_tree

ROLES = "qorqut-agentic/src/qorqut_agentic/resources/defaults/roles/imported-roles/native/roles"
GONE = {"id": "old-habit", "path": "operations/imported-role-skills/native/skills/old-habit/SKILL.md"}


def sql(paths, statement, parameters=()):
    with closing(sqlite3.connect(paths.database)) as connection, connection:
        connection.create_function("inbox_actor", 0, lambda: None)   # the triggers of the store call it
        return connection.execute(statement, parameters).fetchall()


def pinned(paths, role_id):
    """``(pin, role.yaml, source)`` of the role the active agent with ``role_id`` holds."""
    pin = next(pin for value, in sql(paths, "SELECT profile_json FROM agent_profiles WHERE status='active'")
               if (pin := json.loads(value)["role"])["id"] == role_id)
    (folder, metadata), = sql(paths, "SELECT stored_path, metadata_json FROM artifacts WHERE kind='role' AND artifact_id=? AND "
                                     "version=? AND digest=?", (role_id, pin["version"], pin["digest"]))
    metadata = json.loads(metadata)
    return pin, yaml.safe_load((Path(folder) / metadata["manifest_path"]).read_text()), metadata["source_id"]


@contextmanager
def opened(paths, workspace):
    """``(runtime, the owner's context)`` of a stopped instance."""
    from qorqut.bootstrap.initialize import owner_context
    from qorqut.composition.assembly import host_assembly, open_database
    from qorqut.composition.extension_tables import recorded
    from qorqut.extensions import installed_selection
    from qorqut.service.changes import ChangeFeed
    from qorqut.service.runtime import build_runtime
    (owner,), = sql(paths, "SELECT owner_principal_id FROM installation WHERE id='service'")
    selection = installed_selection()
    database = open_database(paths, host_assembly(ChangeFeed(), selection, tables=recorded(paths.database)))
    runtime = None
    try:
        runtime = build_runtime(workspace, paths=paths, database=database, extensions=selection, extension_code=True)
        with runtime.owned_preparation():
            yield runtime, owner_context(owner)
    finally:
        if runtime is not None:
            runtime.domains.shared_context.close()
        database.close()


def owner_publishes(paths, workspace, role_id, version, *, rules=None, gone_skill=False, named=None):
    """The owner's own version of the role that the agent holds: published, and pinned in the agent's profile. A skill that
    the installation does not have is one of an earlier release."""
    pin, role, _ = pinned(paths, role_id)
    with opened(paths, workspace) as (runtime, owner):
        package = runtime.catalog.get("role", pin)
        files = dict(package.files)
        role.update(id=named or role_id, version=version)
        role["default_tool_policy"] = {**role["default_tool_policy"], **(rules or {})}
        if gone_skill:
            role["skills"] = [*role["skills"], GONE]
            files[GONE["path"]] = b"---\nname: qorqut-role-old-habit\ndescription: A habit of an earlier release.\n---\n\nOld.\n"
        files[package.manifest_path] = yaml.safe_dump(role, sort_keys=False).encode()
        with role_adoption.folder(files) as root:
            runtime.publisher.sources["owner-edit"] = ("role", root, package.manifest_path)
            result = runtime.application.invoke(owner, "roles_publish", {"source_id": "owner-edit"},
                                                InvocationOptions(idempotency_key=new_id()))
    if result.status != "ok":
        raise AssertionError(result.error)
    sql(paths, "UPDATE agent_profiles SET profile_json=json_set(profile_json, '$.role', json(?)) "
               "WHERE status='active' AND json_extract(profile_json, '$.role.id')=?", (json.dumps(dict(result.data["artifact"])), role_id))


class RoleAdoptionTest(unittest.TestCase):
    def setUp(self):
        commit = _commit()
        if commit is None:
            self.skipTest("needs a Git checkout of the repository")
        from instance_template import seeded_instance
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(remove_tree, root)
        self.export = root / "export"
        self.paths, _ = seeded_instance(
            root / "instance", self.export, repository=REPOSITORY, commit=commit,
            removed=("openrouter", "slack", "whatsapp", "imessage", "google", "mail", "fastmail", "telegram"))
        self.shipped = list(role_carry.shipped_roles())
        # Versions count from the shipped Ordubashy role, so a later release of it does not change what is tested.
        major, minor, last = map(int, yaml.safe_load((self.export / ROLES / "ordubashy/role.yaml").read_text())["version"].split("."))
        self.v = lambda ahead, patch: f"{major}.{minor + ahead}.{patch if ahead else last + patch}"
        patched = mock.patch.object(role_carry, "shipped_roles", lambda: tuple(self.shipped))
        patched.start()
        self.addCleanup(patched.stop)

    def release(self, version, **rules):
        """A newer release: Ordubashy's role with another number and other rules, on the list of shipped roles."""
        path = self.export / ROLES / "ordubashy/role.yaml"
        role = yaml.safe_load(path.read_text())
        role["version"] = version
        role["default_tool_policy"].update(rules)
        path.write_text(yaml.safe_dump(role, sort_keys=False))
        self.shipped.append({"id": "ordubashy", "version": version, "sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()})

    def step(self):
        parser = argparse.ArgumentParser()
        add_instance_arguments(parser)
        options = parser.parse_args(instance_arguments(self.paths))
        options.command, options.workspace, options.extensions_config = "apply", self.export, None
        result = package_adoption.run(options)
        self.assertEqual(result["plan"]["conflicts"], [])
        return result["done"]

    def owner_publishes(self, version, **options):
        owner_publishes(self.paths, self.export, "ordubashy", version, **options)

    def helper(self):
        """A session-role agent of the owner, created through the internal path (there is no create operation)."""
        from qorqut.agents.internal_create import ensure_agent
        ref, = sql(self.paths, "SELECT artifact_id, version, digest FROM artifacts WHERE kind='role' AND artifact_id='session'")
        with opened(self.paths, self.export) as (runtime, owner):
            ensure_agent(runtime, name="helper", display_name="Helper", role=dict(zip(("id", "version", "digest"), ref)),
                         plugins=[], assignment_brief="Help the owner.",
                         scope={"kind": "ecosystem", "global_capabilities": ["read_global_context"]})

    def summary(self, done):
        return {item["name"]: item["summary"] for item in done["profiles"]}

    def test_a_rule_for_a_tool_that_is_gone_or_renamed_does_not_stop_the_step(self):
        with mock.patch("qorqut.catalog.packages.validate_policy", lambda *_: None):   # an earlier release had both tools
            self.owner_publishes("2.0.0", rules={"tasks_comment": "deny", "an_old_tool": "allow", "gmail_messages_search": "allow"})
        self.release(self.v(1, 0))
        self.assertIn("could not be kept: tools an_old_tool, google_gmail_messages_search", self.summary(self.step())["ordubashy"])
        pin, role, _ = pinned(self.paths, "ordubashy")
        self.assertEqual((pin["version"], role["default_tool_policy"]["tasks_comment"]), ("2.0.1", "deny"))
        self.assertNotIn("an_old_tool", role["default_tool_policy"])

    def test_an_owners_change_stays_the_rest_follows_and_a_gone_skill_goes(self):
        self.owner_publishes("2.0.0", rules={"tasks_comment": "deny"}, gone_skill=True)
        with opened(self.paths, self.export) as (runtime, _):
            problems = {name: problem for name, _, problem in role_adoption.builds(runtime).values() if problem}
        self.assertEqual(list(problems), ["ordubashy"], "the agent cannot be started with a skill that is gone")
        self.release(self.v(1, 0), journal_entry_archive="deny")
        done = self.step()
        # The release also publishes the new role `session`; the test is about the role the owner changed.
        self.assertEqual([item for item in done["published"] if item != "role session@1.0.0"],
                         [f"role ordubashy@{self.v(1, 0)}", "role ordubashy@2.0.1"])
        self.assertEqual(self.summary(done), {"ordubashy": [
            f"role ordubashy 2.0.0 -> 2.0.1, release {self.v(1, 0)} with the owner's changes", "kept: tools tasks_comment",
            "could not be kept: skills old-habit"]})
        self.assertNotIn("named", done)
        pin, role, source = pinned(self.paths, "ordubashy")
        self.assertEqual((pin["version"], source), ("2.0.1", f"carried-from-{self.v(1, 0).replace('.', '-')}"))
        self.assertEqual((role["default_tool_policy"]["tasks_comment"], role["default_tool_policy"]["journal_entry_archive"]),
                         ("deny", "deny"))
        self.assertNotIn(GONE, role["skills"])
        self.assertEqual(self.step(), {"published": [], "profiles": [], "watcher": None})
        self.assertEqual(pinned(self.paths, "ordubashy")[0], pin)

    def test_a_second_change_and_a_second_update_keep_both_changes(self):
        self.owner_publishes(self.v(0, 1), rules={"learnings_extract": "allow"})
        self.release(self.v(1, 0))
        self.step()
        self.assertEqual(pinned(self.paths, "ordubashy")[0]["version"], self.v(1, 1))
        self.owner_publishes(self.v(1, 2), rules={"project_archive": "allow"})
        self.release(self.v(2, 0), journal_entry_archive="deny")
        self.assertEqual(self.summary(self.step()), {"ordubashy": [
            f"role ordubashy {self.v(1, 2)} -> {self.v(2, 1)}, release {self.v(2, 0)} with the owner's changes",
            "kept: tools learnings_extract, project_archive"]})
        rules = pinned(self.paths, "ordubashy")[1]["default_tool_policy"]
        self.assertEqual([rules[name] for name in ("learnings_extract", "project_archive", "journal_entry_archive")],
                         ["allow", "allow", "deny"])

    def test_the_stricter_rule_counts_when_the_old_role_is_not_known(self):
        self.owner_publishes(self.v(0, 1), rules={"shared_instructions_update": "allow", "tasks_comment": "deny"})
        self.shipped[:] = [row for row in self.shipped if row["id"] != "ordubashy"]
        self.release(self.v(1, 0), journal_entry_archive="deny")
        summary = self.summary(self.step())["ordubashy"]
        self.assertIn("the shipped version this role came from is not known, so the stricter rule counts for each tool", summary)
        self.assertIn("could not be kept: tools journal_entry_archive, shared_instructions_update", summary)
        rules = pinned(self.paths, "ordubashy")[1]["default_tool_policy"]
        self.assertEqual([rules[name] for name in ("shared_instructions_update", "tasks_comment", "journal_entry_archive")],
                         ["signoff", "deny", "deny"])

    def test_two_own_versions_keep_both_changes_also_under_the_number_of_the_release(self):
        self.owner_publishes(self.v(0, 1), rules={"learnings_extract": "allow"})
        self.owner_publishes(self.v(1, 0), rules={"tasks_comment": "deny"})
        self.release(self.v(1, 0), journal_entry_archive="deny")
        done = self.step()
        self.assertEqual([item for item in done["published"] if item != "role session@1.0.0"],
                         [f"role ordubashy@{self.v(1, 1)}"])
        rules = pinned(self.paths, "ordubashy")[1]["default_tool_policy"]
        self.assertEqual([rules[name] for name in ("learnings_extract", "tasks_comment", "journal_entry_archive")],
                         ["allow", "deny", "deny"])
        self.assertEqual(self.step()["published"], [])

    def test_an_agent_that_its_role_stops_fails_the_step_with_its_name(self):
        self.helper()
        owner_publishes(self.paths, self.export, "session", "1.0.0", gone_skill=True, named="old-helper")
        with self.assertRaises(DomainError) as refused:
            self.step()
        self.assertEqual(refused.exception.code, "agent_unusable")
        self.assertIn("The agent helper cannot be started with this release: ", str(refused.exception))

    def test_the_sentence_about_ordubashy_quotes_nothing_private(self):
        start = "The update was stopped, because Ordubashy cannot be started with this release: "
        for error, shown in (
                (DomainError("invalid_profile", "'my private text' is too long"),
                 "the check of its profile and instructions failed (invalid_profile)."),
                (DomainError("invalid_plugin_config", "email-management: address: 'my private text' is not valid"),
                 "the settings of its plugin email-management are not valid for this release."),
                (DomainError("invalid_artifact", "Unknown canonical operation: an_old_tool"),
                 "Unknown canonical operation: an_old_tool (invalid_artifact)."),
                (ValueError("my private text"), "the installed instructions do not match this release.")):
            with self.subTest(str(error)):
                refusal = role_adoption.stopped(error)
                self.assertEqual(refusal.message, start + shown)
                self.assertIn(str(error), refusal.details["reason"])

    def test_an_agent_that_something_else_stopped_is_only_named_and_stays_as_it_was(self):
        self.helper()
        owner_publishes(self.paths, self.export, "session", "2.0.0", rules={"tasks_comment": "deny"})
        sql(self.paths, "UPDATE agent_profiles SET profile_json=json_set(profile_json, '$.plugins', json(?)) "
                        "WHERE json_extract(profile_json, '$.role.id')='session'",
            (json.dumps([{"id": "gone-plugin", "version": "1.0.0", "digest": "sha256:" + "0" * 64, "config": {}}]),))
        path = self.export / ROLES / "session/role.yaml"
        path.write_text(path.read_text().replace("\nversion: 1.", "\nversion: 11."))
        named, = self.step()["named"]
        self.assertEqual(named, "The agent helper cannot be started with this release: its plugin gone-plugin is not published any "
                                "more. Its role was not updated. The next update tries again.")
        self.assertEqual(pinned(self.paths, "session")[0]["version"], "2.0.0")


if __name__ == "__main__":
    unittest.main()
