"""The Signoff rows of the owner's attention queue: selected with the same scope and visibility rules as the owner attention
list, but built from the few fields the queue shows, so nothing else of a Signoff is read to list it."""
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import InvocationOptions, new_id, plain

from qorqut.attention_queue import queue
from qorqut.management.service import MANAGED_INPUT_SQL

from private_thread_runtime import build_runtime, create, invoke, report_task, with_schedules
from test_attention_queue_revalidation import project

SHOWN = ('id', 'proposal_revision', 'payload_hash', 'title', 'category', 'review_project_id', 'project_slug', 'created_at')


def shown(row):
    return {**{key: row[key] for key in SHOWN}, 'input_kind': row.get('input_kind')}


class QueueRowsTests(unittest.TestCase):
    """A store with a pending Signoff of every category, in Global and in a project, and the ones the list leaves out."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = with_schedules(build_runtime(Path(directory.name)))
        self.addCleanup(runtime.database.close)
        self.notifications = runtime.signoffs.notifications
        self.question = create(runtime, title='A question')
        self.live = project(runtime, 'live')
        self.owner = replace(runtime.owner, allowed_project_ids=frozenset({self.live}))
        report_task(runtime)
        self.report = invoke(runtime, 'signoffs_input_create', {'request_key': 'daily-report', 'report_task': {'id': 'report-work', 'project_id': None},
            'form': {'title': 'Daily report', 'kind': 'acknowledge', 'selection_mode': 'none', 'explanation': 'Nothing.'}},
            ctx=runtime.coordinator)['signoff']
        created = runtime.application.invoke(self.owner.select_project(self.live), 'signoffs_input_create', {'scope': 'project',
            'request_key': new_id(), 'form': {'title': 'In a project', 'explanation': 'Here', 'kind': 'question', 'selection_mode': 'none'}},
            InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(created.status, 'ok', plain(created.error))
        self.in_project = plain(created.data)['signoff']
        self.internal = self.clone('An internal change', category='internal_change', operation='tasks_get')
        self.platform = self.clone('A platform action', category='platform_action', operation='tasks_get')
        self.managed = self.clone('Held for management', policy='management_allowed')
        with runtime.database.transaction() as uow:
            uow.connection.execute('INSERT INTO management_routing(id,source_type,source_id,coordinator_id,attention_destination,management_allowed,'
                'disposition,created_by,created_at,updated_at) VALUES(?,?,?,?,?,1,?,?,?,?)', (new_id(), 'signoffs', self.managed,
                runtime.coordinator.principal_id, 'management', 'pending', runtime.coordinator.principal_id, '2026-11-20T09:00:00.000000Z',
                '2026-11-20T09:00:00.000000Z'))
        self.approved = self.clone('Already decided', state='approved')
        self.superseded = self.clone('Replaced', superseded_by=self.question['id'])
        self.listed = {self.question['id'], self.report['id'], self.in_project['id'], self.internal, self.platform}

    def clone(self, title, *, category=None, operation=None, state='pending', superseded_by=None, policy=None, input=None):
        """A copy of the question with its own identity, for the kinds of Signoff a fixture cannot post."""
        identity = new_id()
        preview = "json_set(preview_json,'$.title',?)"
        values = [title]
        if policy:
            preview = "json_set(preview_json,'$.title',?,'$.input.response_policy',?)"
            values.append(policy)
        if input:
            preview = f"json_patch({preview},?)"       # fields of the request's input, over the copied ones
            values.append(json.dumps({'input': input}))
        if category in ('internal_change', 'platform_action'):
            preview = f"json_remove({preview},'$.input')"
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(f'''INSERT INTO signoffs(id,review_project_id,review_scope_kind,proposer_principal_id,operation_name,
                operation_version,proposal_revision,payload_hash,change_set,preview_json,expected_targets_json,policy_binding_json,
                affected_scope_json,state,status_revision,updated_sequence,created_at,updated_at,category,superseded_by_id)
                SELECT ?,review_project_id,review_scope_kind,proposer_principal_id,COALESCE(?,operation_name),operation_version,
                proposal_revision,?,change_set,{preview},expected_targets_json,policy_binding_json,affected_scope_json,?,1,
                (SELECT MAX(updated_sequence)+1 FROM signoffs),created_at,updated_at,COALESCE(?,category),? FROM signoffs WHERE id=?''',
                (identity, operation, identity, *values, state, category, superseded_by, self.question['id']))
            # The next Signoff the service posts takes the next number of this sequence, so it must not be one a copy has.
            uow.connection.execute("UPDATE change_sequences SET value=MAX(value,(SELECT MAX(updated_sequence) FROM signoffs)) WHERE name='signoffs'")
        return identity

    def management(self, present):
        """The Signoff service with the host's managed-input predicate (the real runtime's) or without a management port."""
        ports = self.runtime.signoffs.ports
        management = (SimpleNamespace(managed_input_sql=MANAGED_INPUT_SQL, coordinator=lambda uow: None, routing_for=lambda uow, identity: None)
                      if present else None)
        if management is None:
            from qorqut_operations.signoffs import ABSENT
            management = ABSENT
        patcher = patch.object(self.runtime.signoffs, 'ports', replace(ports, management=management))
        patcher.start()
        self.addCleanup(patcher.stop)

    def both(self, ctx):
        with self.runtime.database.read() as uow:
            old = [shown(row) for row in self.notifications._rows(ctx, uow)[2]]
            new = [shown(row) for row in self.notifications.queue_rows(ctx, uow)]
        return old, new

    def test_it_lists_the_same_signoffs_with_the_same_fields_as_the_owner_attention_list(self):
        for present in (False, True):
            with self.subTest(management_port=present):
                self.management(present)
                old, new = self.both(self.owner)
                self.assertEqual(new, old)
                ids = {row['id'] for row in new}
                self.assertTrue(self.listed <= ids)
                self.assertFalse({self.approved, self.superseded} & ids)
                self.assertEqual(self.managed in ids, not present)      # a question held for management is the managed one's, not the owner's
                kinds = {row['id']: row['input_kind'] for row in new}
                self.assertEqual((kinds[self.question['id']], kinds[self.report['id']], kinds[self.internal]), ('question', 'acknowledge', None))
                self.assertEqual({row['id']: row['category'] for row in new}[self.platform], 'platform_action')
                self.assertEqual({row['id']: row['project_slug'] for row in new}[self.in_project['id']], 'live')

    def test_all_items_keeps_the_managed_signoff_in_the_rich_list_only(self):
        self.management(True)
        with self.runtime.database.read() as uow:
            default = self.notifications._rows(self.owner, uow)[2]
            all_items = self.notifications._rows(self.owner, uow, include_managed=True)[2]
            lean = self.notifications.queue_rows(self.owner, uow)
        default_ids = [row['id'] for row in default]
        self.assertEqual(default_ids, [row['id'] for row in lean])
        self.assertNotIn(self.managed, default_ids)
        self.assertEqual([row['id'] for row in all_items if row['id'] != self.managed], default_ids)
        managed = next(row for row in all_items if row['id'] == self.managed)
        self.assertIn('attention', managed)
        self.assertIn('project_name', managed)

    def test_a_caller_with_no_project_gets_the_same_global_rows(self):
        old, new = self.both(self.runtime.owner)
        self.assertEqual(new, old)
        self.assertNotIn(self.in_project['id'], {row['id'] for row in new})

    def test_a_caller_who_is_not_the_owner_is_refused_as_before(self):
        from qorqut_operations.contracts import DomainError
        with self.runtime.database.read() as uow:
            for ctx in (self.runtime.worker, self.runtime.coordinator):
                with self.assertRaises(DomainError) as old:
                    self.notifications._rows(ctx, uow)
                with self.assertRaises(DomainError) as new:
                    self.notifications.queue_rows(ctx, uow)
                self.assertEqual((new.exception.code, str(new.exception)), (old.exception.code, str(old.exception)))

    def test_the_queue_is_the_same_as_the_one_built_from_the_owner_attention_list(self):
        runtime = self.runtime
        for present in (False, True):
            with self.subTest(management_port=present):
                self.management(present)
                now = queue(runtime, self.owner)
                with patch.object(self.notifications, 'queue_rows', lambda ctx, uow: [
                        {**row, 'input_kind': row.get('input_kind')} for row in self.notifications._rows(ctx, uow)[2]]):
                    before = queue(runtime, self.owner)
                self.assertEqual(now, before)
                self.assertTrue({item['signoff_id'] for item in now['items'] if item['kind'] == 'signoff'} >= self.listed)

    def test_listing_the_queue_reads_nothing_it_does_not_show(self):
        read = set()

        def authorizer(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ and table:
                read.add(table)
            return sqlite3.SQLITE_OK
        self.management(True)
        for connection in list(self.runtime.database._pool):
            connection.set_authorizer(authorizer)
        with self.runtime.database.read() as uow:
            self.notifications.queue_rows(self.owner, uow)
        for connection in list(self.runtime.database._pool):
            connection.set_authorizer(None)
        self.assertFalse(read & {'jobs', 'signoff_notes', 'signoff_attention', 'signoff_report_tasks', 'tasks'}, read)
        self.assertTrue({'signoffs', 'management_routing', 'projects', 'installation'} <= read, read)


if __name__ == '__main__':
    unittest.main()
