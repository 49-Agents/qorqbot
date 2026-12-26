"""An update that stops after the launcher moved old extension files gives every file back in its old place.

An update saves the instance, has the launcher move the files of the extensions (``migrate_instance``), and then works on the
database, the instructions and the agents. Here the saved list, the save, the move and the way back are the real ones; the
installation is made up and has the old files of all eight extensions. Nothing is started and nothing is contacted."""
from contextlib import redirect_stderr
from importlib import import_module
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tools/distribution'))
import native_launch  # noqa: E402
import native_update_carry as updater  # noqa: E402

from qorqut.bootstrap.native_update_carry import BACKUP_PATHS, backup_paths  # noqa: E402

import test_mail_carry_over as mail  # noqa: E402
import test_openrouter_carry_over as openrouter  # noqa: E402
import test_slack_carry_over as slack  # noqa: E402
import test_telegram_carry_over as telegram  # noqa: E402
from whatsapp_runtime import Instance  # noqa: E402

TREG_KEY = '-'.join(('made', 'up', 'treg', 'key', 'for', 'tests'))
ENTRIES = [{'factory': native_launch.TREG_FACTORY, 'config': {'lookup_ceiling_usd': 0.25}},
           {'factory': native_launch.OPENROUTER_FACTORY, 'config': {'transcription_model': openrouter.MODEL}},
           {'factory': native_launch.SLACK_FACTORY, 'config': {}},
           {'factory': native_launch.WHATSAPP_FACTORY, 'config': {}},
           {'factory': native_launch.TELEGRAM_FACTORY, 'config': {}},
           {'factory': native_launch.GOOGLE_FACTORY, 'config': {}},
           {'factory': native_launch.FASTMAIL_FACTORY,
            'config': {'engine_url': 'http://127.0.0.1:1', 'admin_token_file': '/made/up/token'}}]
# Every file that the move makes in ``private/extensions`` for this installation, beside the folders of WhatsApp and the engine.
NEW_FILES = ('treg/setup.json', 'treg/settings.json', 'openrouter/setup.json', 'openrouter/settings.json', 'slack/setup.json',
             'slack/connection.json', 'whatsapp/binding.json', 'whatsapp/send.key', 'whatsapp/linking.json',
             'whatsapp/data/session.sqlite3', 'whatsapp/data/messages.sqlite3', 'telegram/config.json', 'telegram/bot.token',
             'google/switch-on.json', 'fastmail/switch-on.json', 'fastmail/external-engine.json', 'mail/engine.sqlite3')


def tree(root):
    """Mode and content of everything below ``root``."""
    return {str(path.relative_to(root)): (path.lstat().st_mode, path.read_bytes() if path.is_file() else None)
            for path in sorted(root.rglob('*'))}


class ExtensionFilesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(os.umask, os.umask(0o077))
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / 'instance'
        self.extensions = self.instance / 'private/extensions'
        (self.root / '.update-staging').mkdir()
        whatsapp = Instance(self, self.instance)
        whatsapp.old_layout(marker=True)
        mail.old_folder(self.instance)
        for name, data in (('config/treg-key', TREG_KEY), ('config/openrouter-key', openrouter.KEY),
                           ('private/slack/connection.json', json.dumps(slack.RECORD)),
                           ('config/telegram.json', json.dumps(telegram.config_value(self.root / 'bot-token'))),
                           ('config/extensions.json', json.dumps({'extensions': ENTRIES})),
                           ('operations/context-graph/made-up', 'context'),
                           ('operations/.runtime/operations.sqlite3', 'database')):
            whatsapp.put(self.instance / name, data.encode())
        whatsapp.put(self.root / 'bot-token', telegram.token_text().encode())
        receipt = {'state': 'initialized', 'instance_root': str(self.instance), 'components': {}}
        whatsapp.put(self.root / native_launch.INITIALIZATION_RECEIPT, json.dumps(receipt).encode())
        self.put = whatsapp.put

    def save(self, paths=None):
        saved = updater._backup(self.root, backup_paths(self.instance) if paths is None else paths)
        return {'carry': {'backup': updater.BACKUP, 'paths': [str(path) for path in saved]}}

    def move(self):
        """The launcher's own move; only the start of each carry-over as a program is replaced by a call in this process."""
        def carry_over(root, instance, env, module, failure):
            return import_module(module).carry_over(instance)

        said = io.StringIO()
        with mock.patch.object(native_launch, '_run_carry_over', carry_over), redirect_stderr(said):
            native_launch.migrate_instance(self.root, {})
        self.assertEqual(said.getvalue(), '')

    def assert_moved(self):
        for name in ('private/mail-engine', 'private/slack/connection.json', 'private/whatsapp', 'private/whatsapp-setup.json',
                     'private/whatsapp-personal-send.key', 'config/whatsapp-personal.json', 'config/treg-key',
                     'config/openrouter-key'):
            self.assertFalse((self.instance / name).exists(), name)
        self.assertEqual([name for name in NEW_FILES if not (self.extensions / name).is_file()], [])
        self.assertEqual(json.loads((self.instance / 'config/extensions.json').read_text()), {'extensions': []})

    def test_a_stopped_update_gives_every_file_back(self):
        for existed in (False, True):
            with self.subTest(private_extensions_existed=existed):
                if existed:
                    for name in ('google/connection.json', 'whatsapp/kept', 'fastmail/setup.json', 'paper/setup.json'):
                        self.put(self.extensions / name, b'there before')
                    self.put(self.instance / 'private/slack/another-file', b'stays in the old folder')
                before = tree(self.instance)
                record = self.save()
                self.move()
                self.assert_moved()
                updater.restore(self.root, record)
                self.assertEqual(tree(self.instance), before)
                (self.root / updater.BACKUP).rename(self.root / f'.update-staging/first-{existed}')

    def test_data_in_whatsapps_new_folder_is_unchanged(self):
        self.put(self.extensions / 'whatsapp/data/session.sqlite3', b'the newer session')
        before = tree(self.instance)
        record = self.save()
        with redirect_stderr(io.StringIO()):
            import_module('qorqut.bootstrap.whatsapp_carry_over').carry_over(self.instance)
        self.assertNotEqual(tree(self.instance), before)
        updater.restore(self.root, record)
        self.assertEqual(tree(self.instance), before)

    def test_an_update_after_the_move_does_not_copy_whatsapps_data(self):
        self.move()
        self.assert_moved()
        self.assertEqual(backup_paths(self.instance), list(BACKUP_PATHS))
        self.save()
        saved = self.root / updater.BACKUP / 'private/extensions/whatsapp'
        self.assertEqual(sorted(path.name for path in saved.iterdir()), ['binding.json', 'linking.json', 'send.key'])

    def test_a_journal_with_the_shorter_list_of_before_is_still_recovered(self):
        paths = list(BACKUP_PATHS[:BACKUP_PATHS.index('private/mail-engine')])
        before = tree(self.instance / 'config')
        record = self.save(paths)
        self.put(self.instance / 'config/extensions.json', b'{"extensions": []}')
        updater.restore(self.root, record)
        self.assertEqual(tree(self.instance / 'config'), before)


if __name__ == '__main__':
    unittest.main()
