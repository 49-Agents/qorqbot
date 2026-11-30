"""Every installation whose runtime carries the Slack connector has it selected, once, without touching other selections.
The connector has no helper and no guidance package, so selecting its factory is all that is needed.

    python3.12 -m unittest discover -s tools/distribution/tests -v
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from native_launch import BUNDLED_FACTORIES, SLACK_FACTORY, TREG_FACTORY, select_slack  # noqa: E402

CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
TREG = {'factory': TREG_FACTORY, 'config': {}}


class SlackSelectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / 'runtime').mkdir()
        (self.root / 'instance/config').mkdir(parents=True)
        self.config = self.root / 'instance/config/extensions.json'

    def install(self, selection, extensions):
        (self.root / 'runtime/PREPARATION-RECEIPT.json').write_text(json.dumps({'selection': selection}))
        self.config.write_text(json.dumps({'extensions': extensions}))

    def selected(self):
        return json.loads(self.config.read_text())['extensions']

    def test_the_factory_is_the_package_factory_and_is_bundled(self):
        self.assertEqual(SLACK_FACTORY, 'qorqut_slack.extension:create')
        self.assertIn(SLACK_FACTORY, BUNDLED_FACTORIES)

    def test_a_new_or_updated_installation_gets_slack_once_and_keeps_its_other_extensions(self):
        self.install({'treg': True, 'slack': True}, [CALENDAR, TREG])
        self.assertTrue(select_slack(self.root))
        self.assertEqual(self.selected(), [CALENDAR, TREG, {'factory': SLACK_FACTORY, 'config': {}}])
        self.assertFalse(select_slack(self.root))
        self.assertEqual(len(self.selected()), 3)

    def test_an_existing_slack_entry_is_left_alone(self):
        own = {'factory': SLACK_FACTORY, 'config': {}}
        self.install({'slack': True}, [own])
        self.assertFalse(select_slack(self.root))
        self.assertEqual(self.selected(), [own])

    def test_a_runtime_without_the_slack_wheel_selects_nothing(self):
        self.install({'treg': True}, [])
        self.assertFalse(select_slack(self.root))
        self.assertEqual(self.selected(), [])
        (self.root / 'runtime/PREPARATION-RECEIPT.json').unlink()
        self.assertFalse(select_slack(self.root))


if __name__ == '__main__':
    unittest.main()
