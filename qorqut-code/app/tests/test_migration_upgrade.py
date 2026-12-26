"""The ordered offline upgrade recognises a store by its state, refuses any other, and runs its command with the right ownership."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from qorqut.composition.assembly import host_assembly
from qorqut.extensions import Extension, ExtensionSet
from qorqut.experience.schema import SEED_CLASSES
from qorqut.migration import (action_digest, context_step_aside, delegation_columns, delegation_tables, delta_proposal_targets, extension_deliveries, installed_extensions,
                              observation_classes, project_hierarchy, rule_checks, upgrade, workflow_runs, flares, calendar_event_tasks, public_ids,
                              watcher_runs, signoff_submissions, ordubashy_authority, task_outcomes, signoff_submission_tasks,
                              signoff_recipients, instruction_receipts, outbound_attempts, intake_ledger, schedules, session_schedules, sessions, viewbox_tables, terminal_control_removal, worker_current_work_removal, broadcasts_schedules, reminders_schedules, routines_schedules, native_chat_held_inputs, inbox_deliveries, outcome_reopening, public_acts, signoff_about_tasks)
from qorqut.migration import removal
from qorqut.service.changes import ChangeFeed
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.inventory import IDENTITY_TABLE, read_objects
from qorqut_operations.storage.specs import TableSpec
from qorqut_operations.storage.sqlfunctions import install_sql_functions

(BASE, RULE_CHECKS, PROJECT_HIERARCHY, STEP_ASIDE, ACTION_DIGEST, EXTENSIONS, DELIVERIES, TARGETS, CLASSES,
 RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS,
 RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES,
 REOPENING, PUBLIC_ACTS, ABOUT) = upgrade.STATES
# The composition, with no extension selected, of the last build before the first transform of the chain (dev at 24 November
# 2026).
RELEASED_BASE_DIGEST = '6b63091fac1eb65975ae566b61abc66a90145cce931317fcda1262972d602988'
# The no-extension target of a later build, before the states that follow it.
RELEASED_PREDECESSOR_DIGEST = '5a4534f4abd8b35ebc33f6be3a84bfe3d5895c77c5b03b737171449fecc11f2d'
OBSERVATIONS = ('table', 'experience_observations')
PROPOSALS = ('table', 'agentic_delta_proposals')
PROJECTS = ('table', 'projects')
OPEN_HEAD = ('index', context_step_aside.OLD_INDEX)
SINGLE_PROCESSING = ('index', context_step_aside.NEW_INDEX)


class SyntheticExtension(Extension):
    id = 'synthetic'

    def storage(self):
        return (StorageContribution('extension.synthetic', {'synthetic_records': TableSpec(('id',))},
                schema=('CREATE TABLE synthetic_records(id TEXT PRIMARY KEY,value TEXT,revision INTEGER DEFAULT 1)',)),)


class ChainTests(unittest.TestCase):
    def test_the_chain_ends_at_this_build_s_own_target(self):
        self.assertEqual(upgrade.STATES, ('base', *(transform.NAME for transform in upgrade.TRANSFORMS)))
        for extensions in (ExtensionSet(()), ExtensionSet((SyntheticExtension(),))):
            states = upgrade.chain(extensions, tables=())
            self.assertEqual(len(states), len(upgrade.STATES))
            self.assertEqual(states[-1][0].target.digest, host_assembly(ChangeFeed(), extensions).target.digest)
            for transform, (_, old), (_, new) in zip(upgrade.TRANSFORMS, states, states[1:]):
                self.assertEqual(set(new) - set(old), set(transform.OBJECTS))
                self.assertEqual({key for key in old if new.get(key) != old[key]},
                                 {*getattr(transform, 'CHANGED', ()), *getattr(transform, 'REMOVES', ())})
            self.assertEqual(len({assembly.target.digest for assembly, _ in states}), len(upgrade.STATES))
        self.assertEqual(upgrade.STATES, ('base', 'rule_checks', 'project_hierarchy', 'context_step_aside', 'action_digest',
                                          'installed_extensions', 'extension_deliveries', 'delta_proposal_targets',
                                          'observation_classes', 'workflow_runs', 'attention_state', 'flares', 'calendar_event_tasks', 'public_ids',
                                          'watcher_runs', 'signoff_submissions', 'ordubashy_authority', 'task_outcomes', 'signoff_submission_tasks',
                                          'signoff_recipients', 'instruction_receipts', 'outbound_attempts', 'intake_ledger', 'schedules', 'sessions', 'session_schedules', 'delegation_columns', 'delegation_tables', 'viewbox_tables', 'terminal_control_removal', 'worker_current_work_removal', 'broadcasts_schedules', 'reminders_schedules', 'routines_schedules', 'native_chat_held_inputs', 'inbox_deliveries', 'outcome_reopening', 'public_acts', 'signoff_about_tasks'))
        released = upgrade.chain(ExtensionSet(()), tables=())
        self.assertEqual(released[0][0].target.digest, RELEASED_BASE_DIGEST)
        predecessor = released[upgrade.STATES.index(WATCHER_RUNS)]
        self.assertEqual(predecessor[0].target.digest, RELEASED_PREDECESSOR_DIGEST)
        added = (signoff_submissions.OBJECTS | ordubashy_authority.OBJECTS | task_outcomes.OBJECTS
                 | signoff_submission_tasks.OBJECTS | signoff_recipients.OBJECTS | instruction_receipts.OBJECTS | outbound_attempts.OBJECTS | intake_ledger.OBJECTS
                 | schedules.OBJECTS | sessions.OBJECTS | native_chat_held_inputs.OBJECTS | inbox_deliveries.OBJECTS | public_acts.OBJECTS | signoff_about_tasks.OBJECTS)
        self.assertFalse(added & set(predecessor[1]))
        self.assertEqual(set(released[-1][1]) - set(predecessor[1]), added)
        kept = [key for key in predecessor[1] if key not in schedules.CHANGED and key not in delegation_tables.REMOVES and key not in delegation_columns.CHANGED and key not in delegation_columns.REMOVES and key not in viewbox_tables.REMOVES and key not in terminal_control_removal.REMOVES and key not in worker_current_work_removal.REMOVES and key not in broadcasts_schedules.CHANGED and key not in reminders_schedules.CHANGED and key not in routines_schedules.CHANGED]
        self.assertEqual({key: released[-1][1][key] for key in kept}, {key: predecessor[1][key] for key in kept})


class SyntheticRemoval:
    """A removal transform: the build no longer has ``retired_things`` and its index; the state before it does."""
    NAME = 'synthetic_removal'
    OBJECTS = frozenset()
    REMOVES = frozenset({('table', 'retired_things'), ('index', 'retired_things_label')})
    DEFINITIONS = ('CREATE TABLE retired_things (id TEXT PRIMARY KEY, label TEXT, revision INTEGER DEFAULT 1)',
                   'CREATE INDEX retired_things_label ON retired_things(label)')

    @staticmethod
    def strip(contribution):
        return contribution

    @classmethod
    def restore(cls, contributions):
        return removal.restored(contributions, StorageContribution('synthetic.retired', {'retired_things': TableSpec(('id',))},
                                                                  schema=cls.DEFINITIONS), before='documents')

    @classmethod
    def forward(cls, connection, objects):
        removal.drop(connection, cls.REMOVES)

    @classmethod
    def backward(cls, connection):
        removal.recreate(connection, cls.DEFINITIONS)

    @staticmethod
    def held_rows(connection):
        return 0


class RemovalTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = patch.multiple(upgrade, TRANSFORMS=(*upgrade.TRANSFORMS, SyntheticRemoval),
                                 STATES=(*upgrade.STATES, SyntheticRemoval.NAME))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.states = upgrade.chain(ExtensionSet(()), tables=())
        self.path = Path(directory.name).resolve() / 'operations.sqlite3'

    def store(self, position):
        database = Database(self.path, assembly=self.states[position][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        return connection

    def test_the_state_before_a_removal_has_the_objects_and_the_next_one_does_not(self):
        (_, before), (_, after) = self.states[-2], self.states[-1]
        self.assertEqual(set(before) - set(after), set(SyntheticRemoval.REMOVES))
        self.assertFalse(set(after) - set(before))
        self.assertEqual(len({assembly.target.digest for assembly, _ in self.states}), len(self.states))
        # The earlier states are as they were: the removal only restores into the one before it.
        for _, objects in self.states[:-1]:
            self.assertTrue(set(SyntheticRemoval.REMOVES) <= set(objects))

    def test_apply_drops_the_objects_and_revert_recreates_them_empty(self):
        connection = self.store(len(self.states) - 2)
        connection.execute("INSERT INTO retired_things(id,label) VALUES('a','kept')")
        self.assertEqual(upgrade.inspect(connection)['pending'], [SyntheticRemoval.NAME])
        result = upgrade.apply(connection)
        self.assertEqual((result['added'], result['store']), ([SyntheticRemoval.NAME], SyntheticRemoval.NAME))
        self.assertEqual(read_objects(connection), self.states[-1][1])
        self.assertFalse(set(SyntheticRemoval.REMOVES) & set(read_objects(connection)))
        result = upgrade.revert(connection, to=upgrade.STATES[-2])
        self.assertEqual(result['removed'], [SyntheticRemoval.NAME])
        self.assertEqual(read_objects(connection), self.states[-2][1])
        self.assertEqual(connection.execute('SELECT count(*) FROM retired_things').fetchone()[0], 0)

    def test_a_store_missing_a_removed_object_is_refused_and_a_failed_removal_changes_nothing(self):
        connection = self.store(len(self.states) - 2)
        connection.execute('DROP INDEX retired_things_label')
        with self.assertRaises(DomainError):
            upgrade.apply(connection)
        self.assertEqual(connection.execute('SELECT count(*) FROM retired_things').fetchone()[0], 0)

    def test_a_removal_that_declares_the_wrong_objects_is_refused_by_the_chain(self):
        with patch.object(SyntheticRemoval, 'REMOVES', frozenset({('table', 'retired_things')})):
            with self.assertRaises(DomainError):
                upgrade.chain(ExtensionSet(()), tables=())


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name).resolve() / 'operations.sqlite3'
        self.extensions = ExtensionSet((SyntheticExtension(),))
        self.states = upgrade.chain(self.extensions, tables=())
        database = Database(self.path, assembly=self.states[0][0])
        database.initialize_target()
        database.close()
        self.connection = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.connection.close)
        install_sql_functions(self.connection)
        self.connection.execute("INSERT INTO synthetic_records(id,value) VALUES('test','kept')")
        # A rule an agent filed before the owner's check existed.
        self.connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('agent','agent','Ordubashy','now','now')")
        self.connection.execute("INSERT INTO experience_clusters(id,label,created_by,created_at) VALUES('filed-by-agents','Filed by agents','agent','now')")
        self.connection.execute("INSERT INTO experience_observations(id,cluster_id,kind,subject,text,created_by,created_at) "
                                "VALUES('rule','filed-by-agents','owner_complaint','all agents','Never send mail unasked.','agent','now')")
        # Observations of every other kind, filed before they had a class.
        for identity, kind in (('failure', 'agent_failure'), ('problem', 'tool_problem'), ('pattern', 'tool_pattern'), ('misc', 'other')):
            self.connection.execute("INSERT INTO experience_observations(id,cluster_id,kind,subject,text,created_by,created_at) "
                                    "VALUES(?,'filed-by-agents',?,'all agents',?,'agent','now')", (identity, kind, f'A {kind} point.'))
        # A delta proposal filed before it had a target.
        self.connection.execute("INSERT INTO agentic_delta_proposals(id,number,title,problem,change,created_by,created_at,updated_at) "
                                "VALUES('proposal',1,'Check the record','It was not done.','Read the Task first.','agent','now','now')")
        # A project made before subprojects existed.
        self.connection.execute("INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) VALUES('p1','alpha','/w/alpha','Alpha','now','now')")

    def at_target(self):
        """A second store, made at this build's own target."""
        path = self.path.with_name('target.sqlite3')
        database = Database(path, assembly=self.states[-1][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        return connection

    def observation(self, connection=None):
        connection = connection or self.connection
        connection.row_factory = sqlite3.Row
        try:
            return dict(connection.execute("SELECT * FROM experience_observations WHERE id='rule'").fetchone())
        finally:
            connection.row_factory = None

    def proposal(self, connection=None):
        connection = connection or self.connection
        connection.row_factory = sqlite3.Row
        try:
            return dict(connection.execute("SELECT * FROM agentic_delta_proposals WHERE id='proposal'").fetchone())
        finally:
            connection.row_factory = None

    def project(self, connection=None):
        connection = connection or self.connection
        connection.row_factory = sqlite3.Row
        try:
            return dict(connection.execute("SELECT * FROM projects WHERE id='p1'").fetchone())
        finally:
            connection.row_factory = None

    def test_calendar_links_upgrade_and_revert_preserve_existing_data(self):
        path = self.path.with_name('before-calendar.sqlite3')
        database = Database(path, assembly=self.states[upgrade.STATES.index(FLARES)][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('owner','human','Owner','now','now')")
        result = upgrade.apply(connection, self.extensions)
        self.assertEqual((result['from'], result['added']), (FLARES, [CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]))
        self.assertEqual(connection.execute("SELECT display_name FROM principals WHERE id='owner'").fetchone(), ('Owner',))
        connection.execute("INSERT INTO calendar_event_tasks VALUES('main','primary','event','task','owner','now')")
        with self.assertRaises(DomainError):
            upgrade.revert(connection, self.extensions, to=FLARES)
        self.assertEqual(connection.execute('SELECT count(*) FROM calendar_event_tasks').fetchone()[0], 1)
        self.assertEqual(upgrade.revert(connection, self.extensions, to=FLARES, discard_rows=True)['dropped_rows'],
                         {PUBLIC_IDS: 0, CALENDAR_TASKS: 1, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0})
        self.assertEqual(connection.execute("SELECT display_name FROM principals WHERE id='owner'").fetchone(), ('Owner',))

    def test_public_ids_upgrade_and_revert_preserve_existing_data(self):
        path = self.path.with_name('before-public-ids.sqlite3')
        database = Database(path, assembly=self.states[upgrade.STATES.index(CALENDAR_TASKS)][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('owner','human','Owner','now','now')")
        connection.execute("INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) VALUES('p1','alpha','/w/alpha','Alpha','now','now')")
        connection.execute("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) "
                           "VALUES('p1','abcde','Legacy','open','owner','now','now')")
        result = upgrade.apply(connection, self.extensions)
        self.assertEqual((result['from'], result['added'], result['held_rows'][PUBLIC_IDS]),
                         (CALENDAR_TASKS, [PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], 0))
        # The table starts empty: an existing Task keeps its id and is named by the backfill, not by this step.
        self.assertEqual(connection.execute('SELECT project_id,id,title FROM tasks').fetchall(), [('p1', 'abcde', 'Legacy')])
        self.assertEqual(connection.execute('SELECT count(*) FROM public_ids').fetchone()[0], 0)
        # One id names one record for good, in either case, and the guards hold on the upgraded store.
        connection.execute("INSERT INTO public_ids(id,kind,target,created_at) VALUES('abcdef','task','abcdef','now')")
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO public_ids(id,kind,target,created_at) VALUES('ABCDEF','signoff','x','now')")
        for statement in ("UPDATE public_ids SET kind='signoff' WHERE id='abcdef'",
                          "UPDATE public_ids SET id='ghjkmn' WHERE id='abcdef'",
                          "DELETE FROM public_ids WHERE id='abcdef'"):
            with self.assertRaises(sqlite3.IntegrityError, msg=statement):
                connection.execute(statement)
        self.assertEqual(connection.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
        # The names go with the table, so a revert says how many it would drop.
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(connection, self.extensions, to=CALENDAR_TASKS)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {PUBLIC_IDS: 1}})
        self.assertEqual(connection.execute('SELECT count(*) FROM public_ids').fetchone()[0], 1)
        self.assertEqual(upgrade.revert(connection, self.extensions, to=CALENDAR_TASKS, discard_rows=True)['dropped_rows'],
                         {PUBLIC_IDS: 1, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0})
        self.assertEqual(connection.execute('SELECT project_id,id,title FROM tasks').fetchall(), [('p1', 'abcde', 'Legacy')])
        upgrade.apply(connection, self.extensions)
        self.assertEqual((connection.execute('SELECT count(*) FROM public_ids').fetchone()[0],
                          connection.execute("SELECT display_name FROM principals WHERE id='owner'").fetchone()),
                         (0, ('Owner',)))

    def test_existing_attention_rows_gain_focus_revision_and_reminded_key(self):
        path = self.path.with_name('old-attention.sqlite3')
        database = Database(path, assembly=self.states[upgrade.STATES.index(RUNS)][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) "
                           "VALUES('worker','agent','Worker','now','now')")
        connection.execute("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,created_at,updated_at) "
                           "VALUES('worker','worker','Worker','/workspace','{}','now','now')")
        connection.execute("INSERT INTO agent_attention(agent_id,revision,updated_at) VALUES('worker',7,'now')")
        before = connection.execute('SELECT agent_id,revision,updated_at FROM agent_attention').fetchall()
        result = upgrade.apply(connection, self.extensions)
        self.assertEqual(result['from'], RUNS)
        self.assertEqual(result['added'], ['attention_state', 'flares', 'calendar_event_tasks', 'public_ids', 'watcher_runs', 'signoff_submissions', 'ordubashy_authority', 'task_outcomes', 'signoff_submission_tasks', 'signoff_recipients', 'instruction_receipts', 'outbound_attempts', 'intake_ledger', 'schedules', 'sessions', 'session_schedules', 'delegation_columns', 'delegation_tables', 'viewbox_tables', 'terminal_control_removal', 'worker_current_work_removal', 'broadcasts_schedules', 'reminders_schedules', 'routines_schedules', 'native_chat_held_inputs', 'inbox_deliveries', 'outcome_reopening', 'public_acts', 'signoff_about_tasks'])
        self.assertEqual(connection.execute('SELECT agent_id,revision,updated_at FROM agent_attention').fetchall(), before)
        self.assertEqual(connection.execute('SELECT focus_revision,board_reminded_key FROM agent_attention').fetchall(), [(0, None)])
        self.assertEqual(connection.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
        self.assertEqual(upgrade.revert(connection, self.extensions, to=RUNS)['removed'], ['attention_state', 'flares', 'calendar_event_tasks', 'public_ids', 'watcher_runs', 'signoff_submissions', 'ordubashy_authority', 'task_outcomes', 'signoff_submission_tasks', 'signoff_recipients', 'instruction_receipts', 'outbound_attempts', 'intake_ledger', 'schedules', 'sessions', 'session_schedules', 'delegation_columns', 'delegation_tables', 'viewbox_tables', 'terminal_control_removal', 'worker_current_work_removal', 'broadcasts_schedules', 'reminders_schedules', 'routines_schedules', 'native_chat_held_inputs', 'inbox_deliveries', 'outcome_reopening', 'public_acts', 'signoff_about_tasks'])
        upgrade.apply(connection, self.extensions)
        self.assertEqual(connection.execute('SELECT focus_revision,board_reminded_key FROM agent_attention').fetchall(), [(0, None)])

    def test_a_store_at_the_base_gets_the_rule_check_columns_and_keeps_every_row(self):
        objects = read_objects(self.connection)
        self.assertEqual(upgrade.inspect(self.connection, self.extensions), {
            'store': BASE, 'applied': [], 'pending': [RULE_CHECKS, PROJECT_HIERARCHY, STEP_ASIDE, ACTION_DIGEST, EXTENSIONS, DELIVERIES, TARGETS, CLASSES,
                                                      RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT],
            'held_rows': {},
            'digest': self.states[0][0].target.digest, 'target_digest': self.states[-1][0].target.digest})
        result = upgrade.apply(self.connection, self.extensions)
        self.assertEqual((result['from'], result['added'], result['store'], result['held_rows']),
                         (BASE, [RULE_CHECKS, PROJECT_HIERARCHY, STEP_ASIDE, ACTION_DIGEST, EXTENSIONS, DELIVERIES, TARGETS, CLASSES, RUNS,
                                ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT],
                          ABOUT, {RULE_CHECKS: 0, PROJECT_HIERARCHY: 0, STEP_ASIDE: 0, ACTION_DIGEST: 0, EXTENSIONS: 0, DELIVERIES: 0,
                                      TARGETS: 0, CLASSES: 0, RUNS: 0, ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0}))
        after = read_objects(self.connection)
        # The observations, projects, delta proposals, attention and broadcasts tables changed and the old indexes were
        # replaced or removed, each matching the compiled target.
        self.assertEqual({key for key in objects if after.get(key) != objects[key]},
                         {OBSERVATIONS, PROJECTS, PROPOSALS, OPEN_HEAD, ('table', 'agent_attention'), *delegation_tables.REMOVES, *delegation_columns.CHANGED, *delegation_columns.REMOVES, *viewbox_tables.REMOVES, *terminal_control_removal.REMOVES, *worker_current_work_removal.REMOVES, *broadcasts_schedules.CHANGED, *reminders_schedules.CHANGED, *routines_schedules.CHANGED})
        self.assertEqual(set(after) - set(objects), ({SINGLE_PROCESSING, *action_digest.OBJECTS, *installed_extensions.OBJECTS,
                                                         *extension_deliveries.OBJECTS, *observation_classes.OBJECTS,
                                                         *workflow_runs.OBJECTS, *flares.OBJECTS, *calendar_event_tasks.OBJECTS, *public_ids.OBJECTS,
                                                         *watcher_runs.OBJECTS, *sessions.OBJECTS, *native_chat_held_inputs.OBJECTS, *inbox_deliveries.OBJECTS, *public_acts.OBJECTS, *signoff_about_tasks.OBJECTS, *signoff_submissions.OBJECTS, *ordubashy_authority.OBJECTS,
                                                         *task_outcomes.OBJECTS, *signoff_submission_tasks.OBJECTS, *signoff_recipients.OBJECTS,
                                                         *instruction_receipts.OBJECTS, *outbound_attempts.OBJECTS, *intake_ledger.OBJECTS, *schedules.OBJECTS} - schedules.CHANGED))
        self.assertEqual(after, dict(self.states[-1][1]) | {key: value for key, value in after.items() if key[1] == 'synthetic_records'})
        self.assertEqual(self.observation(), {'id': 'rule', 'run_id': None, 'cluster_id': 'filed-by-agents', 'kind': 'owner_complaint',
            'subject': 'all agents', 'text': 'Never send mail unasked.', 'evidence_json': '[]', 'occurred_at': None, 'created_by': 'agent',
            'created_at': 'now', 'owner_check': None, 'check_signoff_id': None, 'checked_at': None,
            'class_id': 'owner_complaint', 'events_json': '[]'})
        # The earlier proposal has no target, and every other field is as it was.
        self.assertEqual(self.proposal(), {'id': 'proposal', 'number': 1, 'run_id': None, 'replaces_id': None, 'title': 'Check the record',
            'problem': 'It was not done.', 'change': 'Read the Task first.', 'state': 'waiting_for_approval', 'signoff_id': None,
            'requests': 0, 'decided_at': None, 'decided_by': None, 'created_by': 'agent', 'created_at': 'now', 'updated_at': 'now',
            'target_kind': None, 'target_name': None})
        # The earlier project stays top level, with its folder unchanged.
        self.assertEqual({key: self.project()[key] for key in ('slug', 'workspace', 'parent_id', 'archived_with', 'folder')},
                         {'slug': 'alpha', 'workspace': '/w/alpha', 'parent_id': None, 'archived_with': None, 'folder': None})
        self.assertEqual(self.connection.execute('SELECT value FROM synthetic_records').fetchall(), [('kept',)])
        self.assertEqual(self.connection.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
        # The new rule holds on the upgraded store and on one opened afterwards.
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("UPDATE experience_observations SET owner_check='maybe' WHERE id='rule'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("UPDATE agentic_delta_proposals SET target_kind='plugin' WHERE id='proposal'")
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)
        other.execute("UPDATE experience_observations SET owner_check='approved', checked_at='later' WHERE id='rule'")
        self.assertEqual(self.observation()['owner_check'], 'approved')
        other.execute("INSERT INTO projects(id,slug,workspace,name,created_at,updated_at,parent_id,folder) "
                      "VALUES('p2','beta','/w/alpha/subprojects/beta','Beta','now','now','p1','alpha/subprojects/beta')")
        again = upgrade.apply(self.connection, self.extensions)
        self.assertEqual((again['from'], again['added'], again['held_rows']),
                         (ABOUT, [], {RULE_CHECKS: 1, PROJECT_HIERARCHY: 1, STEP_ASIDE: 0, ACTION_DIGEST: 0, EXTENSIONS: 0,
                                         DELIVERIES: 0, TARGETS: 0, CLASSES: 0, RUNS: 0, ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0}))
        # A store opened by this build's database at its own target.
        database = Database(self.path, assembly=self.states[-1][0])
        database.open_existing()
        database.close()

    def test_revert_keeps_the_owner_s_marks_unless_told_to_drop_them(self):
        objects = read_objects(self.connection)
        upgrade.apply(self.connection, self.extensions)
        self.connection.execute("UPDATE experience_observations SET owner_check='unchecked', check_signoff_id='card' WHERE id='rule'")
        target = read_objects(self.connection)
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(self.connection, self.extensions, to=BASE)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {RULE_CHECKS: 1}})
        self.assertEqual(read_objects(self.connection), target)
        result = upgrade.revert(self.connection, self.extensions, to=BASE, discard_rows=True)
        self.assertEqual((result['from'], result['removed'], result['dropped_rows'], result['store']),
                         (ABOUT, [RULE_CHECKS, PROJECT_HIERARCHY, STEP_ASIDE, ACTION_DIGEST, EXTENSIONS, DELIVERIES, TARGETS, CLASSES, RUNS,
                                      ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT],
                          {ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0, RUNS: 0, CLASSES: 0, TARGETS: 0, DELIVERIES: 0, EXTENSIONS: 0, ACTION_DIGEST: 0, STEP_ASIDE: 0,
                           PROJECT_HIERARCHY: 0, RULE_CHECKS: 1}, BASE))
        self.assertEqual(read_objects(self.connection), objects)
        # The rule itself stays; only the mark went with its columns. Forward again, it has none.
        self.assertEqual(self.observation()['text'], 'Never send mail unasked.')
        self.assertNotIn('owner_check', self.observation())
        upgrade.apply(self.connection, self.extensions)
        self.assertIsNone(self.observation()['owner_check'])
        # The earlier definition cannot be derived from a table that does not carry the check.
        with self.assertRaises(DomainError):
            rule_checks._earlier('CREATE TABLE experience_observations (\n id TEXT\n)')
        with self.assertRaises(DomainError):
            project_hierarchy._earlier('CREATE TABLE projects (\n id TEXT\n)')

    def test_revert_of_the_hierarchy_keeps_subprojects_unless_told_to_drop_them(self):
        upgrade.apply(self.connection, self.extensions)
        self.connection.execute("INSERT INTO projects(id,slug,workspace,name,created_at,updated_at,parent_id,folder) "
                                "VALUES('p2','beta','/w/alpha/subprojects/beta','Beta','now','now','p1','alpha/subprojects/beta')")
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(self.connection, self.extensions, to=RULE_CHECKS)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {PROJECT_HIERARCHY: 1}})
        result = upgrade.revert(self.connection, self.extensions, to=RULE_CHECKS, discard_rows=True)
        self.assertEqual((result['from'], result['removed'], result['dropped_rows'], result['store']),
                         (ABOUT, [PROJECT_HIERARCHY, STEP_ASIDE, ACTION_DIGEST, EXTENSIONS, DELIVERIES, TARGETS, CLASSES, RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT],
                          {ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0, RUNS: 0, CLASSES: 0, TARGETS: 0, DELIVERIES: 0, EXTENSIONS: 0, ACTION_DIGEST: 0, STEP_ASIDE: 0,
                           PROJECT_HIERARCHY: 1}, RULE_CHECKS))
        self.assertNotIn('parent_id', self.project())
        # Both projects remain, now as an earlier build sees them.
        self.assertEqual(self.connection.execute('SELECT count(*) FROM projects').fetchone()[0], 2)
        self.assertEqual(upgrade.inspect(self.connection, self.extensions)['pending'],
                         [PROJECT_HIERARCHY, STEP_ASIDE, ACTION_DIGEST, EXTENSIONS, DELIVERIES, TARGETS, CLASSES, RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT])
        upgrade.apply(self.connection, self.extensions)
        self.assertIsNone(self.project()['parent_id'])

    def test_a_proposal_target_is_one_kind_with_the_name_it_needs_and_revert_keeps_targets_unless_told_to_drop_them(self):
        upgrade.apply(self.connection, self.extensions)
        # The proposal filed before targets existed has none, and that is allowed to stay.
        self.assertEqual((self.proposal()['target_kind'], self.proposal()['target_name'], delta_proposal_targets.held_rows(self.connection)),
                         (None, None, 0))
        for kind, name in (('plugin', None), ('extension', None), ('core', 'whatsapp'), (None, 'whatsapp'), ('engine', None),
                           ('plugin', ''), ('plugin', 'x' * 101)):
            with self.assertRaises(sqlite3.IntegrityError, msg=(kind, name)):
                self.connection.execute("UPDATE agentic_delta_proposals SET target_kind=?, target_name=? WHERE id='proposal'", (kind, name))
        for kind, name in (('core', None), ('plugin', 'email-management'), ('extension', 'whatsapp'), (None, None)):
            self.connection.execute("UPDATE agentic_delta_proposals SET target_kind=?, target_name=? WHERE id='proposal'", (kind, name))
        self.connection.execute("UPDATE agentic_delta_proposals SET target_kind='extension', target_name='whatsapp' WHERE id='proposal'")
        target = read_objects(self.connection)
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(self.connection, self.extensions, to=DELIVERIES)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {TARGETS: 1}})
        self.assertEqual(read_objects(self.connection), target)
        result = upgrade.revert(self.connection, self.extensions, to=DELIVERIES, discard_rows=True)
        self.assertEqual((result['removed'], result['dropped_rows'], result['store']),
                         ([TARGETS, CLASSES, RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], {ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0, RUNS: 0, CLASSES: 0, TARGETS: 1}, DELIVERIES))
        # The table is exactly the one the step before has, and the proposal itself stays; only its target went with the columns.
        self.assertEqual(read_objects(self.connection), dict(self.states[upgrade.STATES.index(DELIVERIES)][1]) | {
            key: value for key, value in read_objects(self.connection).items() if key[1] == 'synthetic_records'})
        self.assertEqual(self.proposal()['title'], 'Check the record')
        self.assertNotIn('target_kind', self.proposal())
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual((self.proposal()['target_kind'], self.proposal()['target_name']), (None, None))
        self.assertEqual(self.connection.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
        # The earlier definition cannot be derived from a table that does not carry the target.
        with self.assertRaises(DomainError):
            delta_proposal_targets._earlier('CREATE TABLE agentic_delta_proposals (\n id TEXT\n)')

    def classes(self, connection=None):
        return (connection or self.connection).execute('SELECT id,slug,label,definition,created_by,created_at FROM experience_classes '
                                                       'ORDER BY created_at').fetchall()

    def classed(self):
        return dict(self.connection.execute('SELECT id,class_id FROM experience_observations'))

    def test_the_classes_arrive_with_their_six_seeds_and_the_kind_mapping_and_revert_keeps_what_was_added_since(self):
        upgrade.apply(self.connection, self.extensions)
        # The same six classes as a store made at this build, and nothing else.
        self.assertEqual([row[1] for row in self.classes()], ['owner_complaint', 'agent_failure', 'tool_problem',
                                                              'inconsistent_recording', 'instruction_not_followed', 'wasted_effort'])
        self.assertEqual(self.classes(), self.classes(self.at_target()))
        self.assertEqual([(row[1], row[2], row[3]) for row in self.classes()], list(SEED_CLASSES))
        # Every earlier observation is kept, takes the class of the kind that maps to one and has no events.
        self.assertEqual(self.classed(), {'rule': 'owner_complaint', 'failure': 'agent_failure', 'problem': 'tool_problem',
                                          'pattern': None, 'misc': None})
        self.assertEqual(self.connection.execute('SELECT id,kind,text,events_json FROM experience_observations ORDER BY id').fetchall(),
                         [('failure', 'agent_failure', 'A agent_failure point.', '[]'), ('misc', 'other', 'A other point.', '[]'),
                          ('pattern', 'tool_pattern', 'A tool_pattern point.', '[]'),
                          ('problem', 'tool_problem', 'A tool_problem point.', '[]'),
                          ('rule', 'owner_complaint', 'Never send mail unasked.', '[]')])
        self.assertEqual(self.connection.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
        # The rules hold: a class is named once by slug and by label, an observation names a class that exists, and its events
        # are a JSON list.
        self.connection.execute('PRAGMA foreign_keys=ON')
        self.addCleanup(self.connection.execute, 'PRAGMA foreign_keys=OFF')
        insert = "INSERT INTO experience_classes(id,slug,label,definition,created_by,created_at) VALUES(?,?,?,?,'agent','now')"
        for values in (('x', 'wasted_effort', 'Another', 'A definition.'), ('x', 'another', 'WASTED effort', 'A definition.'),
                       ('x', 'another', 'Another', '')):
            with self.assertRaises(sqlite3.IntegrityError, msg=values):
                self.connection.execute(insert, values)
        for sql, value in (("UPDATE experience_observations SET class_id=? WHERE id='misc'", 'no-such-class'),
                           ("UPDATE experience_observations SET events_json=? WHERE id='misc'", 'not json'),
                           ("UPDATE experience_observations SET events_json=? WHERE id='misc'", '{}'),
                           ("UPDATE experience_observations SET events_json=? WHERE id='misc'", '"abc"')):
            with self.assertRaises(sqlite3.IntegrityError, msg=value):
                self.connection.execute(sql, (value,))
        # Nothing the step made is held: it walks back with no discard and comes again as it was.
        self.assertEqual(observation_classes.held_rows(self.connection), 0)
        target = read_objects(self.connection)
        result = upgrade.revert(self.connection, self.extensions, to=TARGETS)
        self.assertEqual((result['removed'], result['dropped_rows'], result['store']),
                         ([CLASSES, RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], {ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0, RUNS: 0, CLASSES: 0}, TARGETS))
        self.assertEqual(read_objects(self.connection), dict(self.states[upgrade.STATES.index(TARGETS)][1]) | {
            key: value for key, value in read_objects(self.connection).items() if key[1] == 'synthetic_records'})
        self.assertNotIn(('table', 'experience_classes'), read_objects(self.connection))
        self.assertNotIn('class_id', self.observation())
        self.assertEqual(self.connection.execute('SELECT count(*) FROM experience_observations').fetchone()[0], 5)
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual((read_objects(self.connection), self.classed()['failure']), (target, 'agent_failure'))
        # What was added since is held: a class of the Learning Applier's own, an observation with events, and one whose class
        # is not the one its kind gives. A seeded class with no such observation is not.
        self.connection.execute(insert, ('mine', 'mine', 'Mine', 'A class the Learning Applier added.'))
        self.assertEqual(observation_classes.held_rows(self.connection), 1)
        self.connection.execute("UPDATE experience_observations SET events_json='[\"a1\"]' WHERE id='rule'")
        self.connection.execute("UPDATE experience_observations SET class_id='wasted_effort' WHERE id='misc'")
        self.connection.execute("UPDATE experience_observations SET class_id='mine' WHERE id='failure'")
        self.assertEqual(observation_classes.held_rows(self.connection), 4)
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(self.connection, self.extensions, to=TARGETS)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {CLASSES: 4}})
        self.assertEqual(self.classed()['misc'], 'wasted_effort')
        result = upgrade.revert(self.connection, self.extensions, to=TARGETS, discard_rows=True)
        self.assertEqual((result['removed'], result['dropped_rows'], result['store']),
                         ([CLASSES, RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], {ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0, RUNS: 0, CLASSES: 4}, TARGETS))
        self.assertEqual(self.connection.execute('SELECT count(*) FROM experience_observations').fetchone()[0], 5)
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual(self.classed(), {'rule': 'owner_complaint', 'failure': 'agent_failure', 'problem': 'tool_problem',
                                          'pattern': None, 'misc': None})
        self.assertEqual((len(self.classes()), observation_classes.held_rows(self.connection)), (6, 0))
        # The earlier definition cannot be derived from a table that does not carry the class.
        with self.assertRaises(DomainError):
            observation_classes._earlier('CREATE TABLE experience_observations (\n id TEXT\n)')

    def test_the_action_digest_tables_start_empty_and_revert_keeps_their_rows_unless_told_to_drop_them(self):
        upgrade.apply(self.connection, self.extensions)
        for table in ('context_action_backlog', 'context_action_digests'):
            self.assertEqual(self.connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)
        # Only the digest admission may place an input in the digest directory.
        self.connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('driver','system','Driver','now','now')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                "INSERT INTO context_inputs(id,project_id,input_kind,operation,payload_json,submitted_by,created_at) "
                "VALUES(?,NULL,'general','add',?,'driver','now')",
                ('0' * 36, json.dumps({'path': 'foundation/action-digests/2026-11-24.md'})))
        self.connection.execute("INSERT INTO context_action_backlog(action_id,revision) VALUES('a1',1)")
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(self.connection, self.extensions, to=STEP_ASIDE)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {ACTION_DIGEST: 1}})
        result = upgrade.revert(self.connection, self.extensions, to=STEP_ASIDE, discard_rows=True)
        self.assertEqual((result['removed'], result['dropped_rows'], result['store']),
                         ([ACTION_DIGEST, EXTENSIONS, DELIVERIES, TARGETS, CLASSES, RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT],
                          {ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0, RUNS: 0, CLASSES: 0, TARGETS: 0, DELIVERIES: 0, EXTENSIONS: 0, ACTION_DIGEST: 1}, STEP_ASIDE))
        self.assertNotIn(('table', 'context_action_backlog'), read_objects(self.connection))
        self.assertNotIn(('trigger', 'context_action_digest_inputs'), read_objects(self.connection))
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual(action_digest.held_rows(self.connection), 0)

    def test_the_extensions_table_starts_empty_and_revert_keeps_its_rows_unless_told_to_drop_them(self):
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual(self.connection.execute('SELECT count(*) FROM extensions').fetchone()[0], 0)
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("INSERT INTO extensions(id,status,switches_json,in_effect_json) VALUES('network','on','{}','[]')")
        self.connection.execute("INSERT INTO extensions(id,status,switches_json,in_effect_json) VALUES('network','ready','{\"a1\": true}','[]')")
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(self.connection, self.extensions, to=ACTION_DIGEST)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {EXTENSIONS: 1}})
        result = upgrade.revert(self.connection, self.extensions, to=ACTION_DIGEST, discard_rows=True)
        self.assertEqual((result['removed'], result['dropped_rows'], result['store']),
                         ([EXTENSIONS, DELIVERIES, TARGETS, CLASSES, RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT],
                          {ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0, RUNS: 0, CLASSES: 0, TARGETS: 0, DELIVERIES: 0, EXTENSIONS: 1}, ACTION_DIGEST))
        self.assertNotIn(('table', 'extensions'), read_objects(self.connection))
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual(installed_extensions.held_rows(self.connection), 0)

    def test_the_delivery_record_starts_empty_and_revert_keeps_its_rows_unless_told_to_drop_them(self):
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual(extension_deliveries.held_rows(self.connection), 0)
        row = ("INSERT INTO extension_deliveries(id,agent_id,extension_id,entry_id,point,place,text_sha256,delivered_at) "
               "VALUES(?,?,?,?,?,?,?,?)")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(row, ('d0', 'a1', 'network', 'weekly', 'later', 'shown', '0' * 64, 'now'))
        self.connection.execute(row, ('d1', 'a1', 'network', 'note-people-mentioned', 'owner_message', 'shown', '0' * 64, 'now'))
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(self.connection, self.extensions, to=EXTENSIONS)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {DELIVERIES: 1}})
        result = upgrade.revert(self.connection, self.extensions, to=EXTENSIONS, discard_rows=True)
        self.assertEqual((result['removed'], result['dropped_rows'], result['store']),
                         ([DELIVERIES, TARGETS, CLASSES, RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], {ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0, RUNS: 0, CLASSES: 0, TARGETS: 0, DELIVERIES: 1},
                          EXTENSIONS))
        self.assertFalse(extension_deliveries.OBJECTS & set(read_objects(self.connection)))
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual(extension_deliveries.held_rows(self.connection), 0)

    def test_the_workflow_run_tables_start_empty_and_revert_keeps_their_rows_unless_told_to_drop_them(self):
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual(workflow_runs.held_rows(self.connection), 0)
        self.assertTrue((workflow_runs.OBJECTS - schedules.CHANGED) <= set(read_objects(self.connection)))
        agent = "INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('worker','agent','Worker','now','now')"
        self.connection.execute(agent)
        run = ("INSERT INTO workflow_runs(id,workflow_ref,agent_id,session,state,requested_by,requested_kind,queued_at) "
               "VALUES(?,'pack/flow','worker',?,?,?,?,'now')")
        for bad in (('r0', 'next', 'queued', 'worker', 'owner'), ('r0', 'fresh', 'waiting', 'worker', 'owner'),
                    ('r0', 'fresh', 'queued', 'worker', 'robot'), ('r0', 'fresh', 'queued', 'worker', 'schedule'),
                    ('r0', 'fresh', 'queued', None, 'owner')):
            with self.assertRaises(sqlite3.IntegrityError):
                self.connection.execute(run, bad)
        self.connection.execute(run, ('r1', 'fresh', 'queued', 'worker', 'owner'))
        self.connection.execute(run, ('r2', None, 'queued', None, 'schedule'))
        self.connection.execute(
            "INSERT INTO schedules(id,scope,name,created_by,created_at,updated_by,updated_at,when_json,action_kind,action_ref_json,status) "
            "VALUES('s1','global','pack/flow','worker','now','worker','now',"
            "'{\"cron\":\"0 3 * * *\",\"kind\":\"cron\",\"timezone\":\"UTC\"}','session',"
            "'{\"title\":\"flow\",\"type\":\"general\",\"workflow\":\"pack/flow\"}','active')")
        self.connection.execute("UPDATE schedules SET legacy_ref='{\"agent_id\":\"worker\",\"id\":\"s1\",\"table\":\"workflow_schedules\",\"timezone_was_null\":false}' WHERE id='s1'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("UPDATE schedules SET status='stopped' WHERE id='s1'")
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(self.connection, self.extensions, to=CLASSES)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {RUNS: 3}})
        result = upgrade.revert(self.connection, self.extensions, to=CLASSES, discard_rows=True)
        self.assertEqual((result['removed'], result['dropped_rows'], result['store']),
                         ([RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], {ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0, RUNS: 3}, CLASSES))
        self.assertFalse(workflow_runs.OBJECTS & set(read_objects(self.connection)))
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual(workflow_runs.held_rows(self.connection), 0)

    def test_schedules_upgrade_migrates_workflow_schedules_and_reverts_identically(self):
        path = self.path.with_name('before-schedules.sqlite3')
        database = Database(path, assembly=self.states[upgrade.STATES.index(LEDGER)][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('owner','human','Owner','now','now')")
        connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('worker','agent','Worker','now','now')")
        connection.execute(
            "INSERT INTO workflow_runs(id,workflow_ref,agent_id,session,state,requested_by,requested_kind,schedule_id,queued_at) "
            "VALUES('r1','pack/report','worker','fresh','done',NULL,'schedule','s-tz','2026-12-03T13:20:15Z')")
        connection.execute(
            "INSERT INTO workflow_schedules(id,workflow_ref,agent_id,cron,timezone,arguments_json,status,paused_reason,last_slot,created_by,created_at,updated_at) "
            "VALUES('s-tz','pack/report','worker','0 8-18 * * *','America/Manaus','{\"part\":\"north\"}','active',NULL,'2026-12-03T15:00:00.000000Z','owner','2026-12-03T13:20:10Z','2026-12-03T15:00:05Z')")
        connection.execute(
            "INSERT INTO workflow_schedules(id,workflow_ref,agent_id,cron,timezone,arguments_json,status,paused_reason,last_slot,created_by,created_at,updated_at) "
            "VALUES('s-null','pack/other','worker','0 3 * * *',NULL,'{}','paused','Paused by owner',NULL,'owner','2026-12-18T10:00:00Z','2026-12-18T11:00:00Z')")
        before_ws = connection.execute("SELECT * FROM workflow_schedules ORDER BY id").fetchall()
        before_wr = connection.execute("SELECT * FROM workflow_runs ORDER BY id").fetchall()

        with patch('qorqut.migration.schedules.zone_name', return_value='America/La_Paz'):
            first = upgrade.apply(connection, self.extensions)
        self.assertEqual((first['from'], first['added'], first['store']), (LEDGER, [SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], ABOUT))
        self.assertFalse(schedules.CHANGED & set(read_objects(connection)))
        self.assertTrue(schedules.OBJECTS <= set(read_objects(connection)))
        self.assertEqual(session_schedules.held_rows(connection), 0)

        rows_first = connection.execute("SELECT * FROM schedules ORDER BY id").fetchall()
        by_id = {row[0]: row for row in connection.execute(
            "SELECT id, revision, scope, project_id, name, created_by, created_at, updated_by, updated_at, "
            "when_json, occurrence_count, next_at, last_slot, action_kind, action_ref_json, status, paused_reason, "
            "paused_by, approval_json, legacy_ref FROM schedules ORDER BY id")}
        self.assertEqual(set(by_id), {'s-null', 's-tz'})
        self.assertEqual(by_id['s-tz'], (
            's-tz', 1, 'global', None, 'pack/report', 'owner', '2026-12-03T13:20:10Z', 'owner', '2026-12-03T15:00:05Z',
            '{"cron":"0 8-18 * * *","kind":"cron","timezone":"America/Manaus"}', 0,
            '2026-12-03T16:00:00.000000Z', '2026-12-03T15:00:00.000000Z', 'session',
            '{"arguments":{"part":"north"},"title":"report","toolkits":["pack"],"type":"general","workflow":"pack/report"}',
            'active', None, None, None,
            '{"agent_id":"worker","id":"s-tz","table":"workflow_schedules","timezone_was_null":false}'))
        self.assertEqual(by_id['s-null'], (
            's-null', 1, 'global', None, 'pack/other', 'owner', '2026-12-18T10:00:00Z', 'owner', '2026-12-18T11:00:00Z',
            '{"cron":"0 3 * * *","kind":"cron","timezone":"America/La_Paz"}', 0,
            None, None, 'session',
            '{"title":"other","toolkits":["pack"],"type":"general","workflow":"pack/other"}',
            'paused', 'Paused by owner', None, None,
            '{"agent_id":"worker","id":"s-null","table":"workflow_schedules","timezone_was_null":true}'))

        # Non-cron schedules are held by revert until discarded.
        connection.execute(
            "INSERT INTO schedules(id,scope,name,created_by,created_at,updated_by,updated_at,when_json,action_kind,action_ref_json,status) "
            "VALUES('s-once','global','pack/once','owner','now','owner','now',"
            "'{\"at\":\"2026-12-20T00:00:00Z\",\"kind\":\"once\",\"timezone\":\"UTC\"}','session',"
            "'{\"title\":\"once\",\"type\":\"general\",\"workflow\":\"pack/once\"}','active')")
        self.assertEqual(session_schedules.held_rows(connection), 1)
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(connection, self.extensions, to=LEDGER)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {SESSION_SCHEDULES: 1}})
        connection.execute("DELETE FROM schedules WHERE id='s-once'")

        reverted = upgrade.revert(connection, self.extensions, to=LEDGER)
        self.assertEqual((reverted['removed'], reverted['store'], reverted['dropped_rows']),
                         ([SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], LEDGER, {SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0}))
        self.assertFalse(schedules.OBJECTS & set(read_objects(connection)))
        self.assertEqual(connection.execute("SELECT * FROM workflow_schedules ORDER BY id").fetchall(), before_ws)
        self.assertEqual(connection.execute("SELECT * FROM workflow_runs ORDER BY id").fetchall(), before_wr)

        with patch('qorqut.migration.schedules.zone_name', return_value='America/La_Paz'):
            second = upgrade.apply(connection, self.extensions)
        self.assertEqual((second['from'], second['added'], second['store']), (LEDGER, [SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], ABOUT))
        self.assertEqual(connection.execute("SELECT * FROM schedules ORDER BY id").fetchall(), rows_first)

    def test_reminders_schedules_upgrade_maps_every_state_creates_no_occurrence_and_reverts_identically(self):
        path = self.path.with_name('before-reminders-schedules.sqlite3')
        database = Database(path, assembly=self.states[upgrade.STATES.index(BROADCASTS_SCHEDULES)][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        for identity, kind in (('owner', 'human'), ('worker', 'agent')):
            connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES(?,?,?,'now','now')",
                               (identity, kind, identity))
        connection.execute("INSERT INTO installation(id,installation_id,owner_principal_id,created_at,updated_at) "
                           "VALUES('service','00000000-0000-4000-8000-000000000000','owner','now','now')")
        columns = ('id,revision,project_id,creator_id,authority_principal_id,recipient_id,text,linked_item_json,time_critical,schedule,'
                   'timezone,state,generation,next_at,snoozed_until,due_at,current_occurrence_id,defer_until,created_at,updated_at')
        rows = [
            # id, recipient, schedule, tz, state, generation, next_at, snoozed_until, due_at, open occurrence, critical, text
            ('r-once', 'owner', None, None, 'scheduled', 1, '2026-12-20T10:00:00.000000Z', None, None, None, 0, 'once'),
            ('r-snoozed', 'owner', None, None, 'scheduled', 2, '2026-12-21T10:00:00.000000Z', '2026-12-21T10:00:00.000000Z', None, None, 0, 'snoozed'),
            ('r-cron', 'worker', '17 4 * * *', 'UTC', 'scheduled', 1, '2026-12-19T04:17:00.000000Z', None, None, None, 0, 'cron'),
            ('r-due-once', 'owner', None, None, 'due', 1, None, None, '2026-12-18T09:00:00.000000Z', 'o-due-once', 0, 'due once'),
            ('r-due-cron', 'worker', '0 9 * * *', 'America/La_Paz', 'due', 1, '2026-12-19T13:00:00.000000Z', None,
             '2026-12-18T13:00:00.000000Z', 'o-due-cron', 0, 'due cron'),
            ('r-dismissed', 'owner', None, None, 'dismissed', 1, None, None, '2026-12-01T09:00:00.000000Z', None, 0, 'dismissed'),
            ('r-cancelled', 'worker', '0 9 * * *', 'UTC', 'cancelled', 1, '2026-12-19T09:00:00.000000Z', None, None, None, 0, 'cancelled'),
            ('alert-15', 'owner', None, None, 'scheduled', 1, '2026-12-19T14:45:00.000000Z', None, None, None, 1, 'In 15 min: Call at 3:00 PM'),
            ('alert-5', 'owner', None, None, 'scheduled', 1, '2026-12-19T14:55:00.000000Z', None, None, None, 1, 'In 5 min: Call at 3:00 PM'),
        ]
        for n, (identity, recipient, schedule, zone, state, generation, next_at, snoozed, due_at, occurrence, critical, text) in enumerate(rows, 1):
            connection.execute(f"INSERT INTO reminders({columns}) VALUES(?,?,NULL,'owner','owner',?,?,NULL,?,?,?,?,?,?,?,?,?,NULL,"
                               "'2026-12-01T00:00:00.000000Z',?)",
                               (identity, n, recipient, text, critical, schedule, zone, state, generation, next_at, snoozed, due_at,
                                occurrence, f'2026-12-18T00:00:0{n}.000000Z'))
        for identity, reminder, closed in (('o-old', 'r-snoozed', 'snoozed'), ('o-dismissed', 'r-dismissed', 'dismissed'),
                                           ('o-due-once', 'r-due-once', None), ('o-due-cron', 'r-due-cron', None)):
            connection.execute("INSERT INTO reminder_occurrences(id,reminder_id,project_id,recipient_id,generation,due_at,created_at,closed_at,close_reason) "
                               "VALUES(?,?,NULL,'owner',1,?,'2026-12-18T09:00:00.000000Z',?,?)",
                               (identity, reminder, '2026-12-18T09:00:00.000000Z' if identity != 'o-due-cron' else '2026-12-18T13:00:00.000000Z',
                                None if closed is None else '2026-12-18T09:30:00.000000Z', closed))
        before = connection.execute(f'SELECT {columns} FROM reminders ORDER BY id').fetchall()
        before_o = connection.execute('SELECT * FROM reminder_occurrences ORDER BY id').fetchall()

        first = upgrade.apply(connection, self.extensions)
        self.assertEqual((first['from'], first['added'], first['store']), (BROADCASTS_SCHEDULES, [REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], ABOUT))
        self.assertEqual(connection.execute('SELECT * FROM reminder_occurrences ORDER BY id').fetchall(), before_o)  # none made, none closed
        self.assertEqual(connection.execute("SELECT count(*) FROM schedule_firings").fetchone()[0], 0)
        found = {r[0]: r[1:] for r in connection.execute(
            "SELECT id, status, paused_reason, next_at, json_extract(when_json,'$.kind'), json_extract(action_ref_json,'$.target'), revision "
            "FROM schedules WHERE json_extract(action_ref_json,'$.reminder_id') IS NOT NULL")}
        self.assertEqual(found, {
            'r-once': ('active', None, '2026-12-20T10:00:00.000000Z', 'once', 'owner', 1),
            'r-snoozed': ('active', None, '2026-12-21T10:00:00.000000Z', 'once', 'owner', 2),
            'r-cron': ('active', None, '2026-12-19T04:17:00.000000Z', 'cron', 'agent', 3),
            'r-due-once': ('paused', 'finished', None, 'once', 'owner', 4),
            'r-due-cron': ('active', None, '2026-12-19T13:00:00.000000Z', 'cron', 'agent', 5),
            'r-dismissed': ('ended', None, None, 'once', 'owner', 6),
            'r-cancelled': ('ended', None, None, 'cron', 'agent', 7),
            'alert-15': ('active', None, '2026-12-19T14:45:00.000000Z', 'once', 'owner', 8),
            'alert-5': ('active', None, '2026-12-19T14:55:00.000000Z', 'once', 'owner', 9)})
        self.assertEqual(connection.execute("SELECT json_extract(when_json,'$.at') FROM schedules WHERE id='alert-15'").fetchone(),
                         ('2026-12-19T14:45:00.000000Z',))
        self.assertEqual([r[1] for r in connection.execute('PRAGMA table_info(reminders)')],
                         ['id', 'project_id', 'creator_id', 'authority_principal_id', 'recipient_id', 'text', 'linked_item_json', 'time_critical',
                          'generation', 'due_at', 'current_occurrence_id', 'defer_until', 'created_at'])
        self.assertNotIn(('index', 'reminders_due'), read_objects(connection))
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("DELETE FROM reminders WHERE id='r-once'")        # reminders_no_delete came back
        schedules_first = connection.execute("SELECT * FROM schedules WHERE json_extract(action_ref_json,'$.reminder_id') IS NOT NULL ORDER BY id").fetchall()

        reverted = upgrade.revert(connection, self.extensions, to=BROADCASTS_SCHEDULES)
        self.assertEqual((reverted['removed'], reverted['store'], reverted['dropped_rows']),
                         ([REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], BROADCASTS_SCHEDULES, {REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0}))
        self.assertEqual(connection.execute(f'SELECT {columns} FROM reminders ORDER BY id').fetchall(), before)
        self.assertEqual(connection.execute('SELECT * FROM reminder_occurrences ORDER BY id').fetchall(), before_o)
        self.assertEqual(connection.execute("SELECT count(*) FROM schedules WHERE json_extract(action_ref_json,'$.reminder_id') IS NOT NULL").fetchone()[0], 0)
        self.assertIn(('index', 'reminders_due'), read_objects(connection))

        again = upgrade.apply(connection, self.extensions)
        self.assertEqual(again['added'], [REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT])
        self.assertEqual(connection.execute("SELECT * FROM schedules WHERE json_extract(action_ref_json,'$.reminder_id') IS NOT NULL ORDER BY id").fetchall(),
                         schedules_first)

    def test_routines_schedules_maps_every_state_keeps_the_cursor_and_reverts_the_routine_rows_exactly(self):
        path = self.path.with_name('before-routines-schedules.sqlite3')
        database = Database(path, assembly=self.states[upgrade.STATES.index(REMINDERS_SCHEDULES)][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        for identity, kind in (('owner', 'human'), ('worker', 'agent')):
            connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES(?,?,?,'now','now')",
                               (identity, kind, identity))
        connection.execute("INSERT INTO installation(id,installation_id,owner_principal_id,created_at,updated_at) "
                           "VALUES('service','00000000-0000-4000-8000-000000000000','owner','now','now')")
        connection.execute("INSERT INTO projects(id,slug,name,workspace,archived_at,created_at,updated_at) "
                           "VALUES('p-gone','gone','gone','gone','2026-12-01T00:00:00Z','2026-11-01T00:00:00Z','2026-12-01T00:00:00Z')")
        columns = 'namespace,project_id,id,name,scope,target,schedule,timezone,status,job_kind,arguments_json,timeout_seconds,metadata_json,revision,created_at,updated_at'
        rows = [
            ('global', None, 'rt-active', 'Active', 'global', 'root', '0 5 * * *', 'UTC', 'active', 'kind', '{}', 600,
             '{"why":"a","schedule_revision":3}', 3, '2026-11-01T00:00:00Z', '2026-11-02T00:00:00Z'),
            ('global', None, 'rt-paused', 'Paused', 'global', 'root', '0 6 * * *', 'UTC', 'paused', 'kind', '{}', 600,
             '{"schedule_revision":1}', 1, '2026-11-01T00:00:00Z', '2026-11-02T00:00:00Z'),
            ('global', None, 'rt-retired', 'Retired', 'global', 'root', '0 7 * * *', 'UTC', 'paused', 'kind', '{}', 600,
             '{"retired":true,"schedule_revision":2}', 2, '2026-11-01T00:00:00Z', '2026-11-02T00:00:00Z'),
            ('p-gone', 'p-gone', 'rt-archived', 'Archived', 'project', 'project', '0 8 * * *', 'UTC', 'active', 'kind', '{}', 600,
             '{"schedule_revision":1}', 1, '2026-11-01T00:00:00Z', '2026-11-02T00:00:00Z'),
        ]
        for row in rows:
            connection.execute(f'INSERT INTO routines({columns}) VALUES({",".join("?" * 16)})', row)
        connection.execute("INSERT INTO routine_slots VALUES('global','rt-active','global',3,'2026-12-18T05:00:00Z','2026-12-18T05:00:00Z',"
                           "'{\"done\":true}',1,'2026-12-18T05:00:00Z','2026-12-18T05:00:00Z')")
        before = connection.execute(f'SELECT {columns} FROM routines ORDER BY id').fetchall()
        before_slots = connection.execute('SELECT * FROM routine_slots').fetchall()

        applied = upgrade.apply(connection, self.extensions)
        self.assertEqual(applied['store'], ABOUT)
        found = {r[0]: r[1:] for r in connection.execute(
            "SELECT id, status, paused_reason, next_at, last_slot, json_extract(when_json,'$.cron'), json_extract(action_ref_json,'$.routine_id') "
            "FROM schedules WHERE action_kind='script'")}
        self.assertEqual(found, {
            'rt-active': ('active', None, '2026-12-19T05:00:00.000000Z', '2026-12-18T05:00:00.000000Z', '0 5 * * *', 'rt-active'),
            'rt-paused': ('paused', None, found['rt-paused'][2], None, '0 6 * * *', 'rt-paused'),
            'rt-retired': ('ended', None, None, None, '0 7 * * *', 'rt-retired'),
            'rt-archived': ('paused', 'Its project is archived', found['rt-archived'][2], None, '0 8 * * *', 'rt-archived')})
        self.assertEqual([r[1] for r in connection.execute('PRAGMA table_info(routines)')],
                         ['namespace', 'project_id', 'id', 'name', 'scope', 'target', 'job_kind', 'arguments_json', 'timeout_seconds',
                          'metadata_json', 'created_at'])
        self.assertEqual(connection.execute('SELECT * FROM routine_slots').fetchall(), before_slots)
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
        schedules_first = connection.execute("SELECT * FROM schedules WHERE action_kind='script' ORDER BY id").fetchall()

        upgrade.revert(connection, self.extensions, to=REMINDERS_SCHEDULES)
        self.assertEqual(connection.execute(f'SELECT {columns} FROM routines ORDER BY id').fetchall(), before)
        self.assertEqual(connection.execute('SELECT * FROM routine_slots').fetchall(), before_slots)
        self.assertEqual(connection.execute("SELECT count(*) FROM schedules WHERE action_kind='script'").fetchone()[0], 0)

        upgrade.apply(connection, self.extensions)
        self.assertEqual(connection.execute("SELECT * FROM schedules WHERE action_kind='script' ORDER BY id").fetchall(), schedules_first)

        # A paused routine retimed after the upgrade comes back with a newer schedule revision, so the old scheduler baselines it.
        connection.execute("UPDATE schedules SET when_json=json_set(when_json,'$.cron','0 9 * * *'), next_at=NULL, last_slot=NULL WHERE id='rt-paused'")
        upgrade.revert(connection, self.extensions, to=REMINDERS_SCHEDULES)
        retimed = connection.execute("SELECT schedule, json_extract(metadata_json,'$.schedule_revision') FROM routines WHERE id='rt-paused'").fetchone()
        self.assertEqual(retimed, ('0 9 * * *', 2))                       # the upgrade had it at revision 1
        untouched = connection.execute("SELECT json_extract(metadata_json,'$.schedule_revision') FROM routines WHERE id='rt-active'").fetchone()
        self.assertEqual(untouched, (3,))

    def reminders_before(self, name):
        path = self.path.with_name(name)
        database = Database(path, assembly=self.states[upgrade.STATES.index(BROADCASTS_SCHEDULES)][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        for identity, kind in (('owner', 'human'), ('worker', 'agent')):
            connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES(?,?,?,'now','now')",
                               (identity, kind, identity))
        connection.execute("INSERT INTO installation(id,installation_id,owner_principal_id,created_at,updated_at) "
                           "VALUES('service','00000000-0000-4000-8000-000000000000','owner','now','now')")
        return connection

    def test_reminders_schedules_revert_gives_a_repeating_reminder_without_a_next_time_its_next_slot_and_holds_paused_ones(self):
        connection = self.reminders_before('before-reminders-revert.sqlite3')
        columns = ('id,revision,project_id,creator_id,authority_principal_id,recipient_id,text,linked_item_json,time_critical,schedule,'
                   'timezone,state,generation,next_at,snoozed_until,due_at,current_occurrence_id,defer_until,created_at,updated_at')
        for n, identity in enumerate(('r-fresh', 'r-paused'), 1):
            connection.execute(f"INSERT INTO reminders({columns}) VALUES(?,?,NULL,'owner','owner','owner','Daily',NULL,0,'17 4 * * *','UTC',"
                               "'scheduled',1,'2026-12-19T04:17:00.000000Z',NULL,NULL,NULL,NULL,'2026-12-01T00:00:00.000000Z','2026-12-18T00:00:00.000000Z')",
                               (identity, n))
        upgrade.apply(connection, self.extensions)
        # Created or retimed just before the stop (the engine had not computed its slot yet), and one a person paused.
        connection.execute("UPDATE schedules SET next_at=NULL WHERE id IN ('r-fresh','r-paused')")
        connection.execute("UPDATE schedules SET status='paused', paused_reason='by the owner' WHERE id='r-paused'")
        with self.assertRaises(DomainError) as refused:
            upgrade.revert(connection, self.extensions, to=BROADCASTS_SCHEDULES)
        self.assertEqual(refused.exception.details['held_rows'], {REMINDERS_SCHEDULES: 1})
        self.assertEqual(connection.execute("SELECT count(*) FROM schedules WHERE id='r-fresh'").fetchone()[0], 1)   # nothing changed
        connection.execute("UPDATE schedules SET status='active', paused_reason=NULL WHERE id='r-paused'")
        upgrade.revert(connection, self.extensions, to=BROADCASTS_SCHEDULES)
        found = dict((r[0], r[1:]) for r in connection.execute("SELECT id,state,next_at FROM reminders"))
        for identity in ('r-fresh', 'r-paused'):
            state, next_at = found[identity]
            self.assertEqual(state, 'scheduled')
            self.assertIsNotNone(next_at, 'the old fire_due never picks up a repeating reminder without a next time')
            self.assertRegex(next_at, r'T04:17:00\.000000Z$')
            self.assertGreater(next_at, '2026-12-18')

    def test_reminders_schedules_ends_cleanup_reminders_of_roles_that_receive_none_and_revert_restores_them_exactly(self):
        connection = self.reminders_before('before-reminders-end.sqlite3')
        for identity, role in (('watcher', 'watcher'), ('applier', 'learning-applier'), ('boss', 'ordubashy')):
            connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES(?,'agent',?,'now','now')", (identity, identity))
            connection.execute("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,created_at,updated_at) "
                               "VALUES(?,?,?,?,?,'now','now')", (identity, identity, identity, '/w/' + identity, json.dumps({'role': {'id': role}})))
        columns = ('id,revision,project_id,creator_id,authority_principal_id,recipient_id,text,linked_item_json,time_critical,schedule,'
                   'timezone,state,generation,next_at,snoozed_until,due_at,current_occurrence_id,defer_until,created_at,updated_at')
        rows = [  # id, recipient, state, next_at, open occurrence, defer_until
            ('c-watcher', 'watcher', 'due', '2026-12-19T04:17:00.000000Z', 'o-watcher', '2026-12-18T20:00:00.000000Z'),
            ('c-applier', 'applier', 'scheduled', '2026-12-19T04:15:00.000000Z', None, None),
            ('c-boss', 'boss', 'due', '2026-12-19T04:10:00.000000Z', 'o-boss', None),
            ('x-watcher', 'watcher', 'scheduled', '2026-12-19T05:00:00.000000Z', None, None)]   # not a cleanup reminder
        for n, (identity, recipient, state, next_at, occurrence, defer) in enumerate(rows, 1):
            connection.execute(f"INSERT INTO reminders({columns}) VALUES(?,?,NULL,'owner','owner',?,?,NULL,0,'17 4 * * *','UTC',?,1,?,NULL,?,?,?,"
                               "'2026-12-01T00:00:00.000000Z',?)", (identity, n, recipient, 'Daily browser cleanup: x', state, next_at,
                                                                    '2026-12-18T04:17:00.000000Z' if occurrence else None, occurrence, defer,
                                                                    f'2026-12-18T00:00:0{n}.000000Z'))
            if occurrence:
                connection.execute("INSERT INTO reminder_occurrences(id,reminder_id,project_id,recipient_id,generation,due_at,created_at) "
                                   "VALUES(?,?,NULL,?,1,'2026-12-18T04:17:00.000000Z','2026-12-18T04:17:00.000000Z')", (occurrence, identity, recipient))
            if identity != 'x-watcher':
                connection.execute("INSERT INTO browser_cleanup_enrollments(agent_id,reminder_id,created_at) VALUES(?,?,'now')", (recipient, identity))
        before = connection.execute(f'SELECT {columns} FROM reminders ORDER BY id').fetchall()
        before_o = connection.execute('SELECT * FROM reminder_occurrences ORDER BY id').fetchall()

        upgrade.apply(connection, self.extensions)
        found = {r[0]: r[1:] for r in connection.execute(
            "SELECT id, status, next_at, paused_reason, json_extract(legacy_ref,'$.ended_by') FROM schedules "
            "WHERE json_extract(action_ref_json,'$.reminder_id') IS NOT NULL")}
        why = 'recipient receives no reminders'
        self.assertEqual(found, {'c-watcher': ('ended', None, None, why), 'c-applier': ('ended', None, None, why),
                                 'c-boss': ('active', '2026-12-19T04:10:00.000000Z', None, None),
                                 'x-watcher': ('active', '2026-12-19T05:00:00.000000Z', None, None)})
        closed = {r[0]: r[1] for r in connection.execute('SELECT id, close_reason FROM reminder_occurrences')}
        self.assertEqual(closed, {'o-watcher': 'cancelled', 'o-boss': None})
        self.assertEqual(connection.execute("SELECT current_occurrence_id FROM reminders WHERE id='c-watcher'").fetchone(), (None,))
        self.assertEqual(connection.execute("SELECT current_occurrence_id FROM reminders WHERE id='c-boss'").fetchone(), ('o-boss',))

        upgrade.revert(connection, self.extensions, to=BROADCASTS_SCHEDULES)
        self.assertEqual(connection.execute(f'SELECT {columns} FROM reminders ORDER BY id').fetchall(), before)
        self.assertEqual(connection.execute('SELECT * FROM reminder_occurrences ORDER BY id').fetchall(), before_o)
        self.assertIn('reminder_occurrences_close_once', {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger'")})

    def test_reminders_schedules_imports_a_queued_legacy_owner_reminder_before_cancelling_its_outbox_row(self):
        connection = self.reminders_before('before-reminders-legacy.sqlite3')
        connection.execute(
            "CREATE TABLE telegram_outbox(id TEXT PRIMARY KEY, source_kind TEXT, source_key TEXT, payload_json TEXT, state TEXT, "
            "error_code TEXT, error_message TEXT, revision INTEGER, next_attempt_at TEXT, agent_id TEXT, chat_name TEXT, created_at TEXT)")
        connection.execute("INSERT INTO principals(id,kind,display_name,active,created_at,updated_at) VALUES('gone','agent','gone',0,'now','now')")
        connection.executemany(
            "INSERT INTO telegram_outbox VALUES(?,?,?,?,?,NULL,NULL,1,?,?,'urgent','2026-12-17T10:00:00.000000Z')", [
                ('o1', 'owner_reminder', 'global/rem-1', '{"text":"Call the bank"}', 'queued', '2026-12-30T15:00:00.000000Z', 'worker'),
                ('o2', 'owner_reminder', 'global/rem-2', '{"text":"Asap"}', 'queued', None, 'owner'),
                ('o3', 'owner_reminder', 'global/rem-3', '{"text":"Revoked"}', 'queued', '2026-12-30T15:00:00.000000Z', 'gone'),
                ('o4', 'owner_reminder', 'global/rem-4', '{"text":"Already sent"}', 'sent', '2026-12-17T15:00:00.000000Z', 'worker')])
        reminders_schedules._admit_legacy_outbox(connection)
        outbox = connection.execute("SELECT id,state,error_code FROM telegram_outbox ORDER BY id").fetchall()
        connection.execute("DROP TABLE telegram_outbox")      # the store must match the chain for the upgrade itself
        upgrade.apply(connection, self.extensions)
        found = {r[0]: r[1:] for r in connection.execute(
            "SELECT r.id, r.text, r.recipient_id, r.creator_id, r.time_critical, s.status, s.next_at, json_extract(s.when_json,'$.kind'), "
            "json_extract(s.action_ref_json,'$.target') FROM reminders r JOIN schedules s ON s.id=r.id")}
        self.assertEqual(found['rem-1'], ('Call the bank', 'owner', 'worker', 1, 'active', '2026-12-30T15:00:00.000000Z', 'once', 'owner'))
        self.assertEqual(found['rem-2'][:4], ('Asap', 'owner', 'owner', 1))
        self.assertEqual(sorted(found), ['rem-1', 'rem-2'], 'a revoked creator and an already sent row are not imported')
        self.assertEqual(outbox,
                         [('o1', 'cancelled', 'reminder_migrated'), ('o2', 'cancelled', 'reminder_migrated'),
                          ('o3', 'cancelled', 'permission_revoked'), ('o4', 'sent', None)])

    def test_reminders_schedules_closes_queued_legacy_owner_reminder_rows_first(self):
        connection = sqlite3.connect(':memory:')
        connection.executescript(
            "CREATE TABLE reminders(id TEXT PRIMARY KEY);"
            "CREATE TABLE telegram_outbox(id TEXT PRIMARY KEY, source_kind TEXT, state TEXT, error_code TEXT, error_message TEXT, revision INTEGER);"
            "INSERT INTO reminders VALUES('imported');"
            "INSERT INTO telegram_outbox VALUES('imported','owner_reminder','queued',NULL,NULL,1),('alone','owner_reminder','queued',NULL,NULL,1),"
            "('sent','owner_reminder','sent',NULL,NULL,1),('new','reminder_occurrence','queued',NULL,NULL,1);")
        reminders_schedules._admit_legacy_outbox(connection)
        self.assertEqual(connection.execute("SELECT id,state,error_code,revision FROM telegram_outbox ORDER BY id").fetchall(),
                         [('alone', 'cancelled', 'legacy_reminder_removed', 2), ('imported', 'cancelled', 'reminder_migrated', 2),
                          ('new', 'queued', None, 1), ('sent', 'sent', None, 1)])
        # A store without the Telegram extension has no outbox: nothing to admit.
        reminders_schedules._admit_legacy_outbox(sqlite3.connect(':memory:'))

    def test_broadcasts_schedules_upgrade_migrates_and_reverts_identically(self):
        path = self.path.with_name('before-broadcasts-schedules.sqlite3')
        database = Database(path, assembly=self.states[upgrade.STATES.index(WORK_REMOVAL)][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('owner','human','Owner','now','now')")
        connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('worker','agent','Worker','now','now')")
        connection.execute("INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) VALUES('p1','alpha','/w/alpha','Alpha','now','now')")
        recips = json.dumps([{'agent_id': 'worker', 'project_id': None}])
        proj_recips = json.dumps([{'agent_id': 'worker', 'project_id': 'p1'}])

        rows = [
            ('b-cron', None, 'owner', 'Cron active', 'owner', 'inbox', 'Cron text', recips,
             '{"kind":"cron","next":"2026-12-13T10:00:00Z","schedule":"0 8-18 * * *","timezone":"America/Manaus"}',
             'active', None, 5, 0, '2026-12-19T12:00:00Z', 7, '2026-12-10T00:00:00Z', '2026-12-18T18:00:00Z'),
            ('b-int', None, 'owner', 'Interval active', 'owner', 'inbox', 'Int text', recips,
             '{"at":"2026-11-23T05:00:00Z","every_seconds":259200,"kind":"interval","next":"2026-11-23T05:00:00Z"}',
             'active', 20, 2, 1, '2026-12-20T05:00:00Z', 4, '2026-11-23T00:00:00Z', '2026-12-17T05:00:00Z'),
            ('b-paused', 'p1', 'owner', 'Paused mid-run', 'owner', 'input', 'Paused text', proj_recips,
             '{"at":"2026-12-01T00:00:00Z","every_seconds":300,"kind":"interval","next":"2026-12-01T00:00:00Z"}',
             'paused', None, 1, 0, '2026-12-21T00:00:00Z', 3, '2026-12-01T00:00:00Z', '2026-12-18T00:00:00Z'),
            ('b-once-fin', None, 'owner', 'Once done', 'owner', 'inbox', 'Once text', recips,
             '{"at":"2026-12-02T00:00:00Z","kind":"once","next":"2026-12-02T00:00:00Z"}',
             'paused', None, 1, 0, None, 2, '2026-12-01T00:00:00Z', '2026-12-02T00:00:00Z'),
            ('b-cancel', None, 'owner', 'Cancelled', 'owner', 'inbox', 'Cancel text', recips,
             '{"kind":"cron","next":"2026-11-16T13:00:00Z","schedule":"0 9 * * *","timezone":"America/Manaus"}',
             'cancelled', None, 3, 0, '2026-11-19T13:00:00Z', 5, '2026-11-15T00:00:00Z', '2026-11-20T00:00:00Z'),
        ]
        for row in rows:
            connection.execute(
                'INSERT INTO broadcasts(id,project_id,sender_id,name,created_by,delivery,message,recipients_json,'
                'timing_json,status,max_occurrences,occurrence_count,manual_count,next_due_at,revision,created_at,updated_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                row,
            )
        connection.execute(
            "INSERT INTO broadcast_deliveries(broadcast_id,occurrence,recipient_id,project_id,state,payload_json,created_at,finished_at) "
            "VALUES('b-cron',1,'worker',NULL,'delivered','{}','2026-12-18T18:00:00Z','2026-12-18T18:00:01Z')"
        )
        connection.execute(
            "INSERT INTO broadcast_deliveries(broadcast_id,occurrence,recipient_id,project_id,state,payload_json,created_at) "
            "VALUES('b-paused',1,'worker','p1','pending',?,'now')", (json.dumps({'delivery': 'input'}),))
        before_b = connection.execute('SELECT * FROM broadcasts ORDER BY id').fetchall()
        before_bd = connection.execute('SELECT * FROM broadcast_deliveries ORDER BY broadcast_id,occurrence,recipient_id').fetchall()

        connection.execute(
            "INSERT INTO signoffs(id,review_scope_kind,proposer_principal_id,operation_name,operation_version,"
            "proposal_revision,payload_hash,change_set,preview_json,expected_targets_json,policy_binding_json,"
            "affected_scope_json,state,updated_sequence,created_at,updated_at) "
            "VALUES('removed-card','global','owner','workflow_schedule_set',1,1,'hash',x'00','{}','[]','{}','{}','pending',1,'old','old')")
        connection.execute("UPDATE change_sequences SET value=1 WHERE name='signoffs'")

        first = upgrade.apply(connection, self.extensions)
        self.assertEqual((first['from'], first['added'], first['store']),
                         (WORK_REMOVAL, [BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], ABOUT))
        self.assertEqual(first['held_rows'][BROADCASTS_SCHEDULES], 0)
        state, error = connection.execute("SELECT state,error_json FROM signoffs WHERE id='removed-card'").fetchone()
        self.assertEqual((state, json.loads(error)['message']), ('conflicted', 'the tool was replaced; ask again'))
        self.assertNotIn(('index', broadcasts_schedules.LEGACY_INDEX), read_objects(connection))

        self.assertEqual(connection.execute("SELECT state,detail FROM broadcast_deliveries WHERE broadcast_id='b-paused'").fetchone(),
                         ('denied', 'scheduled terminal input was removed'))

        manual_rows = connection.execute(
            "SELECT occurrence, state, payload_json FROM broadcast_deliveries WHERE broadcast_id='b-int' ORDER BY occurrence"
        ).fetchall()
        self.assertEqual(len(manual_rows), 1)
        self.assertEqual((manual_rows[0][0], manual_rows[0][1], json.loads(manual_rows[0][2])['trigger']),
                         (1, 'pending', 'manual'))

        rows_first = connection.execute('SELECT * FROM schedules ORDER BY id').fetchall()
        by_id = {r[0]: dict(zip([c[0] for c in connection.execute('SELECT * FROM schedules LIMIT 0').description], r))
                 for r in rows_first}
        self.assertEqual((by_id['b-cron']['status'], by_id['b-cron']['next_at'], by_id['b-cron']['revision']),
                         ('active', '2026-12-19T12:00:00Z', 7))
        self.assertEqual(json.loads(by_id['b-int']['when_json']),
                         {'at': '2026-11-23T05:00:00Z', 'every': 3, 'kind': 'interval',
                          'max_occurrences': 20, 'timezone': 'UTC', 'unit': 'days'})
        self.assertEqual((by_id['b-paused']['scope'], by_id['b-paused']['project_id'], by_id['b-paused']['status'],
                          by_id['b-paused']['paused_reason'], by_id['b-paused']['next_at']),
                         ('project', 'p1', 'paused', None, '2026-12-21T00:00:00Z'))
        self.assertEqual((by_id['b-once-fin']['status'], by_id['b-once-fin']['paused_reason'], by_id['b-once-fin']['next_at']),
                         ('paused', 'finished', None))
        self.assertEqual((by_id['b-cancel']['status'], by_id['b-cancel']['next_at']), ('ended', None))

        reverted = upgrade.revert(connection, self.extensions, to=WORK_REMOVAL)
        self.assertEqual((reverted['removed'], reverted['store'], reverted['dropped_rows']),
                         ([BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], WORK_REMOVAL, {BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0}))
        self.assertIn(('index', broadcasts_schedules.LEGACY_INDEX), read_objects(connection))
        expected_b = [(*r[:12], 0, *r[13:]) if r[0] == 'b-int' else r for r in before_b]
        self.assertEqual(connection.execute('SELECT * FROM broadcasts ORDER BY id').fetchall(), expected_b)
        self.assertEqual(
            connection.execute("SELECT * FROM broadcast_deliveries WHERE broadcast_id='b-cron'").fetchall(),
            [row for row in before_bd if row[0] == 'b-cron'],
        )

        connection.execute(
            "UPDATE broadcasts SET timing_json='{\"kind\":\"interval\",\"every_seconds\":45,\"at\":\"now\",\"next\":\"now\"}' "
            "WHERE id='b-paused'"
        )
        with self.assertRaises(DomainError) as bad:
            upgrade.apply(connection, self.extensions)
        self.assertEqual(bad.exception.code, 'validation_error')
        connection.execute(
            "UPDATE broadcasts SET timing_json='{\"at\":\"2026-12-01T00:00:00Z\",\"every_seconds\":300,\"kind\":\"interval\",\"next\":\"2026-12-01T00:00:00Z\"}' "
            "WHERE id='b-paused'"
        )

        second = upgrade.apply(connection, self.extensions)
        self.assertEqual((second['from'], second['added'], second['store']),
                         (WORK_REMOVAL, [BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], ABOUT))
        self.assertEqual(connection.execute('SELECT * FROM schedules ORDER BY id').fetchall(), rows_first)

    def test_revert_gives_the_old_dispatcher_an_anchor_and_a_next_slot_for_rows_made_after_the_upgrade(self):
        path = self.path.with_name('before-broadcasts-revert-fix.sqlite3')
        database = Database(path, assembly=self.states[upgrade.STATES.index(WORK_REMOVAL)][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('owner','human','Owner','now','now')")
        upgrade.apply(connection, self.extensions)
        recips = json.dumps([{'agent_id': 'owner', 'project_id': None}])
        rows = [
            # (id, when, next_at, last_slot)
            ('m-noat', {'kind': 'interval', 'every': 1, 'unit': 'hours', 'timezone': 'UTC'}, '2026-12-19T01:00:00Z', None),
            ('m-slot', {'kind': 'interval', 'every': 1, 'unit': 'hours', 'timezone': 'UTC'}, None, '2026-12-19T00:00:00Z'),
            ('m-null', {'kind': 'interval', 'every': 1, 'unit': 'hours', 'timezone': 'UTC'}, None, None),
            ('m-cron', {'kind': 'cron', 'cron': '0 7 * * *', 'timezone': 'America/Manaus'}, None, None),
        ]
        for identity, when, next_at, last_slot in rows:
            connection.execute(
                'INSERT INTO broadcasts(id,project_id,sender_id,created_by,delivery,message,recipients_json,created_at) '
                "VALUES(?,NULL,'owner','owner','inbox','hi',?,'2026-12-18T00:00:00Z')", (identity, recips))
            connection.execute(
                'INSERT INTO schedules(id,scope,name,created_by,created_at,updated_at,when_json,next_at,last_slot,'
                "action_kind,action_ref_json,status) VALUES(?,'global',?,'owner','2026-12-18T00:00:00Z','2026-12-18T00:00:00Z',?,?,?,"
                "'message',?,'active')",
                (identity, identity, json.dumps(when), next_at, last_slot, json.dumps({'broadcast_id': identity})))
        upgrade.revert(connection, self.extensions, to=WORK_REMOVAL)
        legacy = {r[0]: (json.loads(r[1]), r[2]) for r in connection.execute(
            'SELECT id,timing_json,next_due_at FROM broadcasts')}
        # The old dispatcher reads timing["at"] for every interval row and needs a due time to fire.
        self.assertEqual(legacy['m-noat'][0]['at'], '2026-12-19T01:00:00Z')
        self.assertEqual(legacy['m-slot'][0]['at'], '2026-12-19T00:00:00Z')
        self.assertIn('at', legacy['m-null'][0])
        for identity, (timing, next_due_at) in legacy.items():
            if timing['kind'] == 'interval':
                self.assertIn('at', timing, identity)
            self.assertIsNotNone(next_due_at, identity)

    def test_the_watcher_tables_start_empty_and_revert_keeps_their_rows_unless_told_to_drop_them(self):
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual(watcher_runs.held_rows(self.connection), 0)
        self.assertTrue(watcher_runs.OBJECTS <= set(read_objects(self.connection)))
        self.connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('watcher','agent','Watcher','now','now')")
        run = ("INSERT INTO watcher_runs(id,state,slot,window_start,window_end,agent_id,attempts,queued_at) "
               "VALUES(?,'running',?,?,?,'watcher',1,'now')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("INSERT INTO watcher_runs(id,state,slot,window_start,window_end,attempts,queued_at) "
                                    "VALUES('r0','waiting','2026-11-22T03:00:00Z','2026-11-22T02:00:00Z',"
                                    "'2026-11-22T03:00:00Z',0,'now')")
        self.connection.execute(run, ('r1', '2026-11-22T03:00:00Z', '2026-11-22T02:00:00Z', '2026-11-22T03:00:00Z'))
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(run, ('r2', '2026-11-22T03:00:00Z', '2026-11-22T02:00:00Z', '2026-11-22T03:00:00Z'))
        self.connection.execute("INSERT INTO watcher_items(id,run_id,position,kind,text,evidence,created_at) "
                                "VALUES('i1','r1',1,'stalled_work','The Task went quiet.','task:abc','now')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("INSERT INTO watcher_items(id,run_id,position,kind,text,evidence,created_at) "
                                    "VALUES('i2','r1',2,'other','x','y','now')")
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(self.connection, self.extensions, to=PUBLIC_IDS)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {WATCHER_RUNS: 1}})
        result = upgrade.revert(self.connection, self.extensions, to=PUBLIC_IDS, discard_rows=True)
        self.assertEqual((result['removed'], result['dropped_rows'], result['store']),
                         ([WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT],
                          {WATCHER_RUNS: 1, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0}, PUBLIC_IDS))
        self.assertFalse(watcher_runs.OBJECTS & set(read_objects(self.connection)))
        self.assertEqual(self.connection.execute("SELECT display_name FROM principals WHERE id='watcher'").fetchone(), ('Watcher',))
        upgrade.apply(self.connection, self.extensions)
        self.assertEqual(watcher_runs.held_rows(self.connection), 0)

    def test_a_store_at_the_target_is_recognised_and_left_as_it_is(self):
        connection = self.at_target()
        connection.execute("INSERT INTO synthetic_records(id,value) VALUES('test','kept')")
        objects = read_objects(connection)
        digest = self.states[-1][0].target.digest
        self.assertEqual(upgrade.inspect(connection, self.extensions), {
            'store': ABOUT, 'applied': [RULE_CHECKS, PROJECT_HIERARCHY, STEP_ASIDE, ACTION_DIGEST, EXTENSIONS, DELIVERIES, TARGETS, CLASSES, RUNS,
                                            ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT],
            'pending': [], 'held_rows': {RULE_CHECKS: 0, PROJECT_HIERARCHY: 0, STEP_ASIDE: 0, ACTION_DIGEST: 0, EXTENSIONS: 0,
                                         DELIVERIES: 0, TARGETS: 0, CLASSES: 0, RUNS: 0, ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0}, 'digest': digest,
            'target_digest': digest})
        result = upgrade.apply(connection, self.extensions)
        self.assertEqual((result['from'], result['added'], result['store']), (ABOUT, [], ABOUT))
        self.assertEqual(read_objects(connection), objects)
        # Walked back, the base it reaches is exactly the one an earlier build creates.
        result = upgrade.revert(connection, self.extensions, to=BASE)
        self.assertEqual((result['from'], result['removed'], result['dropped_rows']),
                         (ABOUT, [RULE_CHECKS, PROJECT_HIERARCHY, STEP_ASIDE, ACTION_DIGEST, EXTENSIONS, DELIVERIES, TARGETS, CLASSES, RUNS,
                                      ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT],
                          {ATTENTION: 0, FLARES: 0, CALENDAR_TASKS: 0, PUBLIC_IDS: 0, WATCHER_RUNS: 0, SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0, RUNS: 0, CLASSES: 0, TARGETS: 0, DELIVERIES: 0, EXTENSIONS: 0, ACTION_DIGEST: 0, STEP_ASIDE: 0,
                           PROJECT_HIERARCHY: 0, RULE_CHECKS: 0}))
        self.assertEqual(read_objects(connection), read_objects(self.connection))
        self.assertEqual(connection.execute('SELECT value FROM synthetic_records').fetchall(), [('kept',)])

    def test_the_step_aside_index_allows_several_blocked_inputs_and_its_revert_refuses_while_they_exist(self):
        upgrade.apply(self.connection, self.extensions)
        self.connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('owner','human','Owner','now','now')")
        for number, state in enumerate(('blocked', 'blocked', 'processing'), 1):
            self.connection.execute(
                "INSERT INTO context_inputs(id,input_kind,operation,payload_json,submitted_by,created_at,state) "
                "VALUES(?,'general','add','{}','owner','now',?)", (f'{number:036d}', state))
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("INSERT INTO context_inputs(id,input_kind,operation,payload_json,submitted_by,created_at,state) "
                                    "VALUES(?,'general','add','{}','owner','now','processing')", ('4' * 36,))
        target = read_objects(self.connection)
        self.assertEqual(upgrade.inspect(self.connection, self.extensions)['held_rows'][STEP_ASIDE], 2)
        for discard_rows in (False, True):
            with self.assertRaises(DomainError):
                upgrade.revert(self.connection, self.extensions, to=PROJECT_HIERARCHY, discard_rows=discard_rows)
            self.assertEqual(read_objects(self.connection), target)
        self.assertEqual(self.connection.execute('SELECT count(*) FROM context_inputs').fetchone()[0], 3)

    def test_an_unknown_state_to_revert_to_is_refused(self):
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(self.connection, self.extensions, to='missing')
        self.assertEqual(refusal.exception.code, 'validation_error')

    def test_a_store_off_the_chain_is_refused_unchanged_with_its_differences_from_every_state(self):
        objects = read_objects(self.connection)
        # Another extension selection composes other states, so the store matches none of them.
        with self.assertRaises(DomainError) as refusal:
            upgrade.apply(self.connection)
        self.assertEqual(refusal.exception.code, 'invalid_database')
        details = refusal.exception.to_dict()['details']
        self.assertEqual(set(details['states']), set(upgrade.STATES))
        self.assertIn('unexpected table synthetic_records', details['states'][BASE])
        self.assertEqual(details['identity'], [['qorqut-v1.2', 1, self.states[0][0].target.digest]])
        self.assertEqual(read_objects(self.connection), objects)
        # One object outside the composition is enough, in either direction.
        self.connection.execute('CREATE INDEX unexpected ON synthetic_records(value)')
        objects = read_objects(self.connection)
        for command in (upgrade.inspect, upgrade.apply, lambda *arguments: upgrade.revert(*arguments, to=BASE)):
            with self.assertRaises(DomainError):
                command(self.connection, self.extensions)
        self.assertEqual(read_objects(self.connection), objects)
        self.connection.execute('DROP INDEX unexpected')
        # The right objects under another identity are not this composition's store either.
        self.connection.execute(f"UPDATE {IDENTITY_TABLE} SET digest='0' WHERE id='target'")
        with self.assertRaises(DomainError) as refusal:
            upgrade.apply(self.connection, self.extensions)
        self.assertIn('changed target identity', refusal.exception.to_dict()['details']['states'][BASE])

    def command(self, *arguments, ownership=None):
        with patch.object(upgrade, 'instance_paths_from_arguments',
                          return_value=SimpleNamespace(database=self.path, instance_root=self.path.parent)), \
                patch.object(upgrade, 'NO_EXTENSIONS', self.extensions), \
                patch.object(upgrade, 'InstanceOwnership') as owner, redirect_stdout(io.StringIO()) as output:
            if ownership is not None:
                owner.return_value.acquire.side_effect = ownership
            status = upgrade.main([*arguments, '--instance-root', str(self.path.parent)])
        return status, json.loads(output.getvalue()), owner

    def test_cli_inspect_is_read_only_and_takes_no_ownership(self):
        objects = read_objects(self.connection)
        status, response, owner = self.command('inspect')
        self.assertEqual((status, response['ok'], response['result']['store'], response['result']['pending']),
                         (0, True, BASE, [RULE_CHECKS, PROJECT_HIERARCHY, STEP_ASIDE, ACTION_DIGEST, EXTENSIONS, DELIVERIES, TARGETS, CLASSES,
                                          RUNS, ATTENTION, FLARES, CALENDAR_TASKS, PUBLIC_IDS, WATCHER_RUNS, SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]))
        owner.assert_not_called()
        self.assertEqual(read_objects(self.connection), objects)

    def test_cli_apply_and_revert_hold_exclusive_ownership_and_release_it(self):
        for arguments, store in ((('apply',), ABOUT), (('revert', '--to', BASE), BASE)):
            status, response, owner = self.command(*arguments)
            self.assertEqual((status, response['ok'], response['result']['store']), (0, True, store))
            owner.return_value.acquire.assert_called_once_with()
            owner.return_value.acquire.return_value.release.assert_called_once_with()

    def test_cli_refuses_before_opening_the_store_when_the_instance_is_owned_or_the_request_is_unclear(self):
        objects = read_objects(self.connection)
        with patch.object(upgrade.sqlite3, 'connect') as connect:
            for arguments in (('apply',), ('revert', '--to', BASE)):
                status, response, _ = self.command(*arguments, ownership=DomainError('instance_in_use', 'Service owns instance'))
                self.assertEqual((status, response['error']['code']), (1, 'instance_in_use'))
            for arguments in (('revert',), ('apply', '--to', BASE), ('inspect', '--discard-rows')):
                status, response, owner = self.command(*arguments)
                self.assertEqual((status, response['error']['code']), (1, 'validation_error'))
                owner.assert_not_called()
            connect.assert_not_called()
        self.assertEqual(read_objects(self.connection), objects)


class OrdubashyUpgradeTests(unittest.TestCase):
    """Offline, on-disk fixtures only: history is not new input, a grant, or proof."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.extensions = ExtensionSet((SyntheticExtension(),))
        self.states = upgrade.chain(self.extensions, tables=())
        self.new_tables = (
            'signoff_submissions', 'signoff_submission_state',
            'owner_authority_rollout', 'owner_authority_scopes',
            'owner_authority_grants', 'owner_authority_effects',
            'task_outcomes', 'task_outcome_evidence', 'signoff_submission_tasks', 'intake_ledger',
            'inbox_reads', 'native_held_inputs',
        )

    def store(self, state, name='operations'):
        path = Path(self.directory.name).resolve() / (name + '.sqlite3')
        database = Database(path, assembly=self.states[upgrade.STATES.index(state)][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        connection.execute('PRAGMA foreign_keys=ON')
        return path, connection

    def seed_history(self, connection):
        connection.execute("INSERT INTO synthetic_records(id,value) VALUES('legacy','kept')")
        connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) "
                           "VALUES('owner','human','Owner','now','now')")
        connection.execute("INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) "
                           "VALUES('p1','alpha','/w/alpha','Alpha','now','now')")
        connection.execute("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) "
                           "VALUES('p1','legacy-task','An unresolved owner request','open','owner','now','now')")
        connection.execute("INSERT INTO signoffs(id,review_scope_kind,proposer_principal_id,operation_name,"
                           "operation_version,proposal_revision,payload_hash,change_set,preview_json,expected_targets_json,"
                           "policy_binding_json,affected_scope_json,state,updated_sequence,decision_json,created_at,updated_at) "
                           "VALUES('legacy-card','global','owner','legacy_send',1,1,'old-digest',X'00','{}','[]','{}','{}',"
                           "'approved',1,'{\"approved_by\":\"owner\"}','now','now')")

    def history(self, connection):
        return {table: connection.execute(f'SELECT * FROM {table}').fetchall()
                for table in ('principals', 'projects', 'tasks', 'signoffs', 'synthetic_records')}

    def assert_empty_ledgers(self, connection):
        for table in self.new_tables:
            with self.subTest(table=table):
                self.assertEqual(connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)

    def test_predecessor_upgrade_preserves_history_and_never_mints_input_authority_or_evidence(self):
        path, connection = self.store(WATCHER_RUNS)
        self.seed_history(connection)
        before = self.history(connection)
        old_objects = read_objects(connection)
        result = upgrade.apply(connection, self.extensions)
        self.assertEqual((result['from'], result['added'], result['store']),
                         (WATCHER_RUNS, [SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], ABOUT))
        self.assertEqual(self.history(connection), before)
        self.assert_empty_ledgers(connection)
        objects = read_objects(connection)
        kept = [key for key in old_objects if key not in schedules.CHANGED and key not in delegation_tables.REMOVES and key not in delegation_columns.CHANGED and key not in delegation_columns.REMOVES and key not in viewbox_tables.REMOVES and key not in terminal_control_removal.REMOVES and key not in worker_current_work_removal.REMOVES and key not in broadcasts_schedules.CHANGED and key not in reminders_schedules.CHANGED and key not in routines_schedules.CHANGED]
        self.assertEqual({key: objects[key] for key in kept}, {key: old_objects[key] for key in kept})
        self.assertEqual(set(objects) - set(old_objects),
                         signoff_submissions.OBJECTS | ordubashy_authority.OBJECTS | task_outcomes.OBJECTS
                         | signoff_submission_tasks.OBJECTS | signoff_recipients.OBJECTS | instruction_receipts.OBJECTS | outbound_attempts.OBJECTS | intake_ledger.OBJECTS
                         | schedules.OBJECTS | sessions.OBJECTS | native_chat_held_inputs.OBJECTS | inbox_deliveries.OBJECTS | public_acts.OBJECTS | signoff_about_tasks.OBJECTS)
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertEqual(connection.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
        # A restart sees the committed target and does not replay the old approval.
        restarted = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(restarted.close)
        result = upgrade.apply(restarted, self.extensions)
        self.assertEqual((result['from'], result['added'], result['store']), (ABOUT, [], ABOUT))
        self.assertEqual(self.history(restarted), before)
        self.assert_empty_ledgers(restarted)
        database = Database(path, assembly=self.states[-1][0])
        self.addCleanup(database.close)
        database.open_existing()

    def test_held_input_transform_refuses_to_drop_rows_until_discarded(self):
        _, connection = self.store(ROUTINES_SCHEDULES)
        connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) "
                           "VALUES('worker','agent','Worker','now','now')")
        connection.execute("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,created_at,updated_at) "
                           "VALUES('worker','worker','Worker','/workspace','{}','now','now')")
        connection.execute("INSERT INTO compactions(id,agent_id,reason,requested_at,request_json,listed_from,listed_until) "
                           "VALUES('compact-1','worker','context','now','{}','now','later')")
        result = upgrade.apply(connection, self.extensions)
        self.assertEqual((result['from'], result['added'], result['store']),
                         (ROUTINES_SCHEDULES, [HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], ABOUT))
        connection.execute("INSERT INTO native_held_inputs(id,agent_id,principal_id,compaction_id,source_key,request_hash,body,sequence,state,created_at) "
                           "VALUES('held-1','worker','worker','compact-1','chat:key',?, 'hello',1,'held','now')", ('a' * 64,))
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(connection, self.extensions, to=ROUTINES_SCHEDULES)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {HELD_INPUTS: 1}})
        reverted = upgrade.revert(connection, self.extensions, to=ROUTINES_SCHEDULES, discard_rows=True)
        self.assertEqual((reverted['removed'], reverted['dropped_rows'], reverted['store']),
                         ([HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], {HELD_INPUTS: 1, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0}, ROUTINES_SCHEDULES))
        self.assertNotIn(('table', 'native_held_inputs'), read_objects(connection))
        upgrade.apply(connection, self.extensions)
        self.assertEqual(native_chat_held_inputs.held_rows(connection), 0)

    def test_each_additive_intermediate_state_is_recognised_and_reaches_the_exact_target(self):
        cases = ((WATCHER_RUNS, [SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (SUBMISSIONS, [AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (AUTHORITY, [OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (OUTCOMES, [FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (FOLLOWUPS, [RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (RECIPIENTS, [INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (INSTRUCTIONS, [OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (OUTBOUND, [LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (LEDGER, [SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (SCHEDULES, [SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (SESSIONS, [SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (SESSION_SCHEDULES, [COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (COLUMNS, [DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (DELEGATION, [VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (VIEWBOX, [TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (TERMINAL_REMOVAL, [WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (ROUTINES_SCHEDULES, [HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]), (HELD_INPUTS, [INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]),
                 (INBOX_DELIVERIES, [REOPENING, PUBLIC_ACTS, ABOUT]), (REOPENING, [PUBLIC_ACTS, ABOUT]), (PUBLIC_ACTS, [ABOUT]), (ABOUT, []))
        for state, pending in cases:
            with self.subTest(state=state):
                _, connection = self.store(state, name=state)
                self.seed_history(connection)
                before = self.history(connection)
                self.assertEqual(upgrade.inspect(connection, self.extensions)['pending'], pending)
                result = upgrade.apply(connection, self.extensions)
                self.assertEqual((result['from'], result['added'], result['store']), (state, pending, ABOUT))
                self.assertEqual(read_objects(connection), self.states[-1][1])
                self.assertEqual(self.history(connection), before)
                self.assert_empty_ledgers(connection)
                # An empty ledger may be rolled back without altering any legacy data.
                result = upgrade.revert(connection, self.extensions, to=WATCHER_RUNS)
                self.assertEqual((result['removed'], result['store'], result['dropped_rows']),
                                 ([SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT], WATCHER_RUNS,
                                  {SUBMISSIONS: 0, AUTHORITY: 0, OUTCOMES: 0, FOLLOWUPS: 0, RECIPIENTS: 0, INSTRUCTIONS: 0, OUTBOUND: 0, LEDGER: 0, SCHEDULES: 0, SESSIONS: 0, SESSION_SCHEDULES: 0, COLUMNS: 0, DELEGATION: 0, VIEWBOX: 0, TERMINAL_REMOVAL: 0, WORK_REMOVAL: 0, BROADCASTS_SCHEDULES: 0, REMINDERS_SCHEDULES: 0, ROUTINES_SCHEDULES: 0, HELD_INPUTS: 0, INBOX_DELIVERIES: 0, REOPENING: 0, PUBLIC_ACTS: 0, ABOUT: 0}))
                self.assertEqual(read_objects(connection), self.states[upgrade.STATES.index(WATCHER_RUNS)][1])
                self.assertEqual(self.history(connection), before)

    def test_a_failure_after_any_additive_transform_rolls_back_objects_and_identity(self):
        for transform in (signoff_submissions, ordubashy_authority, task_outcomes, signoff_submission_tasks, signoff_recipients, instruction_receipts, outbound_attempts, intake_ledger, schedules, broadcasts_schedules, reminders_schedules, routines_schedules, native_chat_held_inputs, inbox_deliveries, outcome_reopening, signoff_about_tasks):
            with self.subTest(transform=transform.NAME):
                _, connection = self.store(WATCHER_RUNS, name=transform.NAME)
                self.seed_history(connection)
                before = list(connection.iterdump())
                forward = transform.forward

                def interrupted(db, objects):
                    forward(db, objects)
                    raise DomainError('simulated_interruption', 'Stopped after DDL, before the next state')

                with patch.object(transform, 'forward', side_effect=interrupted):
                    with self.assertRaises(DomainError) as refusal:
                        upgrade.apply(connection, self.extensions)
                self.assertEqual(refusal.exception.code, 'simulated_interruption')
                self.assertFalse(connection.in_transaction)
                self.assertEqual(list(connection.iterdump()), before)
                self.assertEqual(upgrade.inspect(connection, self.extensions)['store'], WATCHER_RUNS)
                self.assertEqual(upgrade.apply(connection, self.extensions)['added'], [SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT])

    def test_revert_failure_restores_all_later_ledgers_and_target_identity(self):
        _, connection = self.store(ABOUT)
        self.seed_history(connection)
        before = list(connection.iterdump())
        backward = ordubashy_authority.backward

        def interrupted(db):
            backward(db)
            raise DomainError('simulated_interruption', 'Stopped after dropping empty authority tables')

        with patch.object(ordubashy_authority, 'backward', side_effect=interrupted):
            with self.assertRaises(DomainError) as refusal:
                upgrade.revert(connection, self.extensions, to=WATCHER_RUNS)
        self.assertEqual(refusal.exception.code, 'simulated_interruption')
        self.assertFalse(connection.in_transaction)
        self.assertEqual(list(connection.iterdump()), before)
        self.assertEqual(upgrade.inspect(connection, self.extensions)['store'], ABOUT)

    def test_private_instruction_history_is_immutable_even_during_forced_rollback(self):
        _, connection = self.store(RECIPIENTS)
        self.seed_history(connection)
        self.assertEqual(upgrade.apply(connection, self.extensions)['added'], [INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT])
        connection.execute("INSERT INTO owner_directives VALUES('d','owner','owner','now','chat:i','h',0,1,'mail')")
        connection.execute("INSERT INTO instruction_receipts VALUES('r','directive','d','h',1,'approved','owner','now','{}')")
        for table in ('owner_directives', 'instruction_receipts'):
            for operation in (f'DELETE FROM {table}', f"UPDATE {table} SET id='changed'"):
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'immutable'):
                    connection.execute(operation)
        before = list(connection.iterdump())
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(connection, self.extensions, to=RECIPIENTS, discard_rows=True)
        self.assertEqual(refusal.exception.code, 'invalid_transition')
        self.assertEqual(list(connection.iterdump()), before)
        self.assertEqual(upgrade.inspect(connection, self.extensions)['store'], ABOUT)

    def test_rollback_refuses_canonical_submissions_and_retains_full_payload_and_processing(self):
        _, connection = self.store(ABOUT)
        self.seed_history(connection)
        payload = json.dumps({'selected': ['go-live'], 'notes': 'Never on the homepage. ' * 400})
        connection.execute('INSERT INTO signoff_submissions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           ('submission-1', 'legacy-card', 1, 'owner', 'human', 'owner', 'dashboard', 'request-1',
                            'now', 'response', 1, 1, 'old-digest', None, payload, '{}', '{}'))
        connection.execute("INSERT INTO signoff_submission_state(submission_id,status,generation,blocker) "
                           "VALUES('submission-1','blocked',2,'Waiting for a recipient')")
        before = list(connection.iterdump())
        self.assertEqual(signoff_submissions.held_rows(connection), 1)
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(connection, self.extensions, to=WATCHER_RUNS)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {SUBMISSIONS: 1}})
        self.assertEqual(list(connection.iterdump()), before)
        self.assertEqual(connection.execute('SELECT payload_json FROM signoff_submissions').fetchone()[0], payload)
        self.assertEqual(upgrade.inspect(connection, self.extensions)['store'], ABOUT)

    def test_rollback_refuses_outcome_and_evidence_rows_without_erasing_legacy_work(self):
        _, connection = self.store(ABOUT)
        self.seed_history(connection)
        connection.execute("INSERT INTO task_outcomes(id,task_id,outcome_key,description,source_ref,evidence_key,"
                           "evidence_requirement,next_actor_id,next_check_at,created_by,created_at,updated_at) "
                           "VALUES('outcome-1','legacy-task','billing','Verify billing','owner:request-1','billing-key',"
                           "'Read back the provider billing state','owner','later','owner','now','now')")
        connection.execute("INSERT INTO task_outcome_evidence(id,outcome_id,outcome_revision,evidence_key,label,"
                           "reference,recorded_by,created_at) "
                           "VALUES('evidence-1','outcome-1',1,'billing-key','worker_reported','worker:report-1','owner','now')")
        before = list(connection.iterdump())
        self.assertEqual(task_outcomes.held_rows(connection), 2)
        with self.assertRaises(DomainError) as refusal:
            upgrade.revert(connection, self.extensions, to=WATCHER_RUNS)
        self.assertEqual(refusal.exception.to_dict()['details'], {'held_rows': {OUTCOMES: 2}})
        self.assertEqual(list(connection.iterdump()), before)
        with self.assertRaises(DomainError):
            upgrade.revert(connection, self.extensions, to=WATCHER_RUNS, discard_rows=True)
        self.assertEqual(list(connection.iterdump()), before)
        # The upgraded store protects required work even against a generic/older SQL writer.
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("UPDATE tasks SET status='done' WHERE id='legacy-task'")
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("DELETE FROM task_outcome_evidence WHERE id='evidence-1'")
        self.assertEqual(connection.execute("SELECT state FROM task_outcomes WHERE id='outcome-1'").fetchone(), ('open',))

    def test_upgraded_followup_bindings_keep_their_foreign_keys_and_survive_rollback_attempts(self):
        _, connection = self.store(WATCHER_RUNS)
        self.seed_history(connection)
        upgrade.apply(connection, self.extensions)
        connection.execute('INSERT INTO signoff_submissions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           ('submission-1', 'legacy-card', 1, 'owner', 'human', 'owner', 'dashboard', 'request-1',
                            'now', 'response', 1, 1, 'old-digest', None, '{"notes":"Verify billing"}', '{}', '{}'))
        connection.execute("INSERT INTO signoff_submission_state(submission_id) VALUES('submission-1')")
        connection.execute("INSERT INTO task_outcomes(id,task_id,outcome_key,description,source_ref,evidence_key,"
                           "evidence_requirement,next_actor_id,next_check_at,created_by,created_at,updated_at) "
                           "VALUES('outcome-1','legacy-task','billing','Verify billing','submission-1:0','billing-key',"
                           "'Read back the provider billing state','owner','later','owner','now','now')")
        binding = ('submission-1:0:task', 'submission-1', 'submission-1:0', 'task', 'definition-digest',
                   'legacy-task', 'outcome-1', 'owner', 'now')
        connection.execute('INSERT INTO signoff_submission_tasks VALUES(?,?,?,?,?,?,?,?,?)', binding)
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertEqual(signoff_submission_tasks.held_rows(connection), 1)
        before = list(connection.iterdump())
        for discard_rows in (False, True):
            with self.subTest(discard_rows=discard_rows):
                with self.assertRaises(DomainError):
                    upgrade.revert(connection, self.extensions, to=OUTCOMES, discard_rows=discard_rows)
                self.assertEqual(list(connection.iterdump()), before)
        # Another key cannot turn replay of the same clause into a second Task.
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute('INSERT INTO signoff_submission_tasks VALUES(?,?,?,?,?,?,?,?,?)',
                               ('another-key', *binding[1:]))
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("UPDATE signoff_submission_tasks SET task_id='another-task'")
        self.assertEqual(connection.execute('SELECT * FROM signoff_submission_tasks').fetchall(), [binding])
        self.assertEqual(upgrade.inspect(connection, self.extensions)['store'], ABOUT)

    def test_authority_rollback_cannot_erase_a_hold_even_with_discard_rows(self):
        _, connection = self.store(ABOUT)
        self.seed_history(connection)
        connection.execute("INSERT INTO owner_authority_rollout(id,mode,epoch,owner_principal_id,created_at) "
                           "VALUES('service','hold',1,'owner','now')")
        connection.execute("INSERT INTO owner_authority_scopes(id,revision,held,owner_principal_id,source_ref,updated_at) "
                           "VALUES('task:legacy-task',2,1,'owner','owner:stop-1','now')")
        before = list(connection.iterdump())
        self.assertEqual(ordubashy_authority.held_rows(connection), 2)
        for discard_rows in (False, True):
            with self.subTest(discard_rows=discard_rows):
                with self.assertRaises(DomainError):
                    upgrade.revert(connection, self.extensions, to=WATCHER_RUNS, discard_rows=discard_rows)
                self.assertEqual(list(connection.iterdump()), before)
                self.assertEqual(upgrade.inspect(connection, self.extensions)['store'], ABOUT)

    def test_startup_refuses_a_mismatched_target_in_both_directions_without_implicit_migration(self):
        predecessor = self.states[upgrade.STATES.index(WATCHER_RUNS)][0]
        for state, reader in ((WATCHER_RUNS, self.states[-1][0]), (ABOUT, predecessor)):
            with self.subTest(store=state):
                path, connection = self.store(state, name=state)
                self.seed_history(connection)
                before = list(connection.iterdump())
                database = Database(path, assembly=reader)
                self.addCleanup(database.close)
                with self.assertRaises(DomainError) as refusal:
                    database.open_existing()
                self.assertEqual(refusal.exception.code, 'invalid_database')
                self.assertEqual(list(connection.iterdump()), before)

    def test_cli_inspects_predecessor_read_only_and_reports_only_additive_work(self):
        path, connection = self.store(WATCHER_RUNS)
        self.seed_history(connection)
        before = list(connection.iterdump())
        with patch.object(upgrade, 'instance_paths_from_arguments', return_value=SimpleNamespace(database=path)), \
                patch.object(upgrade, 'NO_EXTENSIONS', self.extensions), \
                patch.object(upgrade, 'InstanceOwnership') as owner, redirect_stdout(io.StringIO()) as output:
            status = upgrade.main(['inspect', '--instance-root', str(path.parent)])
        response = json.loads(output.getvalue())
        self.assertEqual((status, response['ok'], response['result']['store'], response['result']['pending']),
                         (0, True, WATCHER_RUNS, [SUBMISSIONS, AUTHORITY, OUTCOMES, FOLLOWUPS, RECIPIENTS, INSTRUCTIONS, OUTBOUND, LEDGER, SCHEDULES, SESSIONS, SESSION_SCHEDULES, COLUMNS, DELEGATION, VIEWBOX, TERMINAL_REMOVAL, WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES, HELD_INPUTS, INBOX_DELIVERIES, REOPENING, PUBLIC_ACTS, ABOUT]))
        owner.assert_not_called()
        self.assertEqual(list(connection.iterdump()), before)


if __name__ == '__main__':
    unittest.main()
