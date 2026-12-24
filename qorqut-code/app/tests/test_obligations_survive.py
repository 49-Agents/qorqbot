"""Owner obligations survive a restart and a lost conversation; the start text keeps the rules the owner asked to keep."""
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest

from qorqut.bootstrap import preparation
from qorqut.composition.assembly import host_assembly
from qorqut.inbox.private_conversations import PrivateConversations
from qorqut.inbox.service import InboxService
from qorqut.service.changes import ChangeFeed
from qorqut.signoffs.ports import HostExecution, HostInputSources, HostPeers, HostReferences, HostTasks
from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import new_id, plain
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.records.resources import READ_OPERATIONS, RelatedResources
from qorqut_operations.signoffs import ABSENT, SignoffPorts
from qorqut_operations.signoffs.service import SignoffService
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.tasks import TaskOperations, TaskPorts
from qorqut_operations.tasks.outcomes import SETTLED
import test_signoff_sources as sources
import test_signoff_submissions as submissions

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from replay import driver  # noqa: E402

QUESTION = {'title': 'Which copy?', 'kind': 'question', 'selection_mode': 'none', 'notes_required': True,
            'explanation': 'Which copy should be sent?'}
REQUESTS = [{'kind': 'request', 'text': 'Book the venue for the March review'},
            {'kind': 'request', 'text': 'Send the lease'}]


class SurvivalTests(unittest.TestCase):
    setUp = submissions.SubmissionTests.setUp
    agent = submissions.SubmissionTests.agent
    coordinator = submissions.SubmissionTests.coordinator
    post = submissions.SubmissionTests.post
    posted = submissions.SubmissionTests.posted
    respond = submissions.SubmissionTests.respond
    inbox_result = submissions.SubmissionTests.inbox_result
    item = submissions.SubmissionTests.item
    submit = submissions.SubmissionTests.submit
    read_submission = submissions.SubmissionTests.read_submission
    handle_op = submissions.SubmissionTests.handle_op
    ok = submissions.SubmissionTests.ok
    claimed = submissions.SubmissionTests.claimed
    track = submissions.SubmissionTests.track
    records = submissions.SubmissionTests.records

    def restart(self):
        """Close the database and build every service anew over the same file, keeping nothing held in memory."""
        self.db.close()
        self.db = Database(self.root / 'state.sqlite', assembly=host_assembly(ChangeFeed())).open_existing()
        self.addCleanup(self.db.close)
        ports = SignoffPorts(execution=HostExecution(), peers=HostPeers(), tasks=HostTasks(),
                             references=HostReferences(), platform=ABSENT, email=ABSENT, management=ABSENT,
                             focus=ABSENT, sources=HostInputSources())
        self.signoffs = SignoffService(self.db, ports, locks=LockPaths.under(self.root / 'locks'))
        self.registry = OperationRegistry()
        self.app = Application(self.db, self.registry, policy=self.policy, signoffs=self.signoffs)
        self.signoffs.bind(self.app)
        noop = sources.noop
        lookup = NS(resource=noop, resolve=noop, relationship_item=noop, fingerprint=noop)
        items = ItemResolver(self.app, [ItemContribution('test', ('task',), lookup)],
                             candidates=NS(candidates=lambda *_: []))
        task_ports = TaskPorts(
            assignees=NS(protect=noop, owner_directed=lambda *_: False, worker_excluded=lambda *_: False),
            references=NS(types=(), host_types=(), resolve=noop, derived=noop),
            routing=NS(routes=lambda *_: ((), ()), snooze_routes=lambda *_: ()))
        self.tasks = TaskOperations(self.app, items, task_ports)
        for contribution in (self.signoffs.contribution(), self.tasks.contribution()):
            for entry in contribution.entries:
                self.registry.declare(entry)
            for descriptor in contribution.descriptors:
                self.registry.register(descriptor)
        self.app.private_conversations = PrivateConversations(NS(app=self.app, domains=NS(tasks=self.tasks)))
        host = NS(read_special=lambda *args: None, project_special=lambda *args: None)
        related = RelatedResources(self.app, NS(), host=host, read_operations=READ_OPERATIONS)
        self.inbox = InboxService(self.app, NS(related=related)).register()
        self.registry.freeze()

    def read(self, name, **args):
        return self.ok(self.app.invoke(self.worker, name, {'scope': 'global', **args}))

    def test_cold_start_finds_the_reopened_input_from_the_inbox_alone(self):
        signoff, submission, generation = self.claimed('Book the venue for the March review and send the lease.')
        clauses = self.ok(self.handle_op('resolve', signoff, submission, generation=generation,
                                         clauses=REQUESTS))['submission']['processing']['clauses']
        follow_up = self.posted(self.worker, key='which-copy', form=QUESTION)
        tracked = self.track(signoff, submission, generation, clauses[0])
        waiting = {'clause_id': clauses[1]['id'], 'kind': 'waiting',
                   'ref': {'type': 'signoff', 'id': follow_up['id']}}
        self.ok(self.handle_op('handle', signoff, submission, generation=generation, dispositions=[tracked, waiting]))
        before = self.records()

        self.restart()
        self.ok(self.app.invoke(self.worker, 'signoffs_input_cancel',
                                {'scope': 'global', 'signoff_id': follow_up['id']}, {'idempotency_key': new_id()}))

        # From here on only what inbox_list and the later answers return is used.
        items = plain(self.inbox_result().data)['items']
        [pending] = [item for item in items if item.get('submission_status') == 'pending']
        [ended] = [item for item in items if item['event_type'] == 'dependency_ended']
        self.assertEqual(ended['source_id'], pending['source_id'])
        processing = self.read('signoffs_get', signoff_id=pending['source_id'],
                               submission_id=pending['submission_id'])['submission']['processing']
        self.assertEqual(processing['status'], 'pending')
        first, second = processing['dispositions']
        self.assertEqual([clause['text'] for clause in processing['clauses']], [clause['text'] for clause in REQUESTS])
        self.assertEqual(first, tracked)
        self.assertEqual((second['clause_id'], second['kind'], second['was']),
                         (processing['clauses'][1]['id'], 'reopened', waiting))

        task = self.read('tasks_get', task_id=first['ref']['id'])['task']
        self.assertNotIn(task['status'], ('done', 'cancelled'))
        [outcome] = task['outcomes']
        self.assertNotIn(outcome['state'], SETTLED)
        after = self.records()
        self.assertEqual(after, before)
        self.assertEqual((len(after['task_outcomes']), len(after['signoff_submission_tasks'])), (1, 1))
        self.assertEqual([row['id'] for row in after['tasks'] if row['title'] == REQUESTS[0]['text']], [task['id']])

    def test_interrupted_handling_is_finished_after_a_restart_without_a_second_task(self):
        self.signoffs.clock = lambda: '2000-01-01T00:00:00.000000Z'    # so the first lease is over after the restart
        signoff, submission, first_generation = self.claimed('Book the venue for the March review and send the lease.')
        clauses = self.ok(self.handle_op('resolve', signoff, submission, generation=first_generation,
                                         clauses=REQUESTS))['submission']['processing']['clauses']
        tasks_at_start = len(self.records()['tasks'])
        first = self.track(signoff, submission, first_generation, clauses[0])
        interrupted = self.records()

        self.restart()
        claim = self.ok(self.handle_op('claim', signoff, submission, handler_version='second'))['submission']
        generation = claim['processing']['generation']
        self.assertEqual(generation, first_generation + 1)

        def state():
            return self.records(), self.read_submission(signoff, submission['id'])['processing']

        unchanged = state()
        late = self.handle_op('track', signoff, submission, generation=first_generation, clause_id=clauses[1]['id'],
                              title=clauses[1]['text'], evidence_key='test:late',
                              evidence_requirement='Verified result', next_check_at='2030-01-01T00:00:00.000000Z')
        self.assertEqual(late.status, 'error')
        self.assertEqual(late.error['code'], 'stale_submission_claim', late.error)
        self.assertEqual(state(), unchanged)

        resolved = self.ok(self.handle_op('resolve', signoff, submission, generation=generation,
                                          clauses=REQUESTS))['submission']['processing']['clauses']
        self.assertEqual(resolved, clauses)
        dispositions = [self.track(signoff, submission, generation, clause) for clause in resolved]
        self.assertEqual(dispositions[0], first)
        handled = self.ok(self.handle_op('handle', signoff, submission, generation=generation,
                                         dispositions=dispositions))['submission']['processing']
        self.assertEqual((handled['status'], handled['dispositions']), ('handled', dispositions))
        after = self.records()
        self.assertEqual(len(after['tasks']), tasks_at_start + 2)
        self.assertEqual((len(after['task_outcomes']), len(after['signoff_submission_tasks'])), (2, 2))
        for table, rows in interrupted.items():
            for row in rows:
                self.assertIn(row, after[table])


