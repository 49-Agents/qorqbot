"""The per-clause rules of ``inbox_resolve``, over the real Signoff, Task, outcome, Action and background send paths."""
from dataclasses import replace
from types import SimpleNamespace as NS
import unittest
from unittest import mock

import slack_runtime  # noqa: F401  (puts the Slack extension on the path)
import private_thread_runtime
from slack_runtime import Env
import test_signoff_submissions as submissions

from qorqut.composition.catalog import builtin_registry
from qorqut.domains.clause_rules import ClauseRules, check_evidence
from qorqut.extensions import select
from qorqut.intake_contracts import (AnswerItem, BlockerItem, DependencyItem, Evidence, ResultItem, TrackItem)
from qorqut.native_chat import projection, store
from qorqut_operations.actions.operations import ActionOperations
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.background import BackgroundService
from qorqut_operations.contracts import new_id, plain
from qorqut_operations.records import public_ids
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.tasks.outcomes import record_verified
from qorqut_slack.extension import Slack

LATER = '2030-01-01T00:00:00.000000Z'
FUTURE = '2031-01-01T00:00:00.000000Z'
PAST = '2000-01-01T00:00:00.000000Z'


def evidence(kind, identity):
    return Evidence(kind=kind, id=identity)


def fields(**changes):
    return {'clause': 'c1', 'task_id': 'work', 'description': 'Send the lease', 'evidence_requirement': 'Read it back',
            'next_actor_id': 'someone', 'next_check_at': LATER, **changes}


def waiting(ref_type, ref_id, **changes):
    return DependencyItem(kind='dependency', ref={'type': ref_type, 'id': ref_id}, **fields(**changes))


