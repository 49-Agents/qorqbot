"""The service's own start carries an installation made before WhatsApp came under the extension contract over to it before the
selection is read, and only when the old entry or one of the old files is there."""
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.bootstrap import whatsapp_carry_over
from qorqut.service import main as service_main

OLD = {'factory': 'qorqut_whatsapp.extension:create', 'config': {}}
OTHER = {'factory': 'qorqut_paper.extension:create', 'config': {}}   # an extension that is not carried over
KEY = '-'.join(('made', 'up', 'whatsapp', 'secret', 'for', 'tests')) * 2


class SelectionRead(Exception):
    pass


class ServiceStartTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.instance = Path(temporary.name) / 'instance'
        (self.instance / 'config').mkdir(mode=0o700, parents=True)
        (self.instance / 'private').mkdir(mode=0o700)
        self.instance.chmod(0o700)
        self.config = self.instance / 'config/extensions.json'
        self.events = []
        self.selected = []

    def write_selection(self, entries):
        self.config.write_text(json.dumps({'extensions': entries}))
        self.config.chmod(0o600)

    def write_key(self):
        key = self.instance / 'private/whatsapp-personal-send.key'
        key.write_text(KEY)
        key.chmod(0o600)

    def start_until_selection(self, carry=None, selection_path=None):
        def pending(_paths, _selection):
            self.events.append('pending')

        def selected(configuration):
            self.events.append('selection')
            self.selected.append(configuration)
            raise SelectionRead

        actual_carry = whatsapp_carry_over.carry_over

        def observed_carry(instance):
            self.events.append('carry')
            return (carry or actual_carry)(instance)

        with mock.patch.object(service_main, 'instance_paths_from_arguments',
                               return_value=SimpleNamespace(instance_root=self.instance)), \
                mock.patch('qorqut.bootstrap.extension_install.require_complete'), \
                mock.patch('qorqut.bootstrap.extension_change.apply_pending', side_effect=pending), \
                mock.patch('qorqut.bootstrap.whatsapp_carry_over.carry_over', side_effect=observed_carry) as called, \
                mock.patch('qorqut.extensions.installed_selection', side_effect=selected):
            with self.assertRaises(SelectionRead):
                service_main.main(['--workspace', str(self.instance), '--extensions-config',
                                   str(selection_path or self.config)])
        return called

    def test_a_legacy_selection_is_carried_before_pending_and_selection(self):
        self.write_selection([OTHER, OLD])
        self.write_key()
        called = self.start_until_selection()
        called.assert_called_once_with(self.instance)
        self.assertEqual(self.events, ['carry', 'pending', 'selection'])
        self.assertEqual(self.selected, [{'extensions': [OTHER]}])
        self.assertEqual((self.instance / 'private/extensions/whatsapp/send.key').read_text(), KEY)
        self.assertFalse((self.instance / 'private/whatsapp-personal-send.key').exists())

    def test_no_legacy_selection_or_file_does_not_call_carry(self):
        self.write_selection([OTHER])
        called = self.start_until_selection()
        called.assert_not_called()
        self.assertEqual(self.events, ['pending', 'selection'])

    def test_each_old_file_alone_calls_carry(self):
        for name, make in (('config/whatsapp-personal.json', lambda path: path.write_text('{}')),
                           ('private/whatsapp-personal-send.key', lambda path: path.write_text(KEY)),
                           ('private/whatsapp-setup.json', lambda path: path.write_text('{}')),
                           ('private/whatsapp', lambda path: path.mkdir(mode=0o700))):
            with self.subTest(name):
                self.events.clear()
                self.write_selection([OTHER])
                path = self.instance / name
                make(path)
                with redirect_stderr(io.StringIO()):          # the placeholder files cannot be carried: a fixed line is said
                    called = self.start_until_selection()
                called.assert_called_once_with(self.instance)
                self.assertEqual(self.events, ['carry', 'pending', 'selection'])

    def test_an_explicit_selection_that_is_not_the_instances_own_skips_carry(self):
        self.write_selection([OLD])
        alternate = self.instance.parent / 'other-selection.json'
        alternate.write_text(json.dumps({'extensions': []}))
        alternate.chmod(0o600)
        called = self.start_until_selection(selection_path=alternate)
        called.assert_not_called()
        self.assertEqual(self.events, ['pending', 'selection'])
        self.assertEqual(json.loads(self.config.read_text()), {'extensions': [OLD]})

    def test_an_unexpected_carry_failure_does_not_stop_the_start_or_expose_the_secret(self):
        self.write_selection([OLD])

        def fail(_instance):
            raise RuntimeError(KEY)
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.start_until_selection(carry=fail)
        self.assertNotIn(KEY, errors.getvalue())
        self.assertEqual(errors.getvalue().strip(), whatsapp_carry_over.WHATSAPP_CARRY_FAILED)
        self.assertEqual(self.events, ['carry', 'pending', 'selection'])


if __name__ == '__main__':
    unittest.main()
