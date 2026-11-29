"""Scheduled work through the real engine: the run time option, its refusals, and the waiting proposal."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import json
import unittest
from zoneinfo import ZoneInfo

from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import (DomainError, InvocationContext, Principal, PolicyDecision, new_id, plain,
    utc_now)
from qorqut_operations import local_time
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.signoffs import ABSENT, SignoffPorts
from qorqut_operations.signoffs.service import SignoffService
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.tasks import TaskOperations, TaskPorts
from qorqut.agents.scheduled_work import ScheduledWork
from qorqut.attention_queue import scheduled_candidate
from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut.signoffs.ports import HostExecution, HostPeers, HostTasks, HostReferences, HostInputSources


def later(minutes=60):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(timespec='seconds')


class Policy:
    def __init__(self):
        self.modes = {}

    def resolve(self, ctx, descriptor, targets, uow):
        return PolicyDecision(self.modes.get(descriptor.name, 'allow'), 'synthetic',
                              {'global_capability': descriptor.global_capability} if descriptor.global_capability else {})


def noop(*args, **kwargs):
    return None


class Conversations:
    """The source check for a Task link: the Task's own project, which this fixture's synthetic policy may write."""

    @staticmethod
    def select(context, project_id, uow):
        return replace(context, project_id=project_id, review_project_id=project_id)

    @staticmethod
    def source_check(selected, kind, identity, uow):
        return None

    @staticmethod
    def role(selected, uow):
        return None


class ScheduleFixture(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.feed = ChangeFeed()
        self.db = Database(self.root / 'state.sqlite', assembly=host_assembly(self.feed)).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.project = new_id(), new_id()
        self.ctx = InvocationContext(Principal(self.owner, 'human'), source='dashboard',
            global_capabilities=frozenset({'read_global_context'}), allowed_project_ids=frozenset({self.project}),
            project_id=self.project, review_project_id=self.project)
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id': self.owner, 'kind': 'human', 'display_name': 'Synthetic owner'})
            uow.repository('installation').insert({'id': 'service', 'installation_id': new_id(), 'owner_principal_id': self.owner})
            uow.repository('projects').insert({'id': self.project, 'name': 'Example project', 'slug': 'example', 'workspace': 'example'})
            uow.repository('tasks', project_id=self.project).insert({'id': 'work', 'title': 'Example work', 'status': 'working',
                                                                     'created_by': self.owner})
        ports = SignoffPorts(execution=HostExecution(), peers=HostPeers(), tasks=HostTasks(), references=HostReferences(),
                             platform=ABSENT, email=ABSENT, management=ABSENT, focus=ABSENT, sources=HostInputSources())
        self.now = utc_now()
        self.signoffs = SignoffService(self.db, ports, locks=LockPaths.under(self.root / 'locks'),
                                       clock=lambda: self.now)
        self.registry, self.policy = OperationRegistry(), Policy()
        self.kinds, self.revisions = {self.owner: 'human'}, {}
        self.policy.context_for = lambda principal_id, project_id=None, review_project_id=None, **_: replace(
            self.ctx, principal=Principal(principal_id, self.kinds.get(principal_id, 'agent')),
            profile_revision=self.revisions.get(principal_id),
            project_id=project_id, review_project_id=review_project_id)
        self.app = Application(self.db, self.registry, policy=self.policy, signoffs=self.signoffs)
        self.app.private_conversations = Conversations()
        self.signoffs.bind(self.app)
        lookup = NS(resource=noop, resolve=noop, relationship_item=noop, fingerprint=noop)
        items = ItemResolver(self.app, [ItemContribution('test', ('task',), lookup)], candidates=NS(candidates=lambda *_: []))
        task_ports = TaskPorts(assignees=NS(protect=noop, owner_directed=lambda *_: False, worker_excluded=lambda *_: False),
            references=NS(types=(), host_types=(), resolve=noop, derived=noop),
            routing=NS(routes=lambda *_: ((), ()), snooze_routes=lambda *_: ()))
        self.tasks = TaskOperations(self.app, items, task_ports)
        for contribution in (self.signoffs.contribution(), self.tasks.contribution()):
            for entry in contribution.entries:
                self.registry.declare(entry)
            for descriptor in contribution.descriptors:
                self.registry.register(descriptor)
        self.registry.freeze()

    def invoke(self, name, args, *, as_principal=None, **options):
        ctx = self.ctx if as_principal is None else replace(
            self.ctx, principal=Principal(as_principal, 'agent'), profile_revision=self.revisions.get(as_principal))
        return self.app.invoke(ctx, name, args, {'idempotency_key': new_id(), **options})

    def add_agent(self, role='global-worker', coordinator=False):
        """An active agent principal with a profile, and optionally the installation's management coordinator."""
        identity = new_id()
        self.kinds[identity] = 'agent'
        profile = {'status': 'active', 'role': {'id': role},
                   'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']},
                   'display_name': 'Synthetic agent'}
        self.revisions[identity] = 1
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': 'Synthetic agent',
                                                 'active': 1})
            uow.connection.execute('INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,'
                                   'created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                                   (identity, identity, 'agent-' + identity[:8], '/agents/' + identity[:8],
                                    json.dumps(profile), utc_now(), utc_now()))
            if coordinator:
                uow.connection.execute("UPDATE installation SET management_coordinator_id=? WHERE id='service'", (identity,))
        return identity

    def cancel(self, identity, *, as_principal=None, note=None):
        arguments = {'signoff_id': identity, **({'note': note} if note else {})}
        return self.invoke('signoffs_cancel_scheduled', arguments, as_principal=as_principal)

    def ok(self, name, args, **options):
        result = self.invoke(name, args, **options)
        self.assertEqual(result.status, 'ok', result.error)
        return plain(result.data)

    def title(self):
        return self.ok('tasks_get', {'task_id': 'work'})['task']['title']

    def task(self):
        return self.ok('tasks_get', {'task_id': 'work'})['task']

    def rename(self, title='New title', **options):
        return self.invoke('tasks_update', {'task_id': 'work', 'changes': {'title': title}}, **options)

    def signoff(self, identity):
        return self.ok('signoffs_get', {'signoff_id': identity})['signoff']

    def test_a_scheduled_call_waits_as_a_pending_proposal_with_its_time(self):
        self.policy.modes['tasks_update'] = 'signoff'
        time = later()
        result = self.rename(run_at=time)
        self.assertEqual(result.status, 'signoff_required', result.error)
        summary = plain(result.signoff)
        row = self.signoff(summary['id'])
        stored = datetime.fromisoformat(row['run_at'].replace('Z', '+00:00'))
        self.assertEqual((row['state'], stored, row['decision_state']),
                         ('pending', datetime.fromisoformat(time).replace(microsecond=0), 'pending'))
        self.assertEqual(self.title(), 'Example work')
        # The time travels with the proposal to every reader, listed rows included.
        listed = self.ok('signoffs_list', {})['items']
        self.assertEqual([(item['id'], item['run_at']) for item in listed], [(summary['id'], row['run_at'])])

    def test_the_run_time_is_utc_whatever_offset_the_caller_sent(self):
        self.policy.modes['tasks_update'] = 'signoff'
        local = (datetime.now(timezone.utc) + timedelta(hours=2)).astimezone(
            timezone(timedelta(hours=3))).replace(microsecond=0)
        row = self.signoff(plain(self.rename(run_at=local.isoformat(timespec='seconds')).signoff)['id'])
        self.assertEqual(datetime.fromisoformat(row['run_at'].replace('Z', '+00:00')), local)

    def test_a_call_policy_allows_files_an_approved_proposal_instead_of_applying_it(self):
        time = later()
        result = self.rename(run_at=time)
        self.assertEqual(result.status, 'accepted', result.error)
        row = plain(result.data)['signoff']
        self.assertEqual((row['state'], row['decision_state']), ('approved', 'approved'))
        self.assertTrue(row['decision']['allowed_by_policy'])
        self.assertIsNone(row['decision']['by'])
        self.assertEqual(self.title(), 'Example work')
        # The approved row keeps the exact proposal an approval would bind, and no owner decision was asked for.
        listed = self.ok('signoffs_list', {})['items']
        self.assertEqual([(item['id'], item['state'], item['actionable']) for item in listed],
                         [(row['id'], 'approved', False)])

    def at(self, minutes=60):
        """A run time counted from this test's own clock, so a moved clock and the store always agree."""
        return (datetime.fromisoformat(self.now.replace('Z', '+00:00'))
                + timedelta(minutes=minutes)).isoformat(timespec='seconds')

    def move_on(self, minutes):
        self.now = (datetime.fromisoformat(self.now.replace('Z', '+00:00'))
                    + timedelta(minutes=minutes)).isoformat(timespec='microseconds').replace('+00:00', 'Z')

    def decide(self, identity, decision):
        row = self.signoff(identity)
        return self.signoffs.review(self.ctx, identity, decision=decision, proposal_revision=row['proposal_revision'],
            payload_hash=row['payload_hash'], expected_status_revision=row['status_revision'],
            idempotency_key=new_id())

    def amend(self, identity, changes):
        row = self.signoff(identity)
        return self.signoffs.amend(self.ctx, identity, changes=changes, proposal_revision=row['proposal_revision'],
            payload_hash=row['payload_hash'], expected_status_revision=row['status_revision'],
            idempotency_key=new_id())

    def test_the_owner_changes_the_time_of_a_waiting_proposal_without_touching_its_bytes(self):
        self.policy.modes['tasks_update'] = 'signoff'
        identity = plain(self.rename(run_at=self.at(60)).signoff)['id']
        before = self.signoff(identity)
        moved = self.at(120)
        result = self.amend(identity, {'schedule': moved})
        self.assertEqual(result.status, 'ok', result.error)
        after = plain(result.data)['signoff']
        self.assertEqual((after['id'], after['state']), (identity, 'pending'))
        self.assertEqual((after['payload_hash'], after['proposal_revision']), (before['payload_hash'], before['proposal_revision']))
        self.assertEqual(datetime.fromisoformat(after['run_at'].replace('Z', '+00:00')),
                         datetime.fromisoformat(moved).replace(microsecond=0))
        self.assertGreater(after['status_revision'], before['status_revision'])
        # The tool's own editable fields are untouched, and the run time cannot travel with one of them.
        mixed = self.amend(identity, {'schedule': moved, 'text': 'New text'})
        self.assertEqual((mixed.status, mixed.error['code']), ('error', 'validation_error'))
        past = self.amend(identity, {'schedule': (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()})
        self.assertEqual((past.status, past.error['code']), ('error', 'validation_error'))
        self.assertIn('future', past.error['message'])

    def test_the_time_is_fixed_once_the_owner_approved(self):
        self.policy.modes['tasks_update'] = 'signoff'
        identity = plain(self.rename(run_at=self.at(60)).signoff)['id']
        self.assertEqual(self.decide(identity, 'approve').status, 'accepted')
        result = self.amend(identity, {'schedule': self.at(180)})
        self.assertEqual((result.status, result.error['code']), ('error', 'stale_signoff'))
        self.assertIn('changed', result.error['message'])

    def test_an_approval_after_its_time_is_refused(self):
        self.policy.modes['tasks_update'] = 'signoff'
        identity = plain(self.rename(run_at=self.at(60)).signoff)['id']
        self.move_on(120)
        result = self.decide(identity, 'approve')
        self.assertEqual((result.status, result.error['code']), ('error', 'stale_signoff'))
        self.assertIn('time has passed', result.error['message'])
        self.assertEqual(self.signoff(identity)['state'], 'pending')
        self.assertEqual(self.title(), 'Example work')

    def scheduled(self, minutes=60, **options):
        """File a scheduled rename under the current policy mode, and return the proposal id."""
        result = self.rename(run_at=self.at(minutes), **options)
        self.assertIn(result.status, ('accepted', 'signoff_required'), result.error)
        return (plain(result.data)['signoff'] if result.data else plain(result.signoff))['id']

    def error_of(self, identity):
        return self.signoff(identity)['error']

    def test_approved_work_runs_only_when_its_time_comes(self):
        identity = self.scheduled(60)
        self.assertEqual(self.signoffs.run_pending(), 0)
        self.assertEqual((self.signoff(identity)['state'], self.title()), ('approved', 'Example work'))
        self.move_on(61)
        self.assertEqual(self.signoffs.run_pending(), 1)
        self.assertEqual((self.signoff(identity)['state'], self.title()), ('applied', 'New title'))

    def test_a_pending_proposal_whose_time_passed_ends_approval_too_late(self):
        self.policy.modes['tasks_update'] = 'signoff'
        identity = self.scheduled(30)
        self.move_on(31)
        self.assertEqual(self.signoffs.sweep_schedule(), 1)
        row = self.signoff(identity)
        self.assertEqual((row['state'], row['error']['code'], row['error']['retryable']), ('cancelled', 'approval_too_late', False))
        self.assertEqual(self.title(), 'Example work')

    def test_approved_work_more_than_the_window_late_is_never_applied(self):
        identity = self.scheduled(60)
        self.move_on(65)
        # Inside the window it still runs.
        self.assertEqual(self.signoffs.sweep_schedule(), 0)
        self.move_on(10)
        # More than ten minutes past its time it ends failed, and the next pass leaves it alone.
        self.assertEqual(self.signoffs.sweep_schedule(), 1)
        row = self.signoff(identity)
        self.assertEqual((row['state'], row['error']['code'], row['error']['retryable']), ('failed', 'run_window_missed', False))
        self.assertEqual(self.signoffs.run_pending(), 0)
        self.assertEqual((self.signoff(identity)['state'], self.title()), ('failed', 'Example work'))

    def test_a_restart_after_a_long_stop_ends_stale_work_before_it_applies_anything(self):
        self.policy.modes['tasks_update'] = 'signoff'
        pending = self.scheduled(30)
        approved = self.scheduled(30)
        self.assertEqual(self.decide(approved, 'approve').status, 'accepted')
        self.move_on(180)
        # Starting the service sweeps first: nothing is applied, both stale rows end.
        self.signoffs.start()
        self.addCleanup(self.signoffs.stop)
        self.assertEqual((self.signoff(pending)['error']['code'], self.signoff(approved)['error']['code']),
                         ('approval_too_late', 'run_window_missed'))
        self.assertEqual(self.title(), 'Example work')

    def test_a_waiting_proposal_is_cancelled_by_the_owner_the_proposer_or_the_coordinator(self):
        proposer = self.add_agent()
        coordinator = self.add_agent('ordubashy', coordinator=True)
        stranger = self.add_agent()
        identities = []
        for _ in range(3):
            result = self.rename(run_at=self.at(60), as_principal=proposer)
            self.assertEqual(result.status, 'accepted', result.error)
            identities.append(plain(result.data)['signoff']['id'])
        for who, canceller, code in (('owner', None, 'cancelled_by_owner'),
                                     ('the proposer', proposer, 'cancelled_by_proposer'),
                                     ('the coordinator', coordinator, 'cancelled_by_coordinator')):
            identity = identities.pop(0)
            result = self.cancel(identity, as_principal=canceller, note='Not this week after all.')
            self.assertEqual(result.status, 'ok', (who, result.error))
            row = self.signoff(identity)
            self.assertEqual((row['state'], row['error']['code']), ('cancelled', code), who)
            self.assertFalse(row['error']['retryable'])
            self.assertIn('Not this week after all.', json.dumps(self.ok('signoffs_notes_list', {'signoff_id': identity})))
        self.assertEqual(self.title(), 'Example work')
        # Only the three may cancel: another agent is refused and the row still waits.
        other = self.rename(run_at=self.at(60), as_principal=proposer)
        other_id = plain(other.data)['signoff']['id']
        refused = self.cancel(other_id, as_principal=stranger)
        self.assertEqual((refused.status, refused.error['code']), ('error', 'forbidden'))
        self.assertEqual(self.signoff(other_id)['state'], 'approved')

    def test_only_approved_work_still_waiting_can_be_cancelled(self):
        self.policy.modes['tasks_update'] = 'signoff'
        pending = self.scheduled(60)
        self.assertEqual(self.cancel(pending).error['code'], 'stale_signoff')
        unscheduled = plain(self.rename().signoff)['id']
        self.assertEqual(self.decide(unscheduled, 'approve').status, 'accepted')
        self.assertEqual(self.cancel(unscheduled).error['code'], 'stale_signoff')
        waiting = self.scheduled(60)
        self.assertEqual(self.decide(waiting, 'approve').status, 'accepted')
        self.move_on(61)
        result = self.cancel(waiting)
        self.assertEqual(result.error['code'], 'stale_signoff')
        self.assertIn('waiting', result.error['message'])

    def event_titles(self, identity):
        with self.db.read() as uow:
            return [row[0] for row in uow.connection.execute(
                "SELECT summary FROM inbox_events WHERE source_type='signoffs' AND source_id=? ORDER BY id", (identity,))]

    def test_the_proposer_is_told_of_every_schedule_change_with_its_cause(self):
        proposer = self.add_agent()
        self.policy.modes['tasks_update'] = 'signoff'
        ran = self.scheduled(60, as_principal=proposer)
        too_late = self.scheduled(60, as_principal=proposer)
        self.assertEqual(self.decide(ran, 'approve').status, 'accepted')
        self.move_on(61)
        self.signoffs.run_pending()
        self.move_on(120)
        self.signoffs.sweep_schedule()
        self.assertEqual((self.signoff(ran)['state'], self.signoff(too_late)['state']), ('applied', 'cancelled'))
        titles = ' | '.join(self.event_titles(ran))
        self.assertIn('approved in advance for', titles)
        self.assertIn('ran at its scheduled time', titles)
        late = ' | '.join(self.event_titles(too_late))
        self.assertIn('too late, its time passed before approval', late)
        # Whoever asked for the work hears it; the events are the proposer's.
        with self.db.read() as uow:
            recipients = {row[0] for row in uow.connection.execute(
                "SELECT DISTINCT d.agent_id FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id "
                "WHERE e.source_type='signoffs' AND e.source_id=?", (ran,))}
        self.assertEqual(recipients, {proposer})

    def test_the_agent_s_compact_list_rows_carry_the_run_time_and_the_outcome_word(self):
        from qorqut.transport.mcp_presentation import present
        too_late = self.scheduled(30)
        ran = self.scheduled(60)
        self.move_on(61)
        self.signoffs.run_pending()
        listed = present('signoffs_list', self.ok('signoffs_list', {}))
        rows = {row['id']: row for row in (listed.get('data') or listed)['items']}
        self.assertEqual((rows[ran]['run_at'] is not None, rows[ran]['schedule']['state']), (True, 'ran'))
        self.assertEqual(rows[too_late]['run_at'] is not None, True)
        self.assertIn(rows[too_late]['schedule']['state'], ('expired', 'too_late'))

    def test_the_owner_s_cancel_note_reaches_the_proposer_in_its_event(self):
        proposer = self.add_agent()
        noted = self.scheduled(60, as_principal=proposer)
        plain_word = self.scheduled(60, as_principal=proposer)
        self.assertEqual(self.cancel(noted, note='Please propose it for tomorrow at nine.').status, 'ok')
        self.assertEqual(self.cancel(plain_word).status, 'ok')
        # The owner's reason is in the proposer's own event, after the cause; without a note the words are as before.
        different = self.event_titles(noted)
        self.assertTrue(any('cancelled by the owner before its time: Please propose it for tomorrow at nine.' in title
                            for title in different), different)
        self.assertTrue(any(title.endswith('cancelled by the owner before its time') for title in self.event_titles(plain_word)))
        self.assertNotIn('Please propose it for tomorrow at nine.', ' '.join(self.event_titles(plain_word)))

    def test_the_list_filter_reads_scheduled_work_soonest_first_and_pages_by_its_time(self):
        later_work = self.scheduled(120)
        sooner_work = self.scheduled(60)
        listed = self.ok('signoffs_list', {'scheduled': True})['items']
        self.assertEqual([item['id'] for item in listed], [sooner_work, later_work])
        self.assertEqual([(item['schedule']['state'], item['schedule']['needs_approval'],
                           item['schedule']['approved_by_policy']) for item in listed],
                         [('waiting', False, True), ('waiting', False, True)])
        self.assertEqual(self.ok('signoffs_list', {'scheduled': False})['items'], [])
        page = self.ok('signoffs_list', {'scheduled': True, 'limit': 1})
        self.assertTrue(page['has_more'])
        rest = self.ok('signoffs_list', {'scheduled': True, 'limit': 1, 'cursor': page['next_cursor']})
        self.assertEqual([item['id'] for item in rest['items']], [later_work])
        # A cursor of the ordinary browse order is not this query's.
        browse = self.ok('signoffs_list', {'limit': 1})['next_cursor']
        refused = self.invoke('signoffs_list', {'scheduled': True, 'cursor': browse})
        self.assertEqual((refused.status, refused.error['code']), ('error', 'validation_error'))

    def test_each_row_says_what_its_run_time_came_to(self):
        ran = self.scheduled(60)
        self.move_on(61)
        self.signoffs.run_pending()
        cancelled = self.scheduled(60)
        self.assertEqual(self.cancel(cancelled).status, 'ok')
        self.policy.modes['tasks_update'] = 'signoff'
        too_late = self.scheduled(30)
        missed = self.scheduled(60)
        self.assertEqual(self.decide(missed, 'approve').status, 'accepted')
        self.assertEqual((self.signoff(missed)['schedule']['needs_approval'],
                          self.signoff(missed)['schedule']['approved_by_policy']), (False, False))
        self.move_on(31)
        self.signoffs.sweep_schedule()
        self.move_on(60)
        self.signoffs.sweep_schedule()
        outcomes = {item['id']: item['schedule']['state'] for item in self.ok('signoffs_list', {'scheduled': True})['items']}
        self.assertEqual(outcomes, {ran: 'ran', cancelled: 'cancelled', too_late: 'too_late', missed: 'expired'})

    def context_of(self, identity):
        return self.policy.context_for(identity)

    def principal_of(self, identity):
        return Principal(identity, self.kinds.get(identity, 'agent'))

    def test_the_start_section_shows_this_agent_s_waiting_work_and_the_coordinator_sees_everyone_s(self):
        self.addCleanup(local_time.set_agent_timezone, None)
        local_time.set_agent_timezone('America/Puerto_Rico')
        proposer = self.add_agent()
        other = self.add_agent()
        coordinator = self.add_agent('ordubashy', coordinator=True)
        soon = plain(self.rename(run_at=self.at(60), as_principal=proposer).data)['signoff']
        late = plain(self.rename(run_at=self.at(180), as_principal=proposer).data)['signoff']
        plain(self.rename(run_at=self.at(90), as_principal=other).data)
        section = ScheduledWork(NS(application=self.app)).startup(self.principal_of(proposer),
                                                                 self.context_of(proposer))
        lines = section.splitlines()
        self.assertEqual(lines[0], 'SCHEDULED WORK WAITING (times in America/Puerto_Rico time):')
        # Own work only, soonest first, each with its local time and its waiting state.
        self.assertEqual(len(lines), 4)
        # The date is the owner's, not UTC's: they differ for a few hours each evening.
        self.assertIn(local_time.local_date(self.at(60), ZoneInfo('America/Puerto_Rico')), lines[1])
        self.assertIn('approved, runs at its time', lines[1])
        self.assertIn(local_time.local_date(self.at(180), ZoneInfo('America/Puerto_Rico')), lines[2])
        self.assertIn('Tasks Update', lines[1])
        self.assertNotIn('proposed by', section)
        # The coordinator sees every agent's waiting work, marked as another agent's.
        everyone = ScheduledWork(NS(application=self.app)).startup(self.principal_of(coordinator),
                                                                   self.context_of(coordinator))
        self.assertEqual(len(everyone.splitlines()), 5)
        self.assertIn('proposed by', everyone)
        for identity in (soon['id'], late['id']):
            self.assertEqual(self.cancel(identity, as_principal=proposer).status, 'ok')
        self.assertEqual(ScheduledWork(NS(application=self.app)).startup(self.principal_of(proposer),
                                                                        self.context_of(proposer)), '')

    def test_the_app_keeps_the_last_browser_zone_for_agent_text(self):
        from qorqut.dashboard_preferences import apply_browser_timezone, browser_timezone
        self.addCleanup(local_time.set_agent_timezone, None)
        runtime = self.root / 'runtime'
        self.assertEqual(browser_timezone(runtime), {'timezone': None, 'effective': local_time.current_timezone()})
        self.assertEqual(browser_timezone(runtime, {'timezone': 'Europe/Berlin'})['timezone'], 'Europe/Berlin')
        self.assertEqual(local_time.agent_label(), 'Europe/Berlin time')
        # A restart keeps the last zone the browser reported.
        local_time.set_agent_timezone(None)
        apply_browser_timezone(runtime)
        self.assertEqual(local_time.agent_label(), 'Europe/Berlin time')
        with self.assertRaises(DomainError):
            browser_timezone(runtime, {'timezone': 'Nowhere/Nope'})
        # Settings > Timezone still governs stored dates: the agent zone is a separate value.
        self.assertNotEqual(local_time.current_timezone(), 'Europe/Berlin')

    def test_a_task_waits_while_its_approval_waits_and_moves_on_when_the_item_ran(self):
        self.policy.modes['tasks_update'] = 'signoff'
        task = self.task()
        identity = self.scheduled(60)
        self.ok('signoffs_source_link', {'source': {'type': 'task', 'id': task['id']}, 'signoff_id': identity})
        self.assertEqual(self.task()['status'], 'needs_input')
        self.assertEqual(self.decide(identity, 'approve').status, 'accepted')
        waiting = self.task()
        self.assertEqual((waiting['status'], waiting['paused'], waiting['input_needed']), ('waiting', True, False))
        self.assertEqual(waiting['input_requests'][0]['id'], identity)
        self.assertTrue(waiting['input_requests'][0]['waiting'])
        self.move_on(61)
        self.signoffs.run_pending()
        # The item ran: the Task is back to its own work status, with no input need left.
        self.assertEqual((self.task()['status'], self.task()['input_needed'], self.task()['paused']),
                         ('working', False, False))

    def test_the_owner_queue_keeps_waiting_ran_and_yellow_scheduled_work(self):
        # "Today" is the owner's day: pin the zone and start the clock early in tomorrow's day, so the run times
        # 20 to 45 minutes on never cross midnight whatever hour the test runs.
        self.addCleanup(local_time.set_agent_timezone, None)
        local_time.set_agent_timezone('UTC')
        tomorrow = datetime.fromisoformat(self.now.replace('Z', '+00:00')).date() + timedelta(days=1)
        self.now = f'{tomorrow.isoformat()}T08:00:00.000000Z'
        self.policy.modes['tasks_update'] = 'signoff'
        too_late = self.scheduled(45)
        self.policy.modes.pop('tasks_update')
        this_policy = self.scheduled(20, as_principal=self.add_agent())
        waiting = self.scheduled(30)
        with self.db.read() as uow:
            rows = self.signoffs.notifications.scheduled_rows(self.ctx, uow)
            today = self.signoffs.notifications.scheduled_today(self.ctx, uow)
        # The proposal still to approve is an ordinary decision and is not in this list; the approved ones are.
        self.assertEqual([row['id'] for row in rows], [this_policy, waiting])
        self.assertEqual([item['id'] for item in today], [this_policy, waiting])
        self.assertEqual(today[0]['state'], 'waiting')
        for row in rows:
            candidate = scheduled_candidate(row)
            # A waiting row is not something to read: it stays in the queue until it runs or is cancelled.
            self.assertEqual((candidate['to_read'], candidate['yellow'], candidate['urgent']), (False, False, False))
            self.assertIn(':%s' % row['schedule']['state'], candidate['id'])
        # One that ran is to read, at its own stage key.
        self.move_on(21)
        self.signoffs.run_pending()
        with self.db.read() as uow:
            rows = self.signoffs.notifications.scheduled_rows(self.ctx, uow)
        ran = scheduled_candidate(next(row for row in rows if row['id'] == this_policy))
        self.assertEqual((ran['to_read'], ran['yellow'], ran['urgent']), (True, False, False))
        self.assertTrue(ran['id'].endswith(':ran'))
        # One whose time passed before anyone approved it is yellow alone; one whose window was missed is yellow and urgent.
        self.move_on(30)
        self.assertEqual(self.signoffs.sweep_schedule(), 2)
        with self.db.read() as uow:
            rows = self.signoffs.notifications.scheduled_rows(self.ctx, uow)
        states = {row['id']: scheduled_candidate(row) for row in rows}
        self.assertEqual((states[too_late]['to_read'], states[too_late]['yellow'], states[too_late]['urgent']),
                         (False, True, False))
        self.assertEqual((states[waiting]['yellow'], states[waiting]['urgent']), (True, True))

    def test_a_task_waits_while_a_job_has_not_run_and_moves_on_when_it_completed(self):
        task = self.task()
        self.policy.modes['tasks_update'] = 'signoff'
        identity = self.scheduled(60)
        self.ok('signoffs_source_link', {'source': {'type': 'task', 'id': task['id']}, 'signoff_id': identity})
        self.assertEqual(self.decide(identity, 'approve').status, 'accepted')
        self.policy.modes.pop('tasks_update')
        queued = {'scheduled': True, 'state': 'queued', 'job_id': new_id(), 'expire_at': self.at(70)}
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE signoffs SET state='applied', execution_json=? WHERE id=?",
                                   (json.dumps(queued), identity))
        waiting = self.task()
        self.assertEqual((waiting['status'], waiting['paused'], waiting['input_needed']), ('waiting', True, False))
        self.assertEqual((waiting['input_requests'][0]['waiting'], waiting['input_requests'][0]['needs_approval']),
                         (True, False))
        # The job completed: the work really ran, so the Task goes back to its own work status.
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE signoffs SET execution_json=? WHERE id=?",
                                   (json.dumps({**queued, 'state': 'completed'}), identity))
        self.assertEqual((self.task()['status'], self.task()['input_needed']), ('working', False))

    def test_the_summary_names_what_still_waits_to_run_today_in_the_owner_zone(self):
        from zoneinfo import ZoneInfo
        self.addCleanup(local_time.set_agent_timezone, None)
        self.policy.modes['tasks_update'] = 'signoff'
        still_to_approve = self.scheduled(60)
        self.policy.modes.pop('tasks_update')
        ready = self.scheduled(23 * 60)
        for zone in ('Pacific/Kiritimati', 'Etc/GMT+12'):
            local_time.set_agent_timezone(zone)
            with self.db.read() as uow:
                items = self.signoffs.notifications.scheduled_today(self.ctx, uow)
            now = local_time.local(self.signoffs.clock(), ZoneInfo(zone)).date()
            at = local_time.local(self.signoff(ready)['run_at'], ZoneInfo(zone)).date()
            self.assertEqual([item['id'] for item in items], [ready] if at == now else [], zone)
        self.assertNotIn(still_to_approve, [item['id'] for item in items])
        # Once it ran it is not scheduled to run any more.
        local_time.set_agent_timezone('UTC')
        self.move_on(24 * 60)
        self.signoffs.run_pending()
        with self.db.read() as uow:
            self.assertEqual(self.signoffs.notifications.scheduled_today(self.ctx, uow), [])

    def test_an_agent_starting_in_another_project_still_sees_its_own_waiting_work(self):
        proposer = self.add_agent()
        other_project = new_id()
        with self.db.transaction() as uow:
            uow.repository('projects').insert({'id': other_project, 'name': 'Other project', 'slug': 'other',
                                               'workspace': 'other'})
        plain(self.rename(run_at=self.at(60), as_principal=proposer).data)
        # The agent may work in both projects; its start session is in the other one.
        both = replace(self.ctx, allowed_project_ids=frozenset({self.project, other_project}))
        self.policy.context_for = lambda principal_id, project_id=None, review_project_id=None, **_: replace(
            both, principal=Principal(principal_id, self.kinds.get(principal_id, 'agent')),
            profile_revision=self.revisions.get(principal_id),
            project_id=project_id, review_project_id=review_project_id)
        start = self.policy.context_for(proposer, project_id=other_project, review_project_id=other_project)
        section = ScheduledWork(NS(application=self.app)).startup(Principal(proposer, 'agent'), start)
        self.assertIn('Tasks Update', section)

    def test_an_ending_that_needs_the_owner_raises_the_urgent_mark_and_one_delivery(self):
        self.policy.modes['tasks_update'] = 'signoff'
        too_late = self.scheduled(20)
        self.policy.modes.pop('tasks_update')
        missed = self.scheduled(20)
        self.assertEqual(self.decide(missed, 'approve').status, 'accepted')
        self.move_on(31)
        self.assertEqual(self.signoffs.sweep_schedule(), 2)
        with self.db.read() as uow:
            marks = {row['signoff_id']: dict(row) for row in uow.connection.execute(
                'SELECT * FROM signoff_attention WHERE signoff_id IN (?,?)', (too_late, missed))}
            rows = {row['id']: row for row in self.signoffs.notifications.scheduled_rows(self.ctx, uow)}
            deliveries = self.signoffs.notifications.deliveries_in(self.ctx, uow)
        # One that never ran needs the owner at once: the existing urgent mark and one individual delivery.
        self.assertEqual(marks[missed]['urgent'], 1)
        self.assertEqual(marks[missed]['reason'], 'It did not run at its scheduled time.')
        self.assertTrue(scheduled_candidate(rows[missed])['urgent'])
        self.assertIn(missed, [item['id'] for delivery in deliveries['items'] for item in delivery['items']])
        # Too late is yellow alone: no urgent mark, no notice.
        self.assertEqual(marks.get(too_late, {}).get('urgent', 0), 0)
        self.assertNotIn(too_late, [item['id'] for delivery in deliveries['items'] for item in delivery['items']])
        self.assertFalse(scheduled_candidate(rows[too_late])['urgent'])

    def test_a_read_a_past_time_and_an_unschedulable_operation_are_refused(self):
        self.policy.modes['tasks_update'] = 'signoff'
        reads = self.invoke('tasks_get', {'task_id': 'work'}, run_at=later())
        self.assertEqual((reads.status, reads.error['code']), ('error', 'validation_error'))
        self.assertIn('read call', reads.error['message'])
        past = self.rename(run_at=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec='seconds'))
        self.assertEqual((past.status, past.error['code']), ('error', 'validation_error'))
        self.assertIn('future', past.error['message'])
        no_offset = self.rename(run_at='2030-01-01T09:00:00')
        self.assertEqual((no_offset.status, no_offset.error['code']), ('error', 'validation_error'))
        self.assertIn('offset', no_offset.error['message'])
        # A call that stages no proposal has nothing to wait with.
        unsupported = self.invoke('signoffs_list', {}, run_at=later())
        self.assertEqual((unsupported.status, unsupported.error['code']), ('error', 'validation_error'))
        self.assertEqual(self.title(), 'Example work')


if __name__ == '__main__':
    unittest.main()