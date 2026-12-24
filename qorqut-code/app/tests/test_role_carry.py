"""The shipped-role list: every ``role.yaml`` the release ships, and the file is packed with the product.

The update keeps what the owner changed in a role. It tells a role the release shipped from one the owner changed by
the SHA-256 of ``role.yaml`` on this list, so a role.yaml missing from it would be taken for the owner's own version.
The list is written by two commands, run from the repository root and committed together with any role change:

    python3 qorqut-code/tools/shipped_roles.py --write
    python3 qorqut-code/tools/shipped_roles.py            # the same list, printed
"""
import hashlib
import json
from pathlib import Path
import tomllib
import unittest

import yaml

from qorqut.composition.catalog import builtin_registry
from qorqut.migration import role_carry

REPOSITORY = Path(__file__).resolve().parents[3]
APP = Path(__file__).resolve().parents[1]
LIST = APP / "qorqut" / "migration" / "shipped_roles.json"
NATIVE_ROLES = REPOSITORY / "qorqut-agentic/src/qorqut_agentic/resources/defaults/roles/imported-roles/native/roles"
WRITE_COMMAND = "python3 qorqut-code/tools/shipped_roles.py --write"


def listed_roles():
    return json.loads(LIST.read_text())["roles"]


class ShippedRoleListTest(unittest.TestCase):
    def test_the_list_holds_every_role_yaml_of_the_current_native_role_folder(self):
        listed = {(role["id"], role["version"], role["sha256"]) for role in listed_roles()}
        missing = []
        for path in sorted(NATIVE_ROLES.glob("*/role.yaml")):
            data = path.read_bytes()
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
            role = yaml.safe_load(data.decode("utf-8"))
            if (role["id"], role["version"], digest) not in listed:
                missing.append(f"{path.relative_to(REPOSITORY)}: {role['id']} {role['version']} ({digest})")
        self.assertFalse(missing, "The shipped-role list is missing role.yaml files of the current native role folder: "
                         + ", ".join(missing) + f". Add them with `{WRITE_COMMAND}`, then commit "
                         "qorqut-code/app/qorqut/migration/shipped_roles.json.")

    def test_every_listed_role_names_its_own_id_and_version(self):
        for role in listed_roles():
            self.assertRegex(role["version"], r"\A(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z")
            self.assertRegex(role["sha256"], r"\Asha256:[0-9a-f]{64}\Z")
            self.assertTrue(role["id"])

    def test_the_list_is_installed_with_the_product(self):
        declared = tomllib.loads((APP / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]
        self.assertIn("shipped_roles.json", declared.get("qorqut.migration", []),
                      "qorqut/migration/shipped_roles.json is not in [tool.setuptools.package-data] of "
                      "qorqut-code/app/pyproject.toml, so an installed release would not carry it.")


def role(role_id="ordubashy", version="1.0.0", policy=None, skills=(), connections=()):
    """A parsed role.yaml, with only the fields the comparison reads."""
    return {"schema_version": 1, "id": role_id, "version": version, "scope_kinds": ["ecosystem"],
            "brief": f"roles/imported-roles/native/roles/{role_id}/BRIEF.md", "scope_brief": "ecosystem-agent",
            "skills": list(skills), "default_tool_policy": dict(policy or {}),
            "external_connections": list(connections)}


def skill(skill_id):
    return {"id": skill_id, "path": f"operations/imported-role-skills/native/skills/{skill_id}/SKILL.md"}


class RenamedTest(unittest.TestCase):
    def test_old_tool_names_come_to_the_new_ones_and_gone_ones_are_named(self):
        self.assertEqual(role_carry.renamed({"gmail_messages_search": "allow", "tasks_get": "deny"}),
                         {"google_gmail_messages_search": "allow", "tasks_get": "deny"})
        registry = builtin_registry()
        self.assertEqual(role_carry.gone_tools(role(policy={"gmail_send": "deny", "tasks_get": "allow"}), registry),
                         ("google_gmail_send",))
        self.assertEqual(role_carry.gone_skills(role(skills=[skill("reminders")]), ("other/SKILL.md",)), ("reminders",))
        self.assertEqual(role_carry.gone_connections(role(connections=["github"]), ()), ("github",))


class CarriedRoleTest(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()

    def test_a_known_old_role_keeps_the_owners_change_and_lets_the_rest_follow(self):
        old = role(version="1.0.0", policy={"tasks_get": "allow", "notes_get": "allow", "reminders_list": "allow"},
                   skills=[skill("reminders"), skill("environment")])
        owner = role(version="1.0.5", policy={"tasks_get": "deny", "notes_get": "allow", "reminders_list": "allow"},
                     skills=[skill("reminders"), skill("environment"), skill("owner-journal")])
        ours = role(version="1.2.0", policy={"tasks_get": "allow", "notes_get": "signoff", "reminders_list": "allow"},
                    skills=[skill("reminders"), skill("environment")])
        result = role_carry.carried_role(old, owner, ours, self.registry,
                                         available_skills=[s["path"] for s in owner["skills"]])
        carried = result["role"]
        self.assertEqual(carried["version"], "1.2.1")
        self.assertEqual(carried["default_tool_policy"]["tasks_get"], "deny")     # the owner's change stays
        self.assertEqual(carried["default_tool_policy"]["notes_get"], "signoff")  # not changed: ours
        self.assertIn("tasks_get", result["replaced"]["tools"])
        self.assertEqual([s["id"] for s in carried["skills"]], ["reminders", "environment", "owner-journal"])
        self.assertIn("owner-journal", result["replaced"]["skills"])

    def test_a_gone_tool_rule_is_named_only_when_the_owner_changed_it(self):
        old = role(version="1.0.0", policy={"gmail_send": "allow", "tasks_get": "allow"})
        owner = role(version="1.0.5", policy={"gmail_send": "allow", "workspace_get": "allow",
                                              "tasks_outcome_decide": "deny", "tasks_get": "allow"})
        ours = role(version="1.2.0", policy={"tasks_get": "allow"})
        result = role_carry.carried_role(old, owner, ours, self.registry)
        rules = result["role"]["default_tool_policy"]
        self.assertNotIn("google_gmail_send", result["left_out"]["tools"])   # not the owner's change
        self.assertIn("workspace_get", result["left_out"]["tools"])          # the owner's new rule is gone
        self.assertEqual(rules["tasks_outcome_decide"], "deny")              # an owner-only deny is kept
        self.assertIn("tasks_outcome_decide", result["replaced"]["tools"])
        self.assertNotIn("tasks_outcome_decide", result["left_out"]["tools"])
        self.assertEqual(rules["tasks_get"], "allow")

    def test_our_new_deny_stays_for_a_tool_that_is_not_installed(self):
        old = role(version="1.0.0", policy={"tasks_get": "allow", "old_two": "deny"})
        owner = role(version="1.0.5", policy={"tasks_get": "deny", "old_three": "allow"})
        ours = role(version="1.2.0", policy={"tasks_get": "allow", "old_one": "deny", "old_two": "deny", "old_three": "deny"})
        result = role_carry.carried_role(old, owner, ours, self.registry)
        rules = result["role"]["default_tool_policy"]
        self.assertEqual((rules["old_one"], rules["old_three"]), ("deny", "deny"))
        self.assertNotIn("old_two", rules)                                   # the owner removed the rule
        self.assertEqual(result["left_out"]["tools"], ["old_three"])

    def test_without_a_known_old_role_the_stricter_rule_counts(self):
        owner = role(version="1.0.5",
                     policy={"notes_get": "allow", "tasks_update": "signoff", "projects_get": "deny",
                             "gmail_send": "allow"},
                     skills=[skill("reminders"), skill("owner-journal")], connections=["github", "slack"])
        ours = role(version="1.2.0", policy={"notes_get": "deny", "tasks_get": "allow"},
                    skills=[skill("reminders"), skill("environment")], connections=["github", "calendar"])
        available_skills = [s["path"] for s in owner["skills"]]
        result = role_carry.carried_role(None, owner, ours, self.registry, available_skills=available_skills,
                                         available_connections=["github", "slack"])
        rules = result["role"]["default_tool_policy"]
        self.assertEqual(rules["notes_get"], "deny")          # the owner's looser rule is not kept
        self.assertIn("notes_get", result["left_out"]["tools"])
        self.assertEqual(rules["tasks_update"], "signoff")    # the owner's stricter rule is kept
        self.assertEqual(rules["projects_get"], "deny")       # a deny outlives the tool
        self.assertNotIn("google_gmail_send", rules)          # an allow for a gone tool is left out
        self.assertIn("google_gmail_send", result["left_out"]["tools"])
        self.assertEqual(rules["tasks_get"], "allow")
        self.assertEqual([s["id"] for s in result["role"]["skills"]], ["reminders"])
        self.assertIn("owner-journal", result["left_out"]["skills"])
        self.assertEqual(result["role"]["external_connections"], ["github"])
        self.assertIn("slack", result["left_out"]["connections"])

    def test_the_owners_looser_rule_and_our_looser_rule_both_stand(self):
        old = role(version="1.0.0", policy={"notes_get": "deny", "tasks_get": "deny"})
        owner = role(version="1.0.5", policy={"notes_get": "allow", "tasks_get": "deny"})
        ours = role(version="1.2.0", policy={"notes_get": "signoff", "tasks_get": "allow"})
        result = role_carry.carried_role(old, owner, ours, self.registry)
        rules = result["role"]["default_tool_policy"]
        self.assertEqual(rules["notes_get"], "allow")         # the owner's change: a raise from deny to allow
        self.assertIn("notes_get", result["replaced"]["tools"])  # kept, so not left out
        self.assertEqual(rules["tasks_get"], "allow")         # not changed: our rule, now the looser one

    def test_a_tool_the_owner_did_not_change_follows_the_release_also_to_a_deny(self):
        # The learning-applier role 1.33.0 as it was shipped, with the rules the case needs; ours is the current one.
        old = role("learning-applier", "1.33.0", {"browser_turn": "allow", "notes_delete": "allow", "tasks_get": "allow"})
        owner = {**old, "version": "1.33.1", "default_tool_policy": {**old["default_tool_policy"], "tasks_get": "deny"}}
        ours = yaml.safe_load((NATIVE_ROLES / "learning-applier/role.yaml").read_text())
        for origin, kept in ((old, ["tasks_get"]), (None, [])):
            with self.subTest(known=origin is not None):
                result = role_carry.carried_role(origin, owner, ours, self.registry)
                rules = result["role"]["default_tool_policy"]
                self.assertEqual((rules["browser_turn"], rules["notes_delete"], rules["tasks_get"]), ("deny", "deny", "deny"))
                self.assertEqual(result["replaced"]["tools"], kept)

    def test_each_scope_is_compared_by_itself(self):
        # Ordubashy may write Global tables whatever his role says of a project's: only the own rule of the tool closes it there.
        both = role(policy={"tables_rows_write": "deny", "crm_entries_add": "deny"})
        new = role(policy={"tables_rows_write": "deny"})
        self.assertEqual(role_carry._gives(new, "crm_entries_add", self.registry), "deny")
        self.assertEqual(role_carry._gives(new, "crm_entries_add", self.registry, "global"), "allow")
        bounded, tightened = role_carry._bounded(new, both, both, self.registry)
        self.assertEqual((bounded["default_tool_policy"]["crm_entries_add"], tightened), ("deny", ["crm_entries_add"]))
        # A role that is refused Global tables keeps its project tables, also with the origin unknown.
        worker = role("global-worker", "1.0.5", {"tables_rows_write": "allow"})
        result = role_carry.carried_role(None, worker, {**worker, "version": "1.2.0"}, self.registry)
        self.assertEqual(role_carry._gives(worker, "tables_rows_write", self.registry, "global"), "deny")
        self.assertEqual(result["role"]["default_tool_policy"]["tables_rows_write"], "allow")
        self.assertEqual(result["left_out"]["tools"], [])

    def test_the_safety_check_writes_the_stricter_rule_where_the_role_gives_too_much(self):
        ours = role(version="1.2.0", policy={"tasks_update": "signoff", "notes_update": "deny"})
        owner = role(version="1.0.5", policy={"tasks_update": "deny", "notes_update": "signoff"})
        too_much = role(version="1.2.1", policy={"tasks_update": "allow", "notes_update": "allow"})
        bounded, tightened = role_carry._bounded(too_much, owner, ours, self.registry)
        self.assertEqual(bounded["default_tool_policy"]["tasks_update"], "deny")  # the stricter of ours and the owner's
        self.assertEqual(bounded["default_tool_policy"]["notes_update"], "deny")  # the stricter of ours and the owner's
        self.assertIn("tasks_update", tightened)
        self.assertIn("notes_update", tightened)
