"""The one-statement Signoff recipient lookup returns exactly the recipients the per-change search returned.

A note names the Signoff in the scope it was written in, so a note may cite a Signoff of another scope without
notifying that Signoff's Tasks. A moved Task keeps its note's scope beside the note and routes to its current
assignees. This fixture has Global and project notes, two moved Tasks and three Signoffs; the earlier lookup is kept
here verbatim so both statements are compared pair by pair.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from uuid import uuid4

from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut_operations.inbox.events import reference_namespace, signoff_recipients
from qorqut_operations.storage.database import Database

STAMP = '2026-12-12T00:00:00Z'
# The lookup this change replaced, kept verbatim: it filters the reference scope in SQL and searches one Signoff at a time.
EARLIER = """SELECT DISTINCT a.to_id FROM thread_messages n JOIN json_each(n.refs_json) j
JOIN relationships a ON a.project_id IS n.project_id AND a.from_type='task'
AND a.from_id=n.item_id AND a.role='assigned_to' AND a.to_type='agent'
WHERE COALESCE(n.reference_namespace, CASE WHEN n.project_id IS NULL THEN 'global' ELSE 'project:' || n.project_id END)=?
AND n.item_type='task' AND n.kind='comment' AND n.refs_json<>'[]'
AND json_extract(j.value,'$.type')='signoff' AND json_extract(j.value,'$.id')=?"""


class SignoffRecipientTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Database(Path(temporary.name) / 'operations.sqlite3',
                           assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner = str(uuid4())
        self.alpha, self.beta = str(uuid4()), str(uuid4())
        self.agent = {name: str(uuid4()) for name in ('alpha-one', 'alpha-two', 'beta', 'moved', 'general')}
        self.signoff = {'alpha': str(uuid4()), 'beta': str(uuid4()), 'global': str(uuid4())}
        with self.db.transaction() as uow:
            connection = uow.connection
            connection.execute("INSERT INTO principals(id,kind,display_name,active,created_at,updated_at) "
                               "VALUES(?,'human','Owner',1,?,?)", (self.owner, STAMP, STAMP))
            connection.execute("INSERT INTO installation(id,installation_id,owner_principal_id,created_at,updated_at) "
                               "VALUES('service',?,?,?,?)", (str(uuid4()), self.owner, STAMP, STAMP))
            for project, slug in ((self.alpha, 'alpha'), (self.beta, 'beta')):
                connection.execute("INSERT INTO projects(id,slug,name,workspace,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                                   (project, slug, slug.title(), slug, STAMP, STAMP))
            for name, identity in self.agent.items():
                connection.execute("INSERT INTO principals(id,kind,display_name,active,created_at,updated_at) "
                                   "VALUES(?,'agent',?,1,?,?)", (identity, name, STAMP, STAMP))
            for identity, project in (('task-alpha', self.alpha), ('task-beta', self.beta),
                                      ('task-moved', self.beta), ('task-general', None)):
                connection.execute("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) "
                                   "VALUES(?,?,'Work','working',?,?,?)", (project, identity, self.owner, STAMP, STAMP))
            for project, task, agent in ((self.alpha, 'task-alpha', self.agent['alpha-one']),
                                         (self.alpha, 'task-alpha', self.agent['alpha-two']),
                                         (self.beta, 'task-beta', self.agent['beta']),
                                         (self.beta, 'task-moved', self.agent['moved']),
                                         (None, 'task-general', self.agent['general'])):
                connection.execute("INSERT INTO relationships(project_id,id,from_type,from_id,to_type,to_id,role,"
                                   "created_at,updated_at,created_by) "
                                   "VALUES(?,?,'task',?,'agent',?,'assigned_to',?,?,?)",
                                   (project, str(uuid4()), task, agent, STAMP, STAMP, self.owner))
            for number, (scope, project) in enumerate((('alpha', self.alpha), ('beta', self.beta), ('global', None))):
                connection.execute("INSERT INTO signoffs(id,review_project_id,review_scope_kind,proposer_principal_id,"
                                   "operation_name,operation_version,proposal_revision,payload_hash,change_set,preview_json,"
                                   "expected_targets_json,policy_binding_json,affected_scope_json,state,updated_sequence,"
                                   "created_at,updated_at) "
                                   "VALUES(?,?,?,?,'signoffs_input_create',1,1,'hash',X'00','{\"title\":\"Choose\"}',"
                                   "'[]','{}','{}','pending',?,?,?)",
                                   (self.signoff[scope], project, 'global' if project is None else 'project',
                                    self.owner, number + 1, STAMP, STAMP))
            notes = (
                # (id, project, item_type, item_id, kind, reference scope, cited Signoffs)
                ('note-alpha', self.alpha, 'task', 'task-alpha', 'comment', None, ['alpha']),
                # A note written in Alpha may cite a Signoff of Beta; it never notifies that Signoff's Tasks.
                ('note-alpha-cites-beta', self.alpha, 'task', 'task-alpha', 'comment', None, ['beta']),
                ('note-beta', self.beta, 'task', 'task-beta', 'comment', None, ['beta']),
                # The Task moved to Beta after its note was written in Alpha: the note keeps Alpha's scope and the
                # lookup notifies the moved Task's current assignees.
                ('note-moved-alpha', self.beta, 'task', 'task-moved', 'comment', 'project:' + self.alpha, ['alpha']),
                ('note-general', None, 'task', 'task-general', 'comment', None, ['global']),
                # Global work may cite any Signoff; a Global Signoff's own lookup is not notified by this note.
                ('note-alpha-cites-general', self.alpha, 'task', 'task-alpha', 'comment', None, ['global']),
                ('note-moved-global', self.beta, 'task', 'task-moved', 'comment', 'global', ['global']),
                ('note-both', self.alpha, 'task', 'task-alpha', 'comment', None, ['alpha', 'beta']),
                ('note-disjoint', self.beta, 'task', 'task-beta', 'comment', None, ['alpha']),
                # Only a Task comment with references is a recipient source.
                ('note-empty', self.alpha, 'task', 'task-alpha', 'comment', None, []),
                ('note-system', self.alpha, 'task', 'task-alpha', 'system', None, ['alpha']),
                ('note-action', self.alpha, 'action', 'action-one', 'comment', None, ['alpha']),
            )
            for identity, project, item_type, item_id, kind, namespace, cited in notes:
                connection.execute(
                    "INSERT INTO thread_messages(project_id,id,item_type,item_id,kind,body,refs_json,author_id,"
                    "recorder_id,created_at,reference_namespace) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (project, identity, item_type, item_id, kind, 'A note.',
                     json.dumps([{'type': 'signoff', 'id': self.signoff[scope]} for scope in cited]),
                     None if kind == 'system' else self.owner, self.owner, STAMP, namespace))

    def earlier(self, namespace, identity):
        """The recipients the per-change statement found for one pair."""
        with self.db.read() as uow:
            return {row[0] for row in uow.connection.execute(EARLIER, (namespace, identity))}

    def lookup(self, pairs):
        with self.db.read() as uow:
            return signoff_recipients(uow, pairs)

    def pairs(self):
        return {(reference_namespace(project), self.signoff[scope])
                for scope, project in (('alpha', self.alpha), ('beta', self.beta), ('global', None))}

    def test_the_same_recipients_for_global_project_and_moved_task_notes(self):
        found = self.lookup(self.pairs())
        for pair in self.pairs():
            with self.subTest(pair=pair):
                self.assertEqual(found.get(pair, set()), self.earlier(*pair))
        alpha, beta, general = (reference_namespace(project) for project in (self.alpha, self.beta, None))
        self.assertEqual(found, {
            # The moved Task routes to its current assignee, and note-both cites Alpha as well as Beta.
            (alpha, self.signoff['alpha']): {self.agent['alpha-one'], self.agent['alpha-two'], self.agent['moved']},
            (beta, self.signoff['beta']): {self.agent['beta']},
            (general, self.signoff['global']): {self.agent['general'], self.agent['moved']},
        })
        # A note citing another scope is not a recipient of that Signoff's lookup, and an unrequested pair is omitted.
        self.assertEqual(self.earlier(alpha, self.signoff['beta']),
                         {self.agent['alpha-one'], self.agent['alpha-two']})
        self.assertNotIn((alpha, self.signoff['beta']), self.lookup({(beta, self.signoff['beta'])}))
        self.assertEqual(self.lookup(set()), {})

    def test_one_statement_serves_every_pair_of_the_unit(self):
        calls = []
        with self.db.read() as uow:
            uow.connection.set_trace_callback(calls.append)
            signoff_recipients(uow, self.pairs())
            uow.connection.set_trace_callback(None)
        self.assertEqual(len([sql for sql in calls if 'json_each(n.refs_json)' in sql]), 1)


if __name__ == '__main__':
    unittest.main()