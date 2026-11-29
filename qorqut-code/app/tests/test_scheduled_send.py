"""Sends that become a job: a scheduled proposal's job keeps its window and reports its real result."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from qorqut_operations.application.plans import PlanBuilder, apply_records, prepare_job
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import DomainError, InvocationContext, PolicyDecision, Principal, new_id, plain
from qorqut_operations.signoffs import ABSENT, SignoffPorts
from qorqut_operations.signoffs.service import SignoffService
from qorqut_operations.storage.locks import LockPaths

import background_fixture
from background_fixture import PROGRAM
from qorqut.signoffs.ports import HostExecution, HostPeers, HostTasks, HostReferences, HostInputSources

class Policy:
    """Allows every operation, and resolves any principal's context from its stored profile kind."""

    def __init__(self, database):
        self.database = database

    def resolve(self, ctx, descriptor, targets, uow):
        return PolicyDecision('allow', 'test',
                              {'global_capability': descriptor.global_capability} if descriptor.global_capability else {})

    def context_for(self, principal_id, project_id=None, review_project_id=None, **arguments):
        with self.database.read() as uow:
            row = uow.connection.execute('SELECT kind FROM principals WHERE id=?', (principal_id,)).fetchone()
            profile = uow.connection.execute('SELECT revision FROM agent_profiles WHERE agent_id=?',
                                             (principal_id,)).fetchone()
        if row is None:
            raise DomainError('invalid_principal', 'Principal does not exist')
        return InvocationContext(Principal(principal_id, row[0]), source='worker',
            global_capabilities=frozenset({'read_global_context'}),
            profile_revision=profile['revision'] if profile else None,
            project_id=project_id, review_project_id=review_project_id)


OPERATION = 'example_send'
MESSAGE = {'type': 'object', 'properties': {'text': {'type': 'string'}}, 'required': ['text'],
           'additionalProperties': False}


