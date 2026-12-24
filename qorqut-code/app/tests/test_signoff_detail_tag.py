"""``GET /api/root/signoffs/{id}`` answers with a tag and 304, so a Signoff that did not change is not read again.

The tag follows every table the detail reads (a guard runs the read under SQLite's authorizer on every kind of Signoff and fails on
a table that is not declared), the Signoff kinds that move, the id and the scope. A pending request to act in a browser tab
carries the browser's live tab, which no table holds: it is never tagged."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from qorqut_operations.contracts import InvocationOptions, new_id, plain
from qorqut_operations.signoffs.service import SignoffService

import qorqut.attention_queue as attention_queue
from qorqut.extensions import Extension

import test_attention_queue_revalidation as revalidation
import test_signoff_questions as questions
import test_signoff_queue_rows as rows
from private_thread_runtime import create, fill_row, invoke, report_task

TAB = 'a' * 8 + '-0000-4000-8000-' + 'b' * 12 + ':' + 'C' * 32


class Tabs:
    """A stand-in for the browser's open tabs: the Signoff detail asks it which tab a pending browser-action request names."""

    def __init__(self):
        self.open = {TAB: {'title': 'Example sign in'}}
        self.views = 0

    def check(self, application, context, tab_id, uow):
        return dict(self.open[tab_id])

    def view(self, tab_id, uow):
        self.views += 1
        tab = self.open.get(tab_id)
        return {'id': tab_id, 'agent_id': tab_id.split(':')[0], 'tab_id': tab_id.split(':')[1], 'available': tab is not None,
                'label': tab['title'] if tab else None, 'agent_label': 'Ordubashy' if tab else None}


class Outcome(Extension):
    """An extension that shows what its Signoffs started, and, if given, the tables that read takes."""
    id = 'outcome'

    def __init__(self, tables=None):
        self.signoff_outcome_tables = tables

    def signoff_outcomes(self):
        return {}


