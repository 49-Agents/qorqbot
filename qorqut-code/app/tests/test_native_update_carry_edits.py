"""Offline native updates preserve supported instruction edits."""
import hashlib
import unittest

from qorqut_agentic import AgenticLayer
from test_native_update_carry import ATTRIBUTION, EDITABLE, PROTECTED, CarryFixture


class InstructionEditTests(CarryFixture):
    def test_observed_uncommitted_edit_is_committed(self):
        layer = AgenticLayer.open(self.paths.agentic_root, self.paths.agentic_runtime, attribution_source='host_installer')
        path = self.paths.agentic_root / EDITABLE
        body = path.read_bytes()
        layer.authoring.apply(ATTRIBUTION, [{'op': 'edit', 'path': EDITABLE,
                              'expected_sha256': hashlib.sha256(body).hexdigest(),
                              'content': body.decode() + '\nLocal preference.\n'}])
        status, lines = self.cli('plan')
        self.assertEqual(status, 0, lines)
        instructions = lines[-1]['result']['instructions']
        self.assertIn(EDITABLE, instructions['commit_first'])
        self.assertFalse(instructions['scan_first'])
        status, lines = self.cli('apply')
        self.assertEqual(status, 0, lines)
        self.assertIn('Local preference.', path.read_text())
        self.assertTrue(layer.history.status()['clean'])

    def test_protected_unobserved_edit_refuses(self):
        path = self.paths.agentic_root / PROTECTED
        path.write_text(path.read_text() + '\nLocal text.\n')
        before = path.read_bytes()
        status, lines = self.cli('plan')
        self.assertEqual(status, 1, lines)
        self.assertEqual(lines[-1]['error']['code'], 'instruction_conflict')
        self.assertIn(PROTECTED, lines[-1]['error']['details']['paths'])
        self.assertEqual(path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
