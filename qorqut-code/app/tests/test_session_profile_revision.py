"""A session's agent profile stays openable: the stored profile's own revision follows its row's revision, checked by the real
resolver (the other session tests open through a fake chat and never ask the resolver)."""
import json
import logging
from types import SimpleNamespace as NS
from pathlib import Path
from unittest.mock import patch

from qorqut_operations.contracts import DomainError, Principal, new_id

from qorqut.agents.models import AgentProfile
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.native_chat.chat import NativeChat

from qorqut.sessions import store as session_store

from test_sessions_core import SessionCase


class SessionProfileRevisionTests(SessionCase):
    def setUp(self):
        super().setUp()
        self.sessions.booted = True
        pin = {'id': 'session', 'version': '1.0.0', 'digest': 'sha256:' + 'a' * 64}      # the role the instance would have published
        for target in ('qorqut.sessions.service.published_role_pin',):
            patcher = patch(target, lambda connection, role: dict(pin))
            patcher.start()
            self.addCleanup(patcher.stop)

    def resolve(self, identity):
        """The resolver's own ``profile`` (its identity and revision checks), on a stand-in that only parses and finds the workspace."""
        registry = self.runtime.application.registry
        with self.runtime.database.read() as uow:
            workspace = uow.repository('agent_profiles').get(identity)['workspace']
        stand_in = NS(database=self.runtime.database, registry=registry, _workspace=lambda agent: Path(workspace),
                      _parsed_profile=lambda principal, text: AgentProfile.from_dict(json.loads(text), registry, stored=True))
        with self.runtime.database.read() as uow:
            return AgentConfigResolver.profile(stand_in, Principal(identity, 'agent'), connection=uow.connection)

    def activate(self, identity, *states):
        for on in states:
            with self.runtime.database.transaction() as uow:
                type(self.sessions).activate(uow, identity, on)

    def schedule(self):
        schedule_id = new_id()
        stamp = '2026-11-22T00:00:00.000000Z'
        ref = {'title': 'Nightly', 'type': 'general', 'brief': 'Do it.', 'toolkits': []}
        with self.runtime.database.transaction() as uow:
            uow.repository('schedules', project_id=None).insert({
                'id': schedule_id, 'scope': 'global', 'project_id': None, 'name': 'nightly', 'created_by': self.owner,
                'created_at': stamp, 'updated_by': self.owner, 'updated_at': stamp, 'when_json': {'kind': 'daily'},
                'occurrence_count': 0, 'next_at': None, 'last_slot': None, 'action_kind': 'session',
                'action_ref_json': ref, 'status': 'active', 'paused_reason': None, 'paused_by': None,
                'approval_json': None, 'legacy_ref': None})
            return self.sessions.start_scheduled(uow, {'id': schedule_id, 'action_ref_json': ref})

    def test_a_scheduled_session_resolves_after_compose_pending(self):
        identity = self.schedule()
        self.resolve(identity)
        with self.runtime.database.transaction() as uow:
            session_store.change(uow.connection, identity, state='starting')      # as the pass claims it before composing
        self.assertTrue(self.sessions.compose_pending(self.row(identity)))
        profile, row = self.resolve(identity)
        self.assertEqual(profile.revision, row['revision'])
        self.assertGreater(row['revision'], 1)

    def test_a_reopened_session_resolves_after_activate_off_and_on(self):
        identity = self.start()['id']
        self.activate(identity, False, True)
        profile, row = self.resolve(identity)
        self.assertEqual((profile.revision, profile.data['status'], row['revision']), (row['revision'], 'active', 3))

    def test_an_old_broken_row_heals_on_its_next_activate(self):
        identity = self.start()['id']
        with self.runtime.database.transaction() as uow:
            row = uow.repository('agent_profiles').get(identity)
            old = row['profile_json'] if isinstance(row['profile_json'], dict) else json.loads(row['profile_json'])
            uow.repository('agent_profiles').update(identity, {'profile_json': dict(old, display_name='Renamed')},
                                                    expected_revision=row['revision'])      # the old mistake: row 2, profile 1
        with self.assertRaises(DomainError):
            self.resolve(identity)
        self.activate(identity, False, True)
        profile, row = self.resolve(identity)
        self.assertEqual(profile.revision, row['revision'])

    def test_an_open_failure_logs_the_real_code_and_shows_the_fixed_text(self):
        identity = self.start()['id']
        mapped = NativeChat._open_failure(DomainError('profile_conflict', 'Indexed identity and canonical profile disagree'))
        self.assertEqual((mapped.code, mapped.message), ('driver_unavailable', 'The session could not be started'))

        def refuse(*args, **kwargs):
            raise mapped
        self.chat.opener.open = refuse
        with self.assertLogs('qorqut.sessions.service', level=logging.WARNING) as logs:
            self.tickle()
        text = '\n'.join(logs.output)
        self.assertIn(identity, text)
        self.assertIn('profile_conflict', text)
