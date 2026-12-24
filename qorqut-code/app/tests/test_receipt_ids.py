"""The public receipt ID of a proof write: which answers carry it, what it resolves to, and when a send shows it.

The Task and Action writes run over the real engines and, for the answers an agent reads, the real MCP transport; the send
runs the real Signoff path and background service with a fake Slack. Every value here is invented."""
import asyncio
from types import SimpleNamespace as NS
import unittest
from unittest import mock
from uuid import uuid4

import slack_runtime  # noqa: F401  (puts the Slack extension on the path)
import private_thread_runtime
from slack_runtime import Env
from test_action_task_lookup import Harness
from test_mcp_public_ids import transport

from qorqut.composition.catalog import builtin_registry
from qorqut.extensions import select
from qorqut.transport import batches
from qorqut.transport.mcp_presentation import present
from qorqut_operations.background import BackgroundService
from qorqut_operations.contracts import InvocationOptions, plain
from qorqut_operations.records import public_ids
from qorqut_operations.records.receipt_ids import resolve_receipt_id
from qorqut_operations.storage.locks import LockPaths
from qorqut_slack.extension import Slack


SENT = {'text': 'Sent the founding email.', 'category': 'global-operational'}


def resolved(database, registry, receipt_id):
    with database.read() as uow:
        return resolve_receipt_id(uow.connection, registry, receipt_id)


def receipt_rows(database):
    with database.read() as uow:
        return [tuple(row) for row in uow.connection.execute("SELECT id, target FROM public_ids WHERE kind='receipt'")]


class DirectWriteTests(Harness):
    def write(self, name, arguments, key, **options):
        result = self.call(name, arguments, idempotency_key=key, **options)
        self.assertEqual(result.status, 'ok', result.to_dict())
        return result

    def test_a_proof_write_carries_a_receipt_id_and_a_replay_gives_the_same_one(self):
        key = str(uuid4())
        arguments = {'title': 'Order the parts'}
        first = self.write('tasks_create', arguments, key, project_id=self.alpha)
        self.assertTrue(public_ids.is_public(first.receipt_id), first.to_dict())
        self.assertEqual(first.to_dict()['receipt_id'], first.receipt_id)
        self.assertEqual(self.write('tasks_create', arguments, key, project_id=self.alpha).receipt_id, first.receipt_id)
        self.assertEqual(len(receipt_rows(self.db)), 1)

        found = resolved(self.db, self.registry, first.receipt_id.upper())
        with self.db.read() as uow:
            saved_at = uow.connection.execute('SELECT created_at FROM idempotency_receipts WHERE idempotency_key=?',
                                              (key,)).fetchone()[0]
        self.assertEqual((found.operation_name, found.principal_id, found.project_id, found.saved_at, found.complete,
                          found.state),
                         ('tasks_create', self.agent, self.alpha, saved_at, True, 'applied'))
        self.assertIsNone(resolved(self.db, self.registry, 'zzzzzz'))

    def test_what_only_records_what_the_agent_says_carries_none(self):
        task = self.create(self.alpha)
        before = receipt_rows(self.db)
        comment = self.write('tasks_comment', {'task_id': task['id'], 'text': 'Asked for a quote.'}, str(uuid4()))
        action = self.write('actions_record', SENT, str(uuid4()))
        for result in (comment, action):
            self.assertIsNone(result.receipt_id)
            self.assertNotIn('receipt_id', result.to_dict())
        self.assertEqual(receipt_rows(self.db), before)

    def test_a_key_too_long_for_the_registry_still_writes_replays_and_resolves(self):
        key = 'k' * 200
        arguments = {'title': 'Order the parts'}
        first = self.write('tasks_create', arguments, key, project_id=self.alpha)
        self.assertTrue(public_ids.is_public(first.receipt_id), first.to_dict())
        self.assertEqual(self.write('tasks_create', arguments, key, project_id=self.alpha).receipt_id, first.receipt_id)
        [(identity, target)] = receipt_rows(self.db)
        self.assertLessEqual(len(target), 300)
        self.assertIn('{"sha256":', target)
        found = resolved(self.db, self.registry, identity)
        self.assertEqual((found.operation_name, found.principal_id, found.complete), ('tasks_create', self.agent, True))

    def test_the_agent_reads_it_in_compact_full_and_batch_answers(self):
        client = transport(self.db, self.registry, self.app, self.agent_ctx)
        actor = NS(principal=NS(id=self.agent))

        def arguments(title, **extra):
            return {'title': title, 'project_id': self.alpha, 'idempotency_key': str(uuid4()), **extra}

        for detail in ('compact', 'full'):
            answer = asyncio.run(client._single_result('tasks_create', arguments(f'Order the {detail} parts', response_detail=detail), actor))
            self.assertEqual(answer['status'], 'ok', answer)
            self.assertTrue(public_ids.is_public(answer['receipt_id']), answer)
        entries = {'operations': [
            {'id': 'proof', 'operation': 'tasks_create', 'arguments': arguments('Order the batch parts')},
            {'id': 'word', 'operation': 'actions_record',
             'arguments': {**SENT, 'idempotency_key': str(uuid4())}}]}

        async def admitted():
            return actor

        value = asyncio.run(batches.execute(entries, invoke=client._single_result, authorize=admitted))
        proof, word = (row['result'] for row in value['data']['results'])
        self.assertTrue(public_ids.is_public(proof['receipt_id']), value)
        self.assertEqual(word['status'], 'ok', value)
        self.assertNotIn('receipt_id', word)
        self.assertNotIn('receipt_id', value)


class ApprovedSendTests(unittest.TestCase):
    def test_a_queued_send_shows_no_receipt_id_and_a_completed_one_shows_it(self):
        with mock.patch.object(private_thread_runtime, 'builtin_registry',
                               lambda: builtin_registry(select(instances=[Slack()]))):
            env = Env(self)
        app, database = env.rt.application, env.rt.database
        row = env.propose()
        job = env.approve(row)

        def read():
            result = env.invoke('signoffs_get', {'signoff_id': row['id'], 'scope': 'global'}, env.owner)
            self.assertEqual(result.status, 'ok', result.to_dict())
            self.assertIsNone(result.receipt_id)
            return result.to_dict()

        [(identity, target)] = receipt_rows(database)
        self.assertEqual(target, row['id'])
        with database.read() as uow:
            self.assertNotEqual(public_ids.registered(uow.connection, row['id']), identity)
        self.assertNotIn('receipt_id', read()['data']['signoff'])
        found = resolved(database, app.registry, identity)
        self.assertEqual((found.operation_name, found.principal_id, found.project_id, found.complete, found.state),
                         ('slack_send', env.coordinator.principal_id, None, False, 'queued'))

        env.rt.programs.bind_authority(env.authority)
        BackgroundService(app, env.rt.programs, env.authority,
                          locks=LockPaths.under(env.root / 'jobs')).run_one(job['id'])
        self.assertEqual(env.job(job['id'])['state'], 'succeeded', plain(env.job(job['id'])['error_json']))
        self.assertEqual(len(env.world['posted']), 1)

        answer = read()
        self.assertEqual(answer['data']['signoff']['receipt_id'], identity)
        self.assertEqual(present('signoffs_get', answer, 'compact')['data']['signoff']['receipt_id'], identity)
        found = resolved(database, app.registry, identity)
        self.assertEqual((found.complete, found.state), (True, 'succeeded'))


if __name__ == '__main__':
    unittest.main()
