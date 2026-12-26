"""Offline native updates preserve supported instruction edits."""
import hashlib
import unittest

from qorqut_agentic import AgenticLayer
from test_native_update_carry import ATTRIBUTION, EDITABLE, PROTECTED, CarryFixture


class ExternalEditTests(CarryFixture):
    def test_unobserved_edit_is_scanned_and_committed(self):
        path = self.paths.agentic_root / EDITABLE
        path.write_text(path.read_text() + '\nLocal preference.\n')
        status, lines = self.cli('plan')
        self.assertEqual(status, 0, lines)
        instructions = lines[-1]['result']['instructions']
        self.assertIn(EDITABLE, instructions['commit_first'])
        self.assertTrue(instructions['scan_first'])
        status, lines = self.cli('apply')
        self.assertEqual(status, 0, lines)
        self.assertIn('Local preference.', path.read_text())
        self.assertTrue(AgenticLayer.open(self.paths.agentic_root, self.paths.agentic_runtime).history.status()['clean'])

    def test_committed_unobserved_edit_is_scanned_without_another_commit(self):
        path = self.paths.agentic_root / EDITABLE
        path.write_text(path.read_text() + '\nLocal preference.\n')
        layer = AgenticLayer.open(self.paths.agentic_root, self.paths.agentic_runtime, attribution_source='host_installer')
        committed = layer.history.commit('Save local preference', paths=[EDITABLE],
                                         author={'name': 'Example', 'email': 'example@localhost'})['commit']
        status, lines = self.cli('plan')
        self.assertEqual(status, 0, lines)
        instructions = lines[-1]['result']['instructions']
        self.assertTrue(instructions['scan_first'])
        self.assertEqual(instructions['commit_first'], [])
        status, lines = self.cli('apply')
        self.assertEqual(status, 0, lines)
        self.assertIn('Local preference.', path.read_text())
        self.assertEqual(layer.history.log(paths=[EDITABLE])['commits'][0]['commit'], committed)


if __name__ == '__main__':
    unittest.main()
