"""Old Viewbox permissions remain loadable after the tool is removed."""
import unittest

from qorqut.catalog.packages import validate_policy
from qorqut.composition.catalog import builtin_registry
from qorqut.retired_operations import REMOVED, without_removed


class ViewboxToolRetiredTests(unittest.TestCase):
    def test_old_role_and_profile_permissions_remain_loadable(self):
        registry = builtin_registry()
        self.assertIn('viewbox_place', REMOVED)
        self.assertFalse(registry.known('viewbox_place'))
        validate_policy({'viewbox_place': 'allow'}, registry)
        self.assertEqual(without_removed({'viewbox_place': 'allow'}, registry), {})


if __name__ == '__main__':
    unittest.main()
