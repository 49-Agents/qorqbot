"""A role may deny a tool this installation does not have (an uninstalled extension's tool); it may not grant one."""
import unittest

from qorqut_operations.contracts import DomainError
from qorqut_operations.policy.rules import validate_modes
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


if __name__ == "__main__":
    unittest.main()