class ClauseRuleTests(unittest.TestCase):
    setUp_submissions = submissions.SubmissionTests.setUp
    agent = submissions.SubmissionTests.agent
    coordinator = submissions.SubmissionTests.coordinator
    post = submissions.SubmissionTests.post
    posted = submissions.SubmissionTests.posted
    respond = submissions.SubmissionTests.respond
    submit = submissions.SubmissionTests.submit
    read_submission = submissions.SubmissionTests.read_submission
    handle_op = submissions.SubmissionTests.handle_op
    ok = submissions.SubmissionTests.ok
    claimed = submissions.SubmissionTests.claimed

    def setUp(self):
        self.setUp_submissions()
        actions = ActionOperations(self.app, self.tasks.note_references(), tasks=self.tasks,
                                   on_revision=lambda *_: new_id())
        contribution = actions.contribution()
        # The shared fixture's registry is frozen: the same operations again, with the Action ones beside them.
        registry = OperationRegistry(self.registry.entries())
        for descriptor in self.registry.installed():
            registry.register(descriptor)
        for entry in contribution.entries:
            registry.declare(entry)
        for descriptor in contribution.descriptors:
            registry.register(descriptor)
        self.app.registry = self.registry = registry

    # -- helpers ---------------------------------------------------------------------------------------------------

    def call(self, name, args, ctx=None):
        scope = {} if name.startswith('actions_') else {'scope': 'global'}
        result = self.app.invoke(ctx or self.worker, name, {**scope, **args}, {'idempotency_key': new_id()})
        self.assertEqual(result.status, 'ok', result.error)
        return result

    def input(self, notes='Get screenshots and check billing.'):
        """An owner answer on a card that reports on the Task ``work``."""
        signoff, submission, _ = self.claimed(notes)
        return signoff, self.read_submission(signoff, submission['id'])

    def recorded(self, **args):
        """The ID of an Action recorded now, with these arguments of ``actions_record``."""
        return plain(self.call('actions_record', {'text': 'Sent the lease.', 'category': 'global-operational',
                                                  **args}).data)['action']['action_id']

    def edited(self, task_id):
        """The receipt of an edit of this Task."""
        return self.call('tasks_update', {'task_id': task_id, 'changes': {'title': 'Edited ' + new_id()}}).receipt_id

    def judge(self, record, item, **options):
        with self.db.read() as uow:
            return ClauseRules(self.signoffs, self.worker, record, uow, **options).judge(item, None)

    def check(self, item_evidence, **options):
        with self.db.read() as uow:
            return check_evidence(self.signoffs, self.worker, item_evidence, uow, **options)

    def proven(self, record, kind, identity):
        return self.judge(record, ResultItem(kind='result', clause='c1', evidence=evidence(kind, identity)))

    def assert_accepted(self, verdict):
        self.assertEqual((verdict.status, verdict.reasons), ('accepted', ()))

    def assert_missing(self, verdict, *reasons):
        self.assertEqual((verdict.status, verdict.reasons), ('missing', reasons))

    def task(self, title='Other work'):
        return plain(self.call('tasks_create', {'title': title}).data)['task']

    def outcome(self, task_id='work', key='billing'):
        task = plain(self.call('tasks_outcome_add', {'task_id': task_id, 'outcome_key': key, 'description': key,
            'source_ref': 'test:' + key, 'evidence_key': 'test:' + key, 'evidence_requirement': 'Read it back',
            'next_actor_id': self.worker.principal_id, 'next_check_at': LATER}).data)['task']
        return next(item for item in task['outcomes'] if item['outcome_key'] == key)

    def satisfy(self, outcome):
        with self.db.transaction() as uow:
            record_verified(uow, outcome_id=outcome['id'], expected_revision=outcome['revision'],
                evidence_key=outcome['evidence_key'], reference='provider-readback:1',
                recorded_by=self.worker.principal_id)

    def comment(self, task_id='work', **args):
        return plain(self.call('tasks_comment', {'task_id': task_id, 'text': 'The lease was sent.', 'for_owner': True,
                                                 **args}).data)

    def count(self, table):
        with self.db.read() as uow:
            return uow.connection.execute('SELECT count(*) FROM ' + table).fetchone()[0]

    def sql(self, statement, *values):
        with self.db.transaction() as uow:
            uow.connection.execute(statement, values)

    # -- the rules -------------------------------------------------------------------------------------------------

    def test_a_question_without_an_answer_is_refused(self):
        signoff, record = self.input()
        self.assert_missing(self.judge(record, AnswerItem(kind='answer', clause='c1', reply_id=new_id())), 'reply_id')
        relayed = plain(self.call('signoffs_comment', {'signoff_id': signoff['id'], 'text': 'Which one?',
            'relay': {'kind': 'explicit_owner_statement', 'text': 'Which one?'}}).data)['note']
        self.assert_missing(self.judge(record, AnswerItem(kind='answer', clause='c1', reply_id=relayed['id'])), 'reply_id')
        self.assert_missing(self.judge(record, AnswerItem(kind='answer', clause='c1', pending_reply=True)), 'reply_id')

    def test_a_delivery_without_proof_is_refused(self):
        _, record = self.input()
        for kind in ('receipt', 'reply', 'outcome', 'action'):
            self.assert_missing(self.proven(record, kind, 'zzzzzz'), 'evidence')
        bare = plain(self.call('actions_record', {'text': 'Sent the lease.', 'category': 'global-operational'}).data)
        self.assert_missing(self.proven(record, 'action', bare['action']['action_id']), 'evidence')
        comment = self.comment()
        with self.db.read() as uow:
            stored = uow.connection.execute("SELECT id FROM thread_messages WHERE kind='comment'").fetchone()[0]
        self.assertNotIn('receipt_id', comment)
        self.assert_missing(self.proven(record, 'receipt', stored), 'evidence')
        outcome = self.outcome()
        self.call('tasks_outcome_report', {'task_id': 'work', 'outcome_id': outcome['id'],
            'expected_outcome_revision': outcome['revision'], 'evidence_key': outcome['evidence_key'],
            'reference': 'I sent it', 'label': 'worker_reported', 'next_actor_id': self.worker.principal_id,
            'next_check_at': LATER})
        self.assert_missing(self.proven(record, 'outcome', outcome['id']), 'evidence')

    def test_completed_proof_is_accepted_and_an_older_one_refused(self):
        older = self.edited('work')
        signoff, record = self.input()
        self.assert_accepted(self.proven(record, 'receipt', self.edited('work')))
        self.assert_missing(self.proven(record, 'receipt', older), 'evidence')
        outcome = self.outcome()
        self.satisfy(outcome)
        self.assert_accepted(self.proven(record, 'outcome', outcome['id']))

        # Another principal's receipt counts only when they are a Worker of a Task of the request.
        other = self.call('tasks_update', {'task_id': 'work', 'changes': {'title': "The owner's own"}}, ctx=self.ctx).receipt_id
        self.assert_missing(self.proven(record, 'receipt', other), 'evidence')
        link = lambda workers: lambda app, ctx, task_id, uow, **_: NS(read=lambda uow: {'id': task_id, 'project_id': None,
            'status': 'working', 'archived': False, 'worker_ids': workers})
        item = ResultItem(kind='result', clause='c1', evidence=evidence('receipt', other))
        self.assert_accepted(self.judge(record, item, link_task=link([self.owner])))
        self.assert_missing(self.judge(record, item, link_task=link([])), 'evidence')

        # An Action that names an applied Signoff on the request's Task is verified, and none before it is applied.
        self.policy.modes['tasks_update'] = 'signoff'
        proposed = self.app.invoke(self.worker, 'tasks_update', {'scope': 'global', 'task_id': 'work',
            'changes': {'title': 'Lease sent'}}, {'idempotency_key': new_id()})
        self.assertEqual(proposed.status, 'signoff_required', proposed.error)
        row = plain(proposed.signoff)
        action = self.recorded(task_id='work', evidence={'signoff': row['id']})
        self.assert_missing(self.proven(record, 'action', action), 'evidence')
        self.signoffs.review(self.ctx, row['id'], decision='approve', proposal_revision=row['proposal_revision'],
            payload_hash=row['payload_hash'], expected_status_revision=row['status_revision'], idempotency_key=new_id())
        self.signoffs.run_one(row['id'])
        verdict = self.proven(record, 'action', action)
        self.assert_accepted(verdict)
        self.assertFalse(verdict.reported)
        self.assert_missing(self.check(evidence('action', action), not_before=FUTURE), 'evidence')

    def test_work_recorded_as_an_action_counts_when_it_names_the_request(self):
        page = 'https://example.org/lease'
        signoff, record = self.input(f'Put the page online ({page}/) and tell me.')
        with self.db.transaction() as uow:
            card = public_ids.public_for(uow.connection, signoff['id'])
        for named in ({'task_id': 'work'}, {'evidence': {'signoff': card}}, {'evidence': {'request': record['id']}},
                      {'evidence': {'url': page}}):
            with self.subTest(named):
                verdict = self.proven(record, 'action', self.recorded(**named))
                self.assert_accepted(verdict)
                self.assertTrue(verdict.reported)
        other = self.posted(self.worker, key='other', report_task={'id': self.task()['id'], 'project_id': None})
        for named in ({}, {'task_id': self.task('Another')['id']}, {'evidence': {'signoff': other['id']}},
                      {'evidence': {'url': 'https://example.org/other', 'pull_request': '12'}}):
            with self.subTest(named):
                verdict = self.proven(record, 'action', self.recorded(**named))
                self.assert_missing(verdict, 'evidence')
                self.assertIn(f'evidence.request {card}', verdict.why)

    def test_proof_of_other_work_does_not_prove_the_request(self):
        _, record = self.input()
        other = self.task()
        outcome = self.outcome(other['id'], 'other')
        self.satisfy(outcome)
        created = self.call('tasks_create', {'title': 'Order the parts'}).receipt_id
        for kind, identity in (('receipt', self.edited(other['id'])), ('receipt', created), ('outcome', outcome['id'])):
            self.assert_missing(self.proven(record, kind, identity), 'evidence')

        # An Action does not become proof because the unrelated change it names was applied.
        self.policy.modes['tasks_update'] = 'signoff'
        row = plain(self.app.invoke(self.worker, 'tasks_update', {'scope': 'global', 'task_id': other['id'],
            'changes': {'title': 'Edited'}}, {'idempotency_key': new_id()}).signoff)
        self.signoffs.review(self.ctx, row['id'], decision='approve', proposal_revision=row['proposal_revision'],
            payload_hash=row['payload_hash'], expected_status_revision=row['status_revision'], idempotency_key=new_id())
        self.signoffs.run_one(row['id'])
        self.assert_missing(self.proven(record, 'action', self.recorded(evidence={'signoff': row['id']})), 'evidence')

    def test_waiting_without_a_relevant_dependency_is_refused(self):
        signoff, record = self.input()
        question = {'title': 'Which copy?', 'kind': 'question', 'selection_mode': 'none', 'notes_required': True,
                    'explanation': 'Which copy?'}
        pending = self.posted(self.worker, key='which-copy', form=question)
        closed = self.posted(self.worker, key='closed', form=question)
        self.call('signoffs_input_cancel', {'signoff_id': closed['id']})
        done = self.task('Finished')
        self.call('tasks_complete', {'task_id': done['id'], 'status': 'done'}, ctx=self.ctx)
        self.assert_accepted(self.judge(record, waiting('signoff', pending['id'])))
        for ref in (('signoff', signoff['id']), ('signoff', closed['id']), ('task', done['id']), ('task', 'work')):
            self.assert_missing(self.judge(record, waiting(*ref)), 'ref')
        self.assert_accepted(self.judge(record, waiting('task', self.task()['id'])))
        self.assert_missing(self.judge(record, waiting('receipt', 'zzzzzz')), 'ref')

        # A closed Task reads ``needs_input`` while a Signoff is pending on it: ``work_status`` is what counts.
        link = lambda app, ctx, task_id, uow, **_: NS(read=lambda uow: {'id': task_id, 'project_id': None,
            'status': 'needs_input', 'work_status': 'done', 'archived': False, 'worker_ids': []})
        self.assert_missing(self.judge(record, TrackItem(kind='track', **fields()), link_task=link), 'task_id')
        self.assert_missing(self.judge(record, TrackItem(kind='track', **fields(task_id=done['id'], next_check_at=PAST))),
                            'task_id', 'next_check_at')
        self.assert_missing(self.judge(record, BlockerItem(kind='blocker', blocker=' ', **fields())), 'blocker')

        # A bare calendar event ID is accepted only while exactly one readable event has it.
        insert = ('INSERT INTO calendar_event_tasks(connection_id,calendar_id,event_id,task_id,created_by,created_at) '
                  "VALUES('connection',?,'event','work',?,?)")
        self.assert_missing(self.judge(record, waiting('calendar_event', 'event', task_id=None,
                                                       task={'title': 'Meet'})), 'ref')
        self.sql(insert, 'first', self.owner, PAST)
        item = waiting('calendar_event', 'event', task_id=None, task={'title': 'Meet'})
        self.assert_accepted(self.judge(record, item))
        self.sql(insert, 'second', self.owner, PAST)
        self.assert_missing(self.judge(record, item), 'ref')

        self.policy.modes['tasks_get'] = 'deny'
        self.assert_missing(self.judge(record, TrackItem(kind='track', **fields())), 'task_id')

    def test_an_outcome_settled_before_the_ask_does_not_prove_it(self):
        settled = self.outcome(key='last-month')
        self.satisfy(settled)
        _, record = self.input()
        self.assert_missing(self.proven(record, 'outcome', settled['id']), 'evidence')
        fresh = self.outcome(key='today')
        self.satisfy(fresh)
        self.assert_accepted(self.proven(record, 'outcome', fresh['id']))

    def test_a_lost_provider_receipt_is_waited_on_only_while_its_result_is_open(self):
        _, record = self.input()

        def attempt(key, state, principal, task_id=None):
            identity = new_id()
            self.sql('INSERT INTO outbound_attempts(id,channel,target,operation,request_key,content_hash,state,principal_id,'
                     "task_id,created_at,updated_at) VALUES(?,'calendar','t','calendar_event_create',?,'h',?,?,?,?,?)",
                     identity, key, state, principal, task_id, PAST, PAST)
            return self.judge(record, waiting('receipt', identity))

        mine = self.worker.principal_id
        self.assert_accepted(attempt('unknown', 'unknown', mine))
        self.assert_accepted(attempt('running', 'in_flight', mine))
        self.assert_accepted(attempt('readable', 'unknown', self.owner, 'work'))
        self.assert_missing(attempt('unreadable', 'unknown', self.owner), 'ref')
        for state in ('succeeded', 'failed'):
            self.assert_missing(attempt(state, state, mine), 'ref')

    def test_a_same_turn_answer_is_accepted_and_creates_no_task(self):
        signoff, record = self.input()
        tasks = self.count('tasks')
        self.assert_missing(self.judge(record, AnswerItem(kind='answer', clause='c1', reply_id=new_id())), 'reply_id')
        note = plain(self.call('signoffs_comment', {'signoff_id': signoff['id'], 'text': 'The signed one.'}).data)['note']
        self.assert_accepted(self.judge(record, AnswerItem(kind='answer', clause='c1', reply_id=note['id'])))
        self.assert_accepted(self.proven(record, 'reply', note['id']))
        self.assertEqual(self.count('tasks'), tasks)

    def test_another_card_answers_when_it_was_written_for_the_owner_after_the_request(self):
        earlier = self.posted(self.worker, key='earlier')
        signoff, record = self.input()
        report = self.posted(self.worker, key='report')
        question = self.posted(self.worker, key='question', form={'title': 'Which copy?', 'kind': 'question',
            'selection_mode': 'none', 'notes_required': True, 'explanation': 'Which copy?'})
        note = plain(self.call('signoffs_comment', {'signoff_id': question['id'], 'text': 'It is online.'}).data)['note']
        for reply_id in (report['id'], note['id']):
            self.assert_accepted(self.judge(record, AnswerItem(kind='answer', clause='c1', reply_id=reply_id)))
        for reply_id in (signoff['id'], earlier['id'], question['id']):
            verdict = self.judge(record, AnswerItem(kind='answer', clause='c1', reply_id=reply_id))
            self.assert_missing(verdict, 'reply_id')
            self.assertIn('a to-read card', verdict.why)

    def test_check_evidence_works_without_a_record(self):
        other = self.task()
        self.comment('work')
        self.comment(other['id'])
        with self.db.read() as uow:
            replies = dict(uow.connection.execute("SELECT item_id,id FROM thread_messages WHERE kind='comment'"))
        self.assert_accepted(self.check(evidence('reply', replies['work']), task='work', not_before=PAST))
        self.assert_missing(self.check(evidence('reply', replies[other['id']]), task='work'), 'evidence')
        self.assert_missing(self.check(evidence('reply', replies['work'])), 'evidence')
        self.assert_missing(self.check(evidence('reply', replies['work']), task='work', not_before=FUTURE), 'evidence')
        receipt = self.call('tasks_create', {'title': 'Order the parts'}).receipt_id
        self.assert_accepted(self.check(evidence('receipt', receipt)))
        # A Worker's report on an outcome may be an Action, once it names the outcome's Task.
        self.assert_accepted(self.check(evidence('action', self.recorded(task_id='work')), task='work'))
        self.assert_missing(self.check(evidence('action', self.recorded(task_id=other['id'])), task='work'), 'evidence')

    def test_notes_threads_and_chat_take_their_own_replies(self):
        owner, lead = self.owner, self.worker.principal_id
        at, earlier = '2026-11-02T00:00:00.000000Z', '2026-11-01T00:00:00.000000Z'

        def ledger(kind, source_id):
            return {'source_kind': kind, 'source_id': source_id, 'owner_principal_id': owner, 'input_at': at,
                    'project_id': None, 'clauses': [], 'dispositions': None}

        def answer(record, reply_id):
            return self.judge(record, AnswerItem(kind='answer', clause='c1', reply_id=reply_id))

        self.sql("UPDATE installation SET management_coordinator_id=? WHERE id='service'", lead)

        # Chat: a reply of a later native conversation counts.
        asked, replied = (projection.Lineage(lead, 'claude', conversation, 'archive') for conversation in ('one', 'two'))
        turn = asked.turn_id('native_id', 'ask')
        self.sql('INSERT INTO native_owner_turns(id,agent_id,provider,conversation_id,archive_id,identity_kind,identity_key,'
                 'receipt_id,raw_offset,raw_length,occurred_at,indexed_at,chars,via,redacted) '
                 "VALUES(?,?,'claude','one','archive','native_id','ask','receipt',0,1,?,?,1,'typed',0)", turn, lead, at, at)
        with self.db.transaction() as uow:
            for key, when in (('later', LATER), ('before', earlier)):
                store.insert_reply(uow.connection, lineage=replied, kind='native_id', key=key, session_id=None,
                                   receipt_id='receipt', offset=0, length=1, completed_at=when, preview='Yes')
        chat = ledger('owner_chat', 'chat:' + turn)
        self.assert_accepted(answer(chat, 'reply:' + replied.reply_id('native_id', 'later')))
        self.assert_missing(answer(chat, 'reply:' + replied.reply_id('native_id', 'before')), 'reply_id')
        self.assert_accepted(self.judge(chat, AnswerItem(kind='answer', clause='c1', pending_reply=True)))
        self.assert_accepted(answer(chat, self.posted(self.worker, key='chat-report')['id']))

        # Thread: Ordubashy's message in the same private conversation.
        self.sql('INSERT INTO owner_conversations(id,source_key,source_type,source_id,audience,created_at,updated_at) '
                 "VALUES('c','k','task','work','owner_ordubashy',?,?)", at, at)
        for identity, author, role in (('q', owner, 'owner'), ('a', lead, 'coordinator')):
            self.sql('INSERT INTO owner_conversation_messages(id,conversation_id,created_by,author_role,body,created_at) '
                     "VALUES(?,'c',?,?,'text',?)", identity, author, role, LATER)
        thread = ledger('owner_thread', 'thread:q')
        self.assert_accepted(answer(thread, 'thread:a'))
        self.assert_missing(answer(thread, 'thread:q'), 'reply_id')

        # Note: an agent's comment on the record the note is on, or an owner-addressed comment on a linked Task.
        # No tool writes an owner's Task note now; earlier ones are stored like this.
        self.sql('INSERT INTO thread_messages(project_id,id,item_type,item_id,kind,body,author_id,recorder_id,created_at) '
                 "VALUES(NULL,'owner-note','task','work','comment','Which copy?',?,?,?)", owner, owner, at)
        record = ledger('owner_note', 'task-note:owner-note')
        self.assert_missing(answer(record, 'owner-note'), 'reply_id')
        self.comment('work', for_owner=False)
        other = self.task()['id']
        self.comment(other)
        with self.db.read() as uow:
            replies = dict(uow.connection.execute("SELECT item_id,id FROM thread_messages WHERE kind='comment' "
                                                  'AND recorder_id=?', (lead,)))
        self.assert_accepted(answer(record, replies['work']))
        self.assert_accepted(answer(record, replies[other]))


class QueuedSendTests(unittest.TestCase):
    def test_a_queued_send_is_no_proof_until_it_has_completed(self):
        with mock.patch.object(private_thread_runtime, 'builtin_registry',
                                        lambda: builtin_registry(select(instances=[Slack()]))):
            env = Env(self)
        database = env.rt.database
        row = env.propose()
        job = env.approve(row)
        with database.read() as uow:
            receipt = uow.connection.execute("SELECT id FROM public_ids WHERE kind='receipt'").fetchone()[0]

        def check():
            with database.read() as uow:
                return check_evidence(env.rt.signoffs, env.coordinator, evidence('receipt', receipt), uow).status

        self.assertEqual(check(), 'missing')
        env.rt.programs.bind_authority(env.authority)
        BackgroundService(env.rt.application, env.rt.programs, env.authority,
                          locks=LockPaths.under(env.root / 'jobs')).run_one(job['id'])
        self.assertEqual(check(), 'accepted')


if __name__ == '__main__':
    unittest.main()