class ScheduledSendTests(unittest.TestCase):
    """A synthetic send: its apply files exactly one background job, as the WhatsApp and mail sends do."""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.now = [datetime.now(timezone.utc).replace(microsecond=0)]
        self.unconfirmed = False
        self.fixture = background_fixture.build(self.root, clock=self.clock, run=self.run_program)
        self.addCleanup(self.fixture.database.close)
        self.db = self.fixture.database
        self.app = self.fixture.application
        self.app.policy = Policy(self.fixture.database)
        ports = SignoffPorts(execution=HostExecution(), peers=HostPeers(), tasks=HostTasks(), references=HostReferences(),
                             platform=ABSENT, email=ABSENT, management=ABSENT, focus=ABSENT, sources=HostInputSources())
        self.signoffs = SignoffService(self.db, ports, locks=LockPaths.under(self.root / 'signoff-locks'),
                                       clock=self.stamp)
        self.app.signoffs = self.signoffs
        self.signoffs.bind(self.app)
        self.app.registry.declare(CatalogEntry(OPERATION, True, 'records'))
        self.app.registry.register(OperationDescriptor(OPERATION, MESSAGE, scope_kinds=frozenset({'global'}),
            supports_signoff=True, resolve_namespace=lambda ctx, args: 'global',
            global_capability='read_global_context', prepare=self.prepare, apply=self.apply))
        self.app.registry.freeze()
        self.owner = self.principal('human', 'Synthetic owner')
        self.ctx = InvocationContext(Principal(self.owner, 'human'), source='dashboard',
            global_capabilities=frozenset({'read_global_context'}), project_id=None)
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET owner_principal_id=? WHERE id='service'", (self.owner,))

    def clock(self):
        return self.now[0]

    def run_program(self, control, arguments):
        """The program's run: a plain success, or the one unconfirmed send the last test asks for."""
        if self.unconfirmed:
            raise DomainError('external_unconfirmed', 'The send may not have happened', retryable=False)
        return background_fixture.ProgramResult()

    def stamp(self):
        return self.now[0].isoformat(timespec='microseconds').replace('+00:00', 'Z')

    def principal(self, kind, name):
        identity = new_id()
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id': identity, 'kind': kind, 'display_name': name, 'active': 1})
        return identity

    def prepare(self, ctx, args, options, uow):
        builder = PlanBuilder(ctx, OPERATION, args, 'Example send', namespace='global',
                              affected_scope={'kind': 'global'})
        prepare_job(builder, uow, PROGRAM, {}, programs=self.fixture.programs)
        return builder.build()

    def apply(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        return {'job_id': next(change.resource.resource_id for change in plan.changes
                               if change.resource.resource_type == 'jobs')}

    def send(self, as_principal=None, **options):
        ctx = self.ctx
        if as_principal is not None:
            ctx = InvocationContext(Principal(as_principal, 'agent'), source='mcp', profile_revision=1,
                                    global_capabilities=frozenset({'read_global_context'}))
        return self.app.invoke(ctx, OPERATION, {'text': 'Synthetic message'},
                               {'idempotency_key': new_id(), **options})

    def add_agent(self):
        identity = self.principal('agent', 'Synthetic proposer')
        profile = {'status': 'active', 'role': {'id': 'global-worker'},
                   'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']},
                   'display_name': 'Synthetic proposer'}
        with self.db.transaction() as uow:
            uow.connection.execute('INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,'
                                   'created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                                   (identity, identity, 'proposer', '/agents/proposer', json.dumps(profile),
                                    self.stamp(), self.stamp()))
        return identity

    def signoff(self, identity):
        from qorqut_operations.storage.repositories import decode_row
        with self.db.read() as uow:
            return decode_row(uow.connection.execute('SELECT * FROM signoffs WHERE id=?', (identity,)).fetchone())

    def job(self, identity):
        from qorqut_operations.storage.repositories import decode_row
        with self.db.read() as uow:
            return decode_row(uow.connection.execute('SELECT * FROM jobs WHERE id=?', (identity,)).fetchone())

    def move_on(self, minutes):
        self.now[0] += timedelta(minutes=minutes)

    def scheduled(self, minutes=60):
        """File a scheduled send and apply it now, as the Signoff worker does at its run time."""
        result = self.send(run_at=(self.now[0] + timedelta(minutes=minutes)).isoformat())
        self.assertEqual(result.status, 'accepted', result.error)
        identity = plain(result.data)['signoff']['id']
        # The wait ends at its run time; the same worker applies it and files the job.
        self.move_on(minutes + 1)
        self.assertEqual(self.signoffs.run_pending(), 1)
        row = self.signoff(identity)
        self.assertEqual(row['state'], 'applied')
        return identity, row['execution_json']['job_id']

    def test_the_job_carries_the_proposals_deadline_and_runs_inside_it(self):
        identity, job_id = self.scheduled(60)
        execution = self.signoff(identity)['execution_json']
        self.assertEqual((execution['scheduled'], execution['state'], execution['job_id']), (True, 'queued', job_id))
        self.assertEqual(datetime.fromisoformat(execution['expire_at'].replace('Z', '+00:00')),
                         self.now[0] + timedelta(minutes=9))
        self.assertEqual(self.fixture.background.run_one()['job_id'], job_id)
        self.assertEqual(self.job(job_id)['state'], 'succeeded')
        # The real result reaches the proposal that filed it.
        execution = self.signoff(identity)['execution_json']
        self.assertEqual((execution['state'], execution['message']), ('completed', 'Ran at its scheduled time'))

    def test_the_proposer_agent_hears_the_real_result(self):
        proposer = self.add_agent()
        result = self.send(as_principal=proposer, run_at=(self.now[0] + timedelta(minutes=60)).isoformat())
        self.assertEqual(result.status, 'accepted', result.error)
        identity = plain(result.data)['signoff']['id']
        self.move_on(61)
        self.signoffs.run_pending()
        job_id = self.signoff(identity)['execution_json']['job_id']
        self.fixture.background.run_one(job_id)
        with self.db.read() as uow:
            titles = [(row[0], row[1]) for row in uow.connection.execute(
                "SELECT e.summary, d.agent_id FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id "
                "WHERE e.source_type='signoffs' AND e.source_id=? ORDER BY e.id", (identity,))]
        self.assertEqual({agent for _, agent in titles}, {proposer})
        self.assertIn('ran at its scheduled time', ' | '.join(title for title, _ in titles))

    def test_a_job_whose_window_passed_never_starts_and_ends_expired(self):
        identity, job_id = self.scheduled(60)
        self.move_on(11)
        self.assertEqual(self.fixture.background._end_expired_scheduled(), 1)
        self.assertEqual((self.job(job_id)['state'], self.job(job_id)['error_json']['code']), ('failed', 'run_window_missed'))
        # The queue does not pick it up, and the proposal says why in the proposer's words.
        self.assertIsNone(self.fixture.background.run_one())
        execution = self.signoff(identity)['execution_json']
        self.assertEqual((execution['state'], execution['reason']), ('canceled', 'run_window_missed'))
        self.assertIn('Not run', execution['message'])

    def test_the_queue_refuses_a_late_retry_before_the_sweep_reaches_it(self):
        identity, job_id = self.scheduled(60)
        self.move_on(11)
        # No sweep has run: the selection itself skips a job whose window has passed.
        with self.db.transaction() as uow:
            self.assertIsNone(self.fixture.background._next_job(uow))
        self.assertEqual(self.job(job_id)['state'], 'queued')

    def marked(self, identity):
        with self.db.read() as uow:
            row = uow.connection.execute('SELECT urgent,reason FROM signoff_attention WHERE signoff_id=?',
                                         (identity,)).fetchone()
            delivery = uow.connection.execute("SELECT signoff_ids_json FROM signoff_notifications "
                "WHERE kind='individual' AND dismissed_at IS NULL AND json_extract(signoff_ids_json,'$[0]')=?",
                (identity,)).fetchone()
        return (dict(row)['urgent'] if row else 0, [identity] if delivery else [])

    def test_an_ended_send_raises_the_urgent_mark_and_one_delivery(self):
        # Never run: the job's window passed while it waited.
        expired, _ = self.scheduled(60)
        self.move_on(11)
        self.assertEqual(self.fixture.background._end_expired_scheduled(), 1)
        self.assertEqual(self.marked(expired), (1, [expired]))
        # Not confirmed after its time.
        unconfirmed, job_id = self.scheduled(60)
        self.unconfirmed = True
        self.fixture.background.run_one(job_id)
        self.assertEqual(self.marked(unconfirmed), (1, [unconfirmed]))
        # One that ran is to read, not urgent.
        ran, job_id = self.scheduled(60)
        self.unconfirmed = False
        self.fixture.background.run_one(job_id)
        self.assertEqual(self.marked(ran), (0, []))

    def test_acknowledging_an_ended_send_ends_its_alert_and_delivery(self):
        identity, _ = self.scheduled(60)
        self.move_on(11)
        self.assertEqual(self.fixture.background._end_expired_scheduled(), 1)
        self.assertEqual(self.marked(identity), (1, [identity]))
        # The owner acknowledged the ending: no urgent mark and no delivery that would toast again.
        with self.db.transaction() as uow:
            self.fixture.background.app.signoffs.notifications.acknowledge_ending(identity, uow)
        self.assertEqual(self.marked(identity), (0, []))
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute(
                "SELECT notify,urgent FROM signoff_attention WHERE signoff_id=?", (identity,)).fetchone()[0:2], (0, 0))

    def queue_alert(self, viewed):
        """Ask the owner's queue to acknowledge ``viewed``, as the dashboard does, with only the reads this path needs."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from qorqut import attention_queue
        runtime = SimpleNamespace(database=self.db, paths=SimpleNamespace(runtime=self.root),
            signoffs=SimpleNamespace(notifications=self.fixture.background.app.signoffs.notifications),
            reminders=SimpleNamespace(list=lambda *args, **kwargs: {'reminders': [], 'next_cursor': None}),
            application=SimpleNamespace(authorize=lambda *args, **kwargs: None,
                registry=SimpleNamespace(get=lambda name: object())))
        with patch.object(attention_queue, 'replies', lambda *args, **kwargs: {'items': []}):
            return attention_queue.queue(runtime, self.ctx, {'viewed': viewed})

    def alerts(self):
        return self.fixture.background.app.signoffs.notifications.deliveries(self.ctx)['items']

    def test_the_alert_stays_until_its_own_stage_is_acknowledged(self):
        identity, _ = self.scheduled(60)
        plain = 'signoff:%s:1:%s' % (identity, self.signoff(identity)['payload_hash'])
        self.move_on(11)
        self.assertEqual(self.fixture.background._end_expired_scheduled(), 1)
        # One individual delivery holding the ended item.
        self.assertEqual([(d['kind'], [i['id'] for i in d['items']]) for d in self.alerts()], [('individual', [identity])])
        # Opening the panel posts the plain key: the server does not accept it, so the alert stays.
        self.queue_alert([plain])
        self.assertEqual([(d['kind'], [i['id'] for i in d['items']]) for d in self.alerts()], [('individual', [identity])])
        self.assertEqual(self.marked(identity), (1, [identity]))
        # Acknowledging the stage removes both.
        self.queue_alert([plain + ':expired'])
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.marked(identity), (0, []))
        # A second ending still gets its own delivery after the first was acknowledged.
        later, _ = self.scheduled(30)
        self.move_on(11)
        self.assertEqual(self.fixture.background._end_expired_scheduled(), 1)
        self.assertEqual([(d['kind'], [i['id'] for i in d['items']]) for d in self.alerts()],
                         [('individual', [later])])

    def test_an_unconfirmed_send_is_reported_as_not_confirmed(self):
        identity, job_id = self.scheduled(60)

        self.unconfirmed = True
        self.fixture.background.run_one(job_id)
        self.assertEqual(self.job(job_id)['state'], 'failed')
        execution = self.signoff(identity)['execution_json']
        self.assertEqual((execution['state'], execution['reason']), ('reconciliation_required', 'unconfirmed'))


if __name__ == '__main__':
    unittest.main()