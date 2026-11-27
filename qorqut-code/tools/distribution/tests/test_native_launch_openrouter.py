"""Every installation whose runtime carries the OpenRouter extension has it selected, once, beside the other selections.

    python3.12 -m unittest discover -s tools/distribution/tests -v
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from native_launch import OPENROUTER_FACTORY, select_openrouter  # noqa: E402

CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
OPENROUTER = {'factory': OPENROUTER_FACTORY, 'config': {}}
OTHER = {'factory': 'qorqut_keyed.extension:create', 'config': {}}


class OpenRouterSelectionTests(unittest.TestCase):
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

    def test_a_new_or_updated_installation_gets_openrouter_once_beside_another_selection(self):
        self.install({'google_calendar': True, 'keyed': True, 'openrouter': True}, [CALENDAR, OTHER])
        self.assertTrue(select_openrouter(self.root))
        self.assertEqual(self.selected(), [CALENDAR, OTHER, OPENROUTER])
        self.assertFalse(select_openrouter(self.root))
        self.assertEqual(len(self.selected()), 3)

    def test_an_owners_own_openrouter_configuration_is_left_alone(self):
        own = {'factory': OPENROUTER_FACTORY, 'config': {'transcription_model': 'openai/whisper-1'}}
        self.install({'openrouter': True}, [own])
        self.assertFalse(select_openrouter(self.root))
        self.assertEqual(self.selected(), [own])

    def test_a_runtime_without_the_openrouter_wheel_selects_nothing(self):
        self.install({'google_calendar': True, 'keyed': True}, [])
        self.assertFalse(select_openrouter(self.root))
        self.assertEqual(self.selected(), [])
        (self.root / 'runtime/PREPARATION-RECEIPT.json').unlink()
        self.assertFalse(select_openrouter(self.root))


if __name__ == '__main__':
    unittest.main()
