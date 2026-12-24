"""A role added in a later release is required of the bindings this release builds, never of stored ones.

The installed binding and every binding a retained update witnessed were sealed before the Watcher role existed; the
service verifies them at every start and in the history check, so requiring the Watcher of them would refuse a working
installation and break its history for good.
"""
import unittest

from qorqut.agentic import installation


def _inventory(roles):
    packages = [{"id": p, "native": {"enabled": True}} for p in
                ("imported-host-builtins", "imported-roles", "imported-email-management", "imported-terminal-control")]
    bindings = [{"kind": "role", "native_id": r, "enabled": True} for r in roles]
    return {"sources": [], "packages": packages, "bindings": bindings}


class StoredBindingRoles(unittest.TestCase):
    OLD = ("ordubashy", "learning-applier")

    def check(self, roles, **kwargs):
        try:
            installation._verify_roles(_inventory(roles), kwargs.get("required_roles", installation.STORED_REQUIRED_ROLES))
        except ValueError as exc:
            return str(exc)
        return None

    def test_a_stored_binding_without_the_watcher_is_still_valid(self):
        self.assertNotEqual(self.check(self.OLD), "Missing required role bindings")

    def test_a_binding_built_now_must_bind_the_watcher(self):
        self.assertEqual(self.check(self.OLD, required_roles=installation.REQUIRED_ROLES), "Missing required role bindings")
        self.assertNotEqual(self.check(self.OLD + ("watcher", "session"), required_roles=installation.REQUIRED_ROLES),
                            "Missing required role bindings")

    def test_new_bindings_are_checked_with_the_watcher_and_stored_ones_without(self):
        import inspect
        from qorqut.agentic import managed_sources
        self.assertIn("required_roles=REQUIRED_ROLES", inspect.getsource(installation.prepare_installation))
        from qorqut.agentic import managed_intent, managed_plan
        self.assertIn("required_roles=REQUIRED_ROLES", inspect.getsource(managed_plan.prepare_upgrade if hasattr(managed_plan, "prepare_upgrade") else managed_plan))
        # Replaying a retained update keeps the stored set.
        self.assertNotIn("required_roles", inspect.getsource(managed_intent))
        self.assertIn("required_roles or STORED_REQUIRED_ROLES", inspect.getsource(managed_sources.target_inventory))
        self.assertNotIn("required_roles", inspect.getsource(installation._validate_binding))

    def test_the_stored_set_never_grows(self):
        self.assertEqual(installation.STORED_REQUIRED_ROLES, frozenset(self.OLD))   # global-worker was dropped with the role


if __name__ == "__main__":
    unittest.main()
