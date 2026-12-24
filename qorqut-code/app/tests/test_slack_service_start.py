"""The service's own start carries an installation made before Slack came under the extension contract over to it before the
selection is read, and only when the old entry or the old connection record is there."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.bootstrap import slack_carry_over
from qorqut.service import main as service_main

OLD = {'factory': 'qorqut_slack.extension:create', 'config': {}}
OTHER = {'factory': 'qorqut_paper.extension:create', 'config': {}}   # an extension that is not carried over
# Made-up values in the shape of a token, assembled from words so a secret scanner does not read them as real ones.
APP_TOKEN = '-'.join(('xapp', '1', 'made', 'up', 'app', 'token', 'for', 'tests'))
USER_TOKEN = '-'.join(('xoxp', 'made', 'up', 'user', 'token', 'for', 'tests'))
RECORD = {'team_id': 'T1', 'team_name': 'Acme', 'user_id': 'U1', 'user_name': 'owner', 'agent_id': 'agent-1',
          'app_token': APP_TOKEN, 'user_token': USER_TOKEN, 'connected_at': '2026-11-29T10:00:00Z'}


class SelectionRead(Exception):
    pass


class ServiceStartTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.instance = Path(temporary.name) / 'instance'
        (self.instance / 'config').mkdir(mode=0o700, parents=True)
        self.instance.chmod(0o700)
        self.config = self.instance / 'config/extensions.json'
        self.old_record = self.instance / 'private/slack/connection.json'
        self.events = []
        self.selected = []

    def write_selection(self, entries):
        self.config.write_text(json.dumps({'extensions': entries}))
        self.config.chmod(0o600)

    def write_record(self):
        self.old_record.parent.mkdir(mode=0o700, parents=True)
        for directory in (self.instance / 'private', self.old_record.parent):
            os.chmod(directory, 0o700)
        self.old_record.write_text(json.dumps(RECORD))
        self.old_record.chmod(0o600)

    def start_until_selection(self, carry=None, selection_path=None):
        def pending(_paths, _selection):
            self.events.append('pending')

        def selected(configuration):
            self.events.append('selection')
            self.selected.append(configuration)
            raise SelectionRead

        actual_carry = slack_carry_over.carry_over

        def observed_carry(instance):
            self.events.append('carry')
            return (carry or actual_carry)(instance)

        with mock.patch.object(service_main, 'instance_paths_from_arguments',
                               return_value=SimpleNamespace(instance_root=self.instance)), \
                mock.patch('qorqut.bootstrap.extension_install.require_complete'), \
                mock.patch('qorqut.bootstrap.extension_change.apply_pending', side_effect=pending), \
                mock.patch('qorqut.bootstrap.slack_carry_over.carry_over', side_effect=observed_carry) as called, \
                mock.patch('qorqut.extensions.installed_selection', side_effect=selected):
            with self.assertRaises(SelectionRead):
                service_main.main(['--workspace', str(self.instance), '--extensions-config',
                                   str(selection_path or self.config)])
        return called

    def test_a_legacy_selection_is_carried_before_pending_and_selection(self):
        self.write_selection([OTHER, OLD])
        self.write_record()
        called = self.start_until_selection()
        called.assert_called_once_with(self.instance)
        self.assertEqual(self.events, ['carry', 'pending', 'selection'])
        self.assertEqual(self.selected, [{'extensions': [OTHER]}])
        folder = self.instance / 'private/extensions/slack'
        self.assertEqual(json.loads((folder / 'setup.json').read_text()),
                         {'app_token': APP_TOKEN, 'user_token': USER_TOKEN})
        self.assertEqual(set(json.loads((folder / 'connection.json').read_text())),
                         {'team_id', 'team_name', 'user_id', 'user_name', 'agent_id', 'connected_at'})
        self.assertFalse(self.old_record.exists())

    def test_no_legacy_selection_or_record_does_not_call_carry(self):
        self.write_selection([OTHER])
        called = self.start_until_selection()
        called.assert_not_called()
        self.assertEqual(self.events, ['pending', 'selection'])

    def test_an_old_record_alone_calls_carry(self):
        self.write_selection([OTHER])
        self.write_record()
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

    def test_an_unexpected_carry_failure_does_not_stop_the_start_or_expose_a_token(self):
        self.write_selection([OLD])

        def fail(_instance):
            raise RuntimeError(USER_TOKEN)
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.start_until_selection(carry=fail)
        self.assertNotIn(USER_TOKEN, errors.getvalue())
        self.assertEqual(errors.getvalue().strip(), slack_carry_over.SLACK_CARRY_FAILED)
        self.assertEqual(self.events, ['carry', 'pending', 'selection'])


if __name__ == '__main__':
    unittest.main()