class Subjects(unittest.TestCase):
    """The owner's store with a Signoff of every kind the detail shows."""
    clone = rows.QueueRowsTests.clone

    def basics(self):
        """A report, an internal change and a platform action beside ``self.question``."""
        runtime = self.runtime
        report_task(runtime)
        self.report = invoke(runtime, 'signoffs_input_create', {'request_key': 'daily-report', 'report_task': {'id': 'report-work', 'project_id': None},
            'form': {'title': 'Daily report', 'kind': 'acknowledge', 'selection_mode': 'none', 'explanation': 'Nothing.'}},
            ctx=runtime.coordinator)['signoff']
        self.internal = self.clone('An internal change', category='internal_change', operation='tasks_get')
        self.platform = self.clone('A platform action', category='platform_action', operation='tasks_get')

    def populate(self):
        """A questionnaire, a draft review with a saved draft and a pending request to act in a browser tab; the browser is a stand-in."""
        runtime = self.runtime
        self.tabs = Tabs()
        runtime.signoffs.ports = replace(runtime.signoffs.ports, tabs=self.tabs)
        self.questionnaire = invoke(runtime, 'signoffs_input_create', {'request_key': new_id(), 'form': questions.form()})['signoff']
        self.draft = invoke(runtime, 'signoffs_input_create', {'request_key': new_id(), 'form': {'title': 'Reply to a customer', 'kind': 'draft_review',
            'selection_mode': 'none', 'explanation': 'Check it.', 'draft_fields': [{'id': 'body', 'label': 'Body', 'value': 'Initial', 'required': True}]}})['signoff']
        binding = {key: self.draft[key] for key in ('proposal_revision', 'payload_hash')}
        saved = runtime.signoffs.save_draft(runtime.owner, self.draft['id'], values={'body': 'Edited'}, expected_status_revision=self.draft['status_revision'],
                                            idempotency_key=new_id(), **binding)
        self.assertEqual(saved.status, 'ok', plain(saved.error))
        self.browser = self.clone('Sign in', input={'kind': 'browser_action', 'tab': TAB})
        self.everything = [self.question['id'], self.report['id'], self.questionnaire['id'], self.draft['id'], self.internal, self.platform, self.browser]

    def write(self, table):
        """One committed write to ``table`` by the real write unit: a row of made-up values, or a change of one that is there."""
        with self.runtime.database.transaction() as uow:
            if table == 'agent_profiles':
                uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.icon','star') WHERE agent_id=?",
                                       (self.runtime.coordinator.principal_id,))
            elif table == 'signoff_attention' and uow.connection.execute('SELECT 1 FROM signoff_attention').fetchone():
                uow.connection.execute('UPDATE signoff_attention SET urgent=1-urgent')
            else:
                fill_row(uow.connection, table)

    def tables(self):
        with self.runtime.database.read() as uow:
            return {row[0] for row in uow.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


class DetailTablesTests(Subjects):
    def setUp(self):
        rows.QueueRowsTests.setUp(self)
        self.populate()

    def read_by(self, build):
        seen = set()

        def authorizer(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ and table:
                seen.add(table)
            return sqlite3.SQLITE_OK
        database = self.runtime.database
        for connection in list(database._pool):
            connection.set_authorizer(authorizer)
        try:
            build()
        finally:
            for connection in list(database._pool):
                connection.set_authorizer(None)
        return seen & self.tables()

    def test_declared_tables_are_tables_of_the_store(self):
        self.assertTrue(attention_queue.DETAIL_TABLES <= self.tables())

    def test_a_detail_of_every_kind_reads_only_declared_tables(self):
        runtime = self.runtime
        every = set()
        for identity in self.everything:
            with self.subTest(signoff=identity):
                result = runtime.signoffs.get(runtime.owner, identity)
                self.assertEqual(result.status, 'ok', plain(result.error))
                seen = self.read_by(lambda: runtime.signoffs.get(runtime.owner, identity))
                self.assertEqual(seen - attention_queue.DETAIL_TABLES, set(), identity)
                every |= seen
        # What the kinds of Signoff are known to read between them, so a table that falls out of the detail is noticed.
        self.assertTrue({'signoffs', 'signoff_notes', 'signoff_attention', 'signoff_report_tasks', 'tasks', 'signoff_draft_revisions',
                         'jobs', 'principals', 'installation'} <= every, every)
        self.assertEqual(self.tabs.views, 2)        # the browser request is asked of the tabs once for each of its two reads

    def test_the_guard_notices_a_read_of_a_table_nobody_declared(self):
        original = SignoffService._dto

        def reading_more(self_, row, uow, **options):
            uow.connection.execute('SELECT COUNT(*) FROM idempotency_receipts').fetchone()
            return original(self_, row, uow, **options)
        with patch.object(SignoffService, '_dto', reading_more):
            seen = self.read_by(lambda: self.runtime.signoffs.get(self.runtime.owner, self.question['id']))
        self.assertEqual(seen - attention_queue.DETAIL_TABLES, {'idempotency_receipts'})

    def test_the_gmail_outcome_reads_only_the_tables_the_google_extension_declares(self):
        # The extension's package is imported from its own code folder, as CI's environment does not install it.
        code = str(Path(__file__).resolve().parents[2] / 'extensions' / 'google' / 'code')
        if code not in sys.path:
            sys.path.insert(0, code)
            self.addCleanup(sys.path.remove, code)
        from qorqut.signoffs.ports import HostExecution
        from qorqut_google.extension import Google
        from qorqut_google.gmail.operations import PROGRAM, SENDING
        from qorqut_google.gmail.outcome import gmail_outcome
        runtime = self.runtime
        declared = Google.signoff_outcome_tables
        self.assertEqual(declared, frozenset({'jobs'}))
        self.assertIsNot(Google.signoff_outcomes, Extension.signoff_outcomes)
        job = new_id()
        with runtime.database.transaction() as uow:
            fill_row(uow.connection, 'jobs', {'id': job, 'kind': PROGRAM, 'state': 'succeeded'})
        mail = self.clone('A held mail', operation=sorted(SENDING)[0], category='internal_change')
        with runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE signoffs SET state='applied',apply_result_json=? WHERE id=?",
                                   ('{"data": {"job_id": "%s"}}' % job, mail))
        runtime.signoffs.ports = replace(runtime.signoffs.ports, execution=HostExecution({name: gmail_outcome for name in SENDING}))
        runtime.signoffs.notifications.service.ports = runtime.signoffs.ports
        shown = {}

        def build():
            result = runtime.signoffs.get(runtime.owner, mail)
            self.assertEqual(result.status, 'ok', plain(result.error))
            shown.update(plain(result.data)['signoff'].get('outcome') or {})
        seen = self.read_by(build)
        self.assertEqual(shown.get('kind'), 'account_email')            # the callback ran, and read the job
        self.assertIn('jobs', seen)
        self.assertEqual(seen - (attention_queue.DETAIL_TABLES | declared), set())


@unittest.skipUnless(revalidation.SERVICE, 'Starlette is not installed')
class DetailTagTests(Subjects):
    """The route through the real ``HTTPAPI`` dispatch, as ``RevalidationTests`` drives its two."""

    def setUp(self):
        revalidation.RevalidationTests.setUp(self)
        self.question = self.signoff
        self.basics()
        self.populate()
        self.dtos = 0
        original = SignoffService._dto

        def counted(self_, row, uow, **options):
            self.dtos += options.get('detail', True)
            return original(self_, row, uow, **options)
        patcher = patch.object(SignoffService, '_dto', counted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def detail(self, identity, tag=None, query=''):
        return self.client.get(f'/api/root/signoffs/{identity}{query}', headers={'If-None-Match': tag} if tag else {})

    def tagged(self, identity, **options):
        response = self.detail(identity, **options)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        return response.headers['etag'], response.json()['data']['signoff']

    def unchanged(self, identity, tag):
        before = self.dtos
        response = self.detail(identity, tag)
        self.assertEqual((response.status_code, response.headers['etag']), (304, tag))
        self.assertEqual(self.dtos, before, 'a 304 builds nothing')

    def fresh(self, identity, tag):
        response = self.detail(identity, tag)
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers['etag'], tag)
        return response.headers['etag'], response.json()['data']['signoff']

    def test_an_unchanged_detail_answers_304_without_building_it(self):
        for identity in (self.question['id'], self.report['id'], self.questionnaire['id'], self.draft['id'], self.internal, self.platform):
            with self.subTest(signoff=identity):
                tag, signoff = self.tagged(identity)
                self.assertEqual(signoff['id'], identity)
                self.unchanged(identity, tag)
                self.unchanged(identity, tag)

    def test_the_tag_belongs_to_the_signoff_and_its_query(self):
        tag, _ = self.tagged(self.question['id'])
        self.assertNotEqual(self.tagged(self.report['id'])[0], tag)
        self.assertEqual(self.detail(self.report['id'], tag).status_code, 200)
        history, _ = self.tagged(self.draft['id'], query='?draft_history_before=5')
        self.assertNotEqual(history, self.tagged(self.draft['id'])[0])

    def test_a_note_an_attention_change_a_decision_a_task_title_and_a_draft_make_it_fresh(self):
        runtime = self.runtime

        write = self.write

        def title():
            with runtime.database.transaction() as uow:
                uow.connection.execute("UPDATE tasks SET title='Renamed report work' WHERE id='report-work'")

        def decide():
            signoff = self.question
            result = runtime.signoffs.respond(runtime.owner, signoff['id'], proposal_revision=signoff['proposal_revision'],
                payload_hash=signoff['payload_hash'], expected_status_revision=signoff['status_revision'], idempotency_key=new_id(), notes='Done')
            self.assertEqual(result.status, 'ok', plain(result.error))

        def draft():
            result = runtime.signoffs.save_draft(runtime.owner, self.draft['id'], values={'body': 'Edited again'},
                proposal_revision=self.draft['proposal_revision'], payload_hash=self.draft['payload_hash'],
                expected_status_revision=self.draft['status_revision'] + 1, idempotency_key=new_id())
            self.assertEqual(result.status, 'ok', plain(result.error))
        changes = {'a note': (self.question['id'], lambda: write('signoff_notes')),
                   'an attention change': (self.question['id'], lambda: write('signoff_attention')),
                   'a decision': (self.question['id'], decide),
                   'the title of its report Task': (self.report['id'], title),
                   'a draft': (self.draft['id'], draft)}
        for name, (identity, change) in changes.items():
            with self.subTest(change=name):
                tag, _ = self.tagged(identity)
                self.unchanged(identity, tag)
                change()
                tag, signoff = self.fresh(identity, tag)
                self.unchanged(identity, tag)
        self.assertEqual(self.tagged(self.report['id'])[1]['report_task']['title'], 'Renamed report work')

    def test_a_write_to_any_table_the_detail_reads_makes_it_fresh_and_to_any_other_does_not(self):
        runtime = self.runtime
        for table in sorted(attention_queue.DETAIL_TABLES):
            with self.subTest(table=table):
                tag, _ = self.tagged(self.question['id'])
                self.write(table)
                tag, _ = self.fresh(self.question['id'], tag)
                self.unchanged(self.question['id'], tag)
        tag, _ = self.tagged(self.question['id'])
        for table in ('inbox_events', 'idempotency_receipts', 'native_replies', 'owner_conversation_messages'):
            with self.subTest(unrelated=table), runtime.database.transaction() as uow:
                fill_row(uow.connection, table)
            self.unchanged(self.question['id'], tag)

    def test_a_pending_browser_action_is_never_tagged_and_is_read_fresh_every_time(self):
        first = self.detail(self.browser)
        self.assertEqual(first.status_code, 200)
        self.assertNotIn('etag', first.headers)
        self.assertEqual(first.json()['data']['signoff']['tab']['available'], True)
        # Even a request that sends a tag it made up is answered with the Signoff.
        self.assertEqual(self.detail(self.browser, 'W/"x"').status_code, 200)
        self.tabs.open.clear()                          # the tab is closed in the browser: no table changed
        second = self.detail(self.browser)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()['data']['signoff']['tab']['available'], False)
        self.assertNotIn('etag', second.headers)

    def test_a_browser_action_that_is_no_longer_pending_is_tagged_like_the_others(self):
        runtime = self.runtime
        with runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE signoffs SET state='applied' WHERE id=?", (self.browser,))
        tag, signoff = self.tagged(self.browser)
        self.assertNotIn('tab', signoff)
        self.unchanged(self.browser, tag)

    def test_a_refused_or_unknown_id_answers_as_before(self):
        for identity in (new_id(), 'not-an-id'):
            with self.subTest(identity=identity):
                response = self.detail(identity)
                self.assertNotEqual(response.status_code, 200)
                self.assertNotIn('etag', response.headers)
                self.assertEqual(response.json()['error']['code'] if 'error' in response.json() else None, 'not_found')

    def test_an_extension_outcome_hook_that_names_its_tables_is_followed_by_them_and_one_that_does_not_by_every_write(self):
        runtime = self.runtime
        identity = self.question['id']
        runtime.selection = SimpleNamespace(extensions=(Outcome({'maintenance_state'}),))
        attention_queue.watch(runtime.changes, runtime.selection)
        tag, _ = self.tagged(identity)
        with runtime.database.transaction() as uow:
            fill_row(uow.connection, 'inbox_events')
        self.unchanged(identity, tag)
        with runtime.database.transaction() as uow:
            fill_row(uow.connection, 'maintenance_state')
        tag, _ = self.fresh(identity, tag)
        runtime.selection = SimpleNamespace(extensions=(Outcome({'maintenance_state'}), Outcome()))
        tag, _ = self.tagged(identity)
        with runtime.database.transaction() as uow:
            fill_row(uow.connection, 'inbox_events')
        self.fresh(identity, tag)


class OutcomeHookTests(unittest.TestCase):
    def test_the_base_class_declares_nothing_and_a_hook_that_does_not_say_is_unknown(self):
        self.assertIsNone(Extension.signoff_outcome_tables)
        runtime = SimpleNamespace(selection=SimpleNamespace(extensions=(Outcome({'one_table'}), Extension())))
        self.assertEqual(attention_queue.outcome_hook_tables(runtime), frozenset({'one_table'}))
        runtime = SimpleNamespace(selection=SimpleNamespace(extensions=(Outcome({'one_table'}), Outcome())))
        self.assertIsNone(attention_queue.outcome_hook_tables(runtime))


if __name__ == '__main__':
    unittest.main()