class StartTextTests(unittest.TestCase):
    """What a seeded installation writes into Ordubashy's folder, read from the projection preparation writes."""

    @classmethod
    def setUpClass(cls):
        try:
            installation = driver.start()
        except driver.DriverUnavailable as missing:
            raise unittest.SkipTest(str(missing)) from None
        cls.addClassCleanup(installation.close)
        resolver = installation.runtime.resolver
        config = resolver.resolve_agent_config(driver.actor_for(installation, 'ordubashy').principal)
        cls.files = preparation.build_projection(resolver, config, registration_id=new_id(),
                                                 endpoint='http://127.0.0.1:1096', interpreter=sys.executable).files

    def flat(self, path):
        return ' '.join(self.files[path].decode().split())

    def test_ordubashy_is_told_to_start_his_own_work_in_the_same_turn(self):
        self.assertIn('Do your own work when you take it on: start it in the same turn', self.flat('AGENTS.md'))

    def test_the_delivered_calendar_skill_keeps_both_overlap_rules(self):
        skills = [path for path in self.files if path.endswith('calendar/SKILL.md')]
        self.assertEqual({path.split('/')[0] for path in skills}, {'.claude', '.agents'}, skills)
        for path in skills:
            with self.subTest(path=path):
                text = self.flat(path)
                self.assertIn('clash only when both need the owner there', text)
                self.assertIn('Raise a real clash once', text)
                self.assertIn('Do not raise one the owner has already answered', text)


if __name__ == '__main__':
    unittest.main()
