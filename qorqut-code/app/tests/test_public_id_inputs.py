"""A public id typed where an operation names a record reaches the operation as the internal id it names."""
from dataclasses import replace
from pathlib import Path
import asyncio
import tempfile
import unittest
from types import SimpleNamespace as NS
from uuid import uuid4

import jsonschema

from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut.storage import public_ids as fill
from qorqut.transport import mcp
from qorqut_operations.application.engine import Application
from qorqut_operations.application.plans import IDENTITY, UUID
from qorqut_operations.application.registry import OperationDescriptor, OperationRegistry
from qorqut_operations.contracts import InvocationContext, PolicyDecision, Principal
from qorqut_operations.records import public_ids
from qorqut_operations.records.references import Ref, References
from qorqut_operations.signoffs.prefix import SIGNOFF_ID
from qorqut_operations.storage.database import Database

STAMP = '2026-11-10T12:00:00Z'


def schema(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


class PublicIdInputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Database(Path(temporary.name) / 'operations.sqlite3',
                           assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.project = str(uuid4()), str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=self.owner, kind='human', display_name='Owner', active=1,
                                                     created_at=STAMP, updated_at=STAMP))
            uow.repository('installation').insert(dict(id='service', installation_id=str(uuid4()),
                                                       owner_principal_id=self.owner, created_at=STAMP, updated_at=STAMP))
            uow.repository('projects').insert({'id': self.project, 'name': 'Project', 'slug': 'project',
                                               'workspace': 'project'})
        self.ctx = InvocationContext(Principal(self.owner, 'human'), project_id=self.project, source='dashboard',
                                     allowed_project_ids=frozenset({self.project}))
        self.registry = OperationRegistry(())
        self.app = Application(self.db, self.registry, policy=NS(resolve=lambda *a: PolicyDecision('allow', 'test')))
        self.calls = []
        # The shapes under test: a uuid field, a Signoff id, the Task id fields, the timeline change ids (a oneOf over
        # the real change shapes), a chosen new row id and a nullable record reference.
        self.operation('reading_agent', {'agent_id': UUID}, ('agent_id',))
        self.operation('reading_signoff', {'signoff_id': SIGNOFF_ID}, ('signoff_id',))
        self.operation('reading_task', {'task_id': IDENTITY, 'parent_id': IDENTITY}, ('task_id',))
        self.operation('reading_timeline', {
            # A filing names the record it holds on the way the timeline does: a reference that states its own type.
            'item': {'type': 'object', 'additionalProperties': False, 'required': ['type', 'id'],
                     'properties': {'type': {'enum': ['task', 'project']}, 'id': {'type': 'string', 'minLength': 1}}},
            'changes': {'type': 'array', 'minItems': 1, 'maxItems': 10, 'items': {
                'oneOf': [schema({'action': {'const': 'remove'}, 'entry_id': IDENTITY}, ('action', 'entry_id')),
                          schema({'action': {'const': 'answer'}, 'question_id': IDENTITY, 'text': {'type': 'string'}},
                                 ('action', 'question_id', 'text'))]}}}, ('changes',))
        self.operation('writing_row', {'rows': {'type': 'array', 'minItems': 1, 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['id', 'cells'],
            'properties': {'id': UUID, 'cells': {'type': 'object'}}}}}, ('rows',))
        self.operation('writing_payload', {'payload': {'type': 'object'}}, ('payload',))
        # A new record's chosen id, typed as plain text, as tasks_create's is.
        self.operation('creating_task', {'id': IDENTITY, 'title': {'type': 'string'}}, ('title',))
        # Ids typed as plain strings, as several tools type them; a public id must be accepted there too: an outcome and its
        # Task (tasks_outcome_report), a run's agent (workflow_run_request), an extension's own record (a site), a list
        # of them, and an outside id that only looks like one.
        self.operation('reporting_outcome', {'task_id': IDENTITY, 'outcome_id': IDENTITY}, ('task_id', 'outcome_id'))
        self.operation('requesting_run', {'agent_id': IDENTITY}, ('agent_id',))
        self.operation('reading_site', {'site_id': {'type': 'string', 'minLength': 1}}, ('site_id',))
        self.operation('reading_keywords', {'keyword_ids': {'type': 'array', 'items': {'type': 'string'}},
                                            'model_id': {'type': 'string'}})
        self.operation('reading_stranger', {'owner_id': {'anyOf': [UUID, {'type': 'null'}]}})
        # A focus/source reference whose project_id is typed as a plain string, as attention_focus_set's is.
        self.operation('focusing', {'focus': {'type': 'object', 'additionalProperties': False, 'required': ['type', 'id'],
            'properties': {'type': {'enum': ['task']}, 'id': {'type': 'string'},
                           'project_id': {'type': ['string', 'null']}}}}, ('focus',))
        # A reference the operation declares with a fixed kind: its bare ``id`` names a Task and states no ``type``, as
        # signoffs_input_create's report_task does.
        self.operation('reporting', {'report': {'type': 'object', 'additionalProperties': False, 'required': ['id'],
            'properties': {'id': {'type': 'string', 'minLength': 1},
                           'project_id': {'anyOf': [UUID, {'type': 'null'}]}}}}, ('report',),
            complete_references=References(Ref(('report',), kind='task')))

    def operation(self, name, properties, required=(), **declared):
        """A read operation that only reports the arguments and the context it was called with."""
        def read(ctx, arguments, options, uow):
            self.calls.append((name, dict(arguments), ctx))
            return {}
        self.registry.register(OperationDescriptor(name, schema(properties, required), effect_kind='read',
                                                   supports_signoff=False, read=read, **declared))

    def call(self, name, arguments, **options):
        result = self.app.invoke(self.ctx, name, arguments, options or None)
        self.assertEqual(result.status, 'ok', result.to_dict())
        return self.calls[-1][1]

    def name(self, kind, target):
        with self.db.transaction() as uow:
            return public_ids.public_id(uow.connection, kind, target)

    def task(self, identity):
        with self.db.transaction() as uow:
            uow.connection.execute('INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) '
                                   'VALUES(?,?,?,?,?,?,?)',
                                   (self.project, identity, 'Legacy ' + identity, 'open', self.owner, STAMP, STAMP))

    def test_a_public_id_reaches_the_operation_as_the_internal_id(self):
        agent, signoff = str(uuid4()), str(uuid4())
        self.assertEqual(self.call('reading_agent', {'agent_id': self.name('record', agent)}), {'agent_id': agent})
        self.assertEqual(self.call('reading_signoff', {'signoff_id': self.name('signoff', signoff)}),
                         {'signoff_id': signoff})
        # Each named once, in that transaction, whatever table names it: an internal id still passes as it is.
        self.assertEqual(self.call('reading_agent', {'agent_id': agent}), {'agent_id': agent})
        # A Task id is a string the schema cannot tell from a name: an old Task id keeps working, and the six characters
        # the startup fill drew for it reach the operation as the Task's stored id.
        self.task('abcde')
        fill.backfill(self.db)
        with self.db.read() as uow:
            named = public_ids.registered(uow.connection, 'abcde', 'task')
        self.assertEqual(self.call('reading_task', {'task_id': named, 'parent_id': 'abcde'}),
                         {'task_id': 'abcde', 'parent_id': 'abcde'})
        # A timeline entry and question are ids of their own kind, named by the fill.
        with self.db.transaction() as uow:
            uow.connection.execute('INSERT INTO timeline_entries(id,item_type,item_id,sequence,action,kind,text,'
                                   'created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                                   ('012a34bc', 'task', 'abcde', 1, 'add', 'fact', 'Filed', self.owner, STAMP))
        fill.backfill(self.db)
        with self.db.read() as uow:
            entry = public_ids.registered(uow.connection, '012a34bc', 'timeline')
        self.assertEqual(self.call('reading_timeline', {'changes': [{'action': 'remove', 'entry_id': entry}]}),
                         {'changes': [{'action': 'remove', 'entry_id': '012a34bc'}]})
        # A timeline item states its type, and its bare ``id`` is the record it names: translated like any other id.
        self.assertEqual(self.call('reading_timeline', {'changes': [{'action': 'answer', 'question_id': 'abcde',
                                                                     'text': 'Yes'}],
                                                        'item': {'type': 'task', 'id': named}}),
                         {'changes': [{'action': 'answer', 'question_id': 'abcde', 'text': 'Yes'}],
                          'item': {'type': 'task', 'id': 'abcde'}})

    def test_a_chosen_id_is_never_rewritten_and_a_stranger_keeps_its_answer(self):
        chosen = self.name('record', str(uuid4()))
        # A new Task's id is chosen as plain text: a six-character id there is the new Task's id, not a reference.
        self.assertEqual(self.call('creating_task', {'id': chosen, 'title': 'New'}), {'id': chosen, 'title': 'New'})
        # An opaque payload is not walked, even where a key reads like an id field: its text stays its text.
        self.assertEqual(self.call('writing_payload', {'payload': {'task_id': chosen, 'signoff_id': 'abcdef'}}),
                         {'payload': {'task_id': chosen, 'signoff_id': 'abcdef'}})
        # A value nothing names passes through, with the error this argument has today.
        refused = self.app.invoke(self.ctx, 'reading_agent', {'agent_id': 'nope'})
        self.assertEqual((refused.status, refused.error['code'], set(refused.error['field_errors'])),
                         ('error', 'validation_error', {'agent_id'}))
        self.assertEqual(self.call('reading_task', {'task_id': 'nope'}), {'task_id': 'nope'})
        self.assertEqual(self.call('reading_stranger', {'owner_id': None}), {'owner_id': None})
        # A public id whose record this operation cannot use is passed on as it was given: nothing is invented.
        self.assertEqual(self.call('reading_signoff', {'signoff_id': '049f98'}), {'signoff_id': '049f98'})

    def test_every_id_argument_takes_the_public_id_an_output_showed(self):
        # Four calls whose argument is typed as a plain string: each must accept the six characters the tool before it
        # had shown.
        outcome, agent, site, row, keyword = (str(uuid4()) for _ in range(5))
        self.task('abcde')
        task = self.name('task', 'abcde')
        self.assertEqual(self.call('reporting_outcome', {'task_id': task, 'outcome_id': self.name('record', outcome)}),
                         {'task_id': 'abcde', 'outcome_id': outcome})
        self.assertEqual(self.call('requesting_run', {'agent_id': self.name('record', agent)}), {'agent_id': agent})
        self.assertEqual(self.call('reading_site', {'site_id': self.name('record', site)}), {'site_id': site})
        # A table row is patched by its id (an insert omits it), so a row's public id reaches the write as the row.
        self.assertEqual(self.call('writing_row', {'rows': [{'id': self.name('record', row), 'cells': {'n': 'x'}}]}),
                         {'rows': [{'id': row, 'cells': {'n': 'x'}}]})
        # A list of ids, an internal id and an unknown value side by side; an outside id passes on as given.
        named = self.name('record', keyword)
        self.assertEqual(self.call('reading_keywords', {'keyword_ids': [named, keyword, 'zzzzzz'], 'model_id': 'sonnet'}),
                         {'keyword_ids': [keyword, keyword, 'zzzzzz'], 'model_id': 'sonnet'})
        # Case does not matter, as everywhere else public ids are read.
        self.assertEqual(self.call('reading_site', {'site_id': self.name('record', site).upper()}), {'site_id': site})

    def test_a_tool_call_runs_in_the_project_its_public_id_names(self):
        """Project and Signoff options name a record too: the transport translates them before they validate."""
        named = self.name('record', self.project)
        selected = []

        def agent_context(principal, *, diagnostic=False, project_id=None, session_registration_id=None,
                          review_project_id=None):
            selected.append(project_id)
            return replace(self.ctx, project_id=project_id, review_project_id=review_project_id)
        runtime = NS(registry=self.registry, application=self.app, agent_context=agent_context, database=self.db)
        transport = mcp.MCPTransport(runtime, None, None)
        actor = NS(principal=Principal(self.owner, 'human'), registration_id=None, credential_id=str(uuid4()),
                   delegation_binding_id=None, delegation_assignment_id=None, delegation_generation=None)
        read = asyncio.run(transport._single_result('reading_agent', {'agent_id': str(uuid4()), 'project_id': named},
                                                    actor))
        self.assertEqual(read['status'], 'ok', read)
        # The context was selected by the internal id the six characters name, and the operation ran in it.
        self.assertEqual(selected, [self.project])
        self.assertEqual(self.calls[-1][2].project_id, self.project)
        # The advertised tool schema accepts a public id for each option that names a record.
        advertised = mcp.tool_schema(self.registry, 'reading_agent')['properties']
        jsonschema.validate(named, advertised['project_id'], format_checker=jsonschema.FormatChecker())
        jsonschema.validate(named, advertised['review_project_id'], format_checker=jsonschema.FormatChecker())
        signoff = str(uuid4())
        # A Signoff is a record of the ``record`` kind, like the Project above.
        self.assertEqual(mcp.named_options({'project_id': named, 'review_project_id': named,
                                            'supersedes_signoff_id': self.name('record', signoff),
                                            'idempotency_key': 'key'}, transport._option_record),
                         {'project_id': self.project, 'review_project_id': self.project,
                          'supersedes_signoff_id': signoff, 'idempotency_key': 'key'})
        # An unknown value keeps today's refusal, and so does an internal id (as it always did).
        for project in ('zzzzzz', 'nope'):
            refused = asyncio.run(transport._single_result('reading_agent', {'agent_id': str(uuid4()),
                                                                             'project_id': project}, actor))
            self.assertEqual((refused['status'], refused['error']['code'], refused['error']['message']),
                             ('error', 'validation_error', 'project_id must be a canonical UUID'), project)

    def test_a_reference_names_its_project_by_public_id(self):
        # A caller may copy a Task reference whose project_id is the project's public id; the plain-string project_id
        # inside the reference must reach the operation as the internal id.
        self.task('abcde')
        task, project = self.name('task', 'abcde'), self.name('record', self.project)
        seen = self.call('focusing', {'focus': {'type': 'task', 'id': task, 'project_id': project}})
        self.assertEqual(seen['focus'], {'type': 'task', 'id': 'abcde', 'project_id': self.project})
        # An unknown value and a null keep their exact form.
        self.assertEqual(self.call('focusing', {'focus': {'type': 'task', 'id': 'abcde', 'project_id': None}})['focus'],
                         {'type': 'task', 'id': 'abcde', 'project_id': None})

    def test_a_declared_reference_names_its_task_by_public_id(self):
        # A Task whose stored key is a UUID is shown under the name the fill drew for it; a report names it in a bare
        # ``id`` because the operation's own reference declaration already says the id is a Task's.
        legacy = str(uuid4())
        self.task(legacy)
        named, project = self.name('task', legacy), self.name('record', self.project)
        self.assertEqual(self.call('reporting', {'report': {'id': named, 'project_id': project}})['report'],
                         {'id': legacy, 'project_id': self.project})
        # The stored key is taken as it always was, and a name of another kind or of nothing stays exactly as given.
        for value in (legacy, project, 'zzzzzz'):
            self.assertEqual(self.call('reporting', {'report': {'id': value}})['report']['id'], value)

    def test_the_id_schemas_accept_a_public_id_beside_what_they_accept_today(self):
        checker = jsonschema.FormatChecker()
        # A uuid field takes the internal id it always took, and a public id of every letter (g-z included).
        for value in (str(uuid4()), 'ghjkmn', 'abcdef', 'ABCDEF'):
            jsonschema.validate(value, UUID, format_checker=checker)
        for refused in ('abcde', 'abcdefg', 'abcdef0', 'abcdefi', '', 'nope'):
            with self.assertRaises(jsonschema.ValidationError, msg=refused):
                jsonschema.validate(refused, UUID, format_checker=checker)
        # A Signoff id field takes any stored id as written (imported Signoffs have word ids such as 'pending'),
        # the visible prefixes it completed before, and a public id; only an empty value is refused by the schema.
        for value in ('ghjkmn', 'abcdef', '012a34', '012a34bc', '012a34bc-1a2b', str(uuid4()), 'pending'):
            jsonschema.validate(value, SIGNOFF_ID, format_checker=checker)
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate('', SIGNOFF_ID, format_checker=checker)


if __name__ == '__main__':
    unittest.main()
