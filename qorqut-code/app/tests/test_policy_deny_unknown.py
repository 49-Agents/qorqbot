"""A role may deny a tool this installation does not have (an uninstalled extension's tool); it may not grant one."""
import unittest
from uuid import uuid4

from qorqut_operations.contracts import DomainError
from qorqut_operations.policy.rules import validate_modes
from qorqut.agents.models import AgentProfile
from qorqut.catalog import packages


class Descriptor:
    def __init__(self, name):
        self.name, self.supports_signoff, self.owner_only = name, True, False


class Registry:
    names = {"tasks_get"}

    def known(self, name):
        return name in self.names

    def canonical_name(self, name):
        return name

    def metadata(self, name):
        if name not in self.names:
            raise KeyError(name)
        return Descriptor(name)


class PolicyDenyUnknownTests(unittest.TestCase):
    def test_a_deny_for_an_absent_tool_is_accepted(self):
        validate_modes({"tasks_get": "allow", "paper_project_connect": "deny"}, Registry())
        packages.validate_policy({"tasks_get": "allow", "paper_project_connect": "deny"}, Registry())

    def test_granting_or_staging_an_absent_tool_is_still_refused(self):
        for mode in ("allow", "signoff"):
            with self.assertRaises(DomainError):
                validate_modes({"paper_project_connect": mode}, Registry())
            with self.assertRaises(DomainError):
                packages.validate_policy({"paper_project_connect": mode}, Registry())

    def test_an_unknown_mode_is_still_refused(self):
        with self.assertRaises(DomainError):
            validate_modes({"paper_project_connect": "maybe"}, Registry())
        with self.assertRaises(DomainError):
            packages.validate_policy({"paper_project_connect": "maybe"}, Registry())


class ProfileDenyTests(unittest.TestCase):
    def profile(self, overrides):
        return {"schema_version": 2, "agent_id": str(uuid4()), "profile_revision": 1, "name": "ordubashy",
                "display_name": "Ordubashy", "status": "active", "runtime": "claude-code",
                "role": {"id": "ordubashy", "version": "1.0.0", "digest": "sha256:" + "0" * 64},
                "scope": {"kind": "ecosystem", "global_capabilities": []}, "assignment_brief": "Brief.", "plugins": [],
                "tool_policy": {"overrides": overrides}, "presentation": {}, "created_at": "2026-12-01T00:00:00Z"}

    def test_a_deny_is_kept_when_its_extension_is_removed_and_holds_when_it_comes_back(self):
        installed, removed = Registry(), Registry()
        installed.names = {"tasks_get", "paper_project_connect"}
        saved = self.profile({"tasks_get": "allow", "paper_project_connect": "deny"})
        for registry in (installed, removed, installed):
            for stored in (True, False):
                saved = AgentProfile.from_dict(saved, registry, stored=stored).to_dict()
                self.assertEqual(saved["tool_policy"]["overrides"], {"tasks_get": "allow", "paper_project_connect": "deny"})

    def test_a_profile_cannot_grant_an_absent_tool(self):
        for mode in ("allow", "signoff"):
            with self.assertRaises(DomainError):
                AgentProfile.from_dict(self.profile({"paper_project_connect": mode}), Registry(), stored=True)


if __name__ == "__main__":
    unittest.main()
