"""A Signoff tool called over MCP with only a signoff_id finds the Signoff's review scope itself, and says so when it cannot."""
import asyncio
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from uuid import uuid4

from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut.signoffs.ports import HostExecution, HostInputSources, HostPeers, HostReferences, HostTasks
from qorqut.transport import mcp
from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import InvocationContext, PolicyDecision, Principal, plain
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.roles import SESSION_ROLE
from qorqut_operations.signoffs import ABSENT, SignoffPorts
from qorqut_operations.records import public_ids
from qorqut_operations.records.references import KINDS, Ref, References
from qorqut_operations.signoffs.lookup import LOCATED, SignoffLookup, reference_kind
from qorqut_operations.signoffs.service import SignoffService
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.tasks import TaskOperations

from test_task_change_records import ports as task_ports

STAMP = '2026-11-10T12:00:00Z'
ELSEWHERE = 'Proposal does not exist in any review scope you can reach'
HERE = 'Proposal does not exist in this review scope'
FORM = {'title': 'Choose a date', 'explanation': 'Which date works?', 'kind': 'question', 'selection_mode': 'none',
        'notes_required': True}


class Policy:
    """Allow everything, except what a test lists: ``{(principal, project_id, operation): mode}``."""

    def __init__(self):
        self.modes, self.contexts = {}, {}

    def resolve(self, context, descriptor, targets, uow):
        mode = self.modes.get((context.principal_id, context.project_id, descriptor.name), 'allow')
        return PolicyDecision(mode, 'test', {'global_capability': descriptor.global_capability}
                              if descriptor.global_capability else {})

    def context_for(self, principal_id, project_id=None, review_project_id=None, **_):
        return replace(self.contexts[principal_id], project_id=project_id, review_project_id=review_project_id)


class Harness(unittest.TestCase):
    """The real Signoff service with an ecosystem agent over MCP: Alpha and Beta in its reach, Gamma outside."""

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.db = Database(root / 'operations.sqlite3', assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.agent = str(uuid4()), str(uuid4())
        self.alpha, self.beta, self.gamma = sorted(str(uuid4()) for _ in range(3))
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=self.owner, kind='human', display_name='Owner',
                active=1, created_at=STAMP, updated_at=STAMP))
            uow.repository('installation').insert(dict(id='service', installation_id=str(uuid4()),
                owner_principal_id=self.owner, created_at=STAMP, updated_at=STAMP))
            uow.repository('principals').insert(dict(id=self.agent, kind='agent', display_name='Ordubashy',
                active=1, created_at=STAMP, updated_at=STAMP))
            uow.repository('agent_profiles', project_id=None).insert(dict(agent_id=self.agent, principal_id=self.agent,
                name='ordubashy', workspace='/tmp/ordubashy',
                status='active', profile_json={'status': 'active', 'role': {'id': SESSION_ROLE}, 'scope': {
                    'kind': 'ecosystem', 'project_id': None, 'global_capabilities': ['read_global_context']}},
                created_at=STAMP, updated_at=STAMP))
            for project, name in ((self.alpha, 'Alpha'), (self.beta, 'Beta'), (self.gamma, 'Gamma')):
                uow.repository('projects').insert({'id': project, 'slug': name.lower(), 'name': name,
                                                     'workspace': name.lower()})
        self.owner_ctx = InvocationContext(Principal(self.owner, 'human'), source='dashboard',
            allowed_project_ids={self.alpha, self.beta, self.gamma}, global_capabilities={'read_global_context'})
        # A registered global agent over MCP: no review scope selected unless a call names one.
        self.agent_ctx = InvocationContext(Principal(self.agent, 'agent'), allowed_project_ids={self.alpha, self.beta},
                                           global_capabilities={'read_global_context'}, profile_revision=1, source='mcp')
        self.policy = Policy()
        self.policy.contexts = {self.owner: self.owner_ctx, self.agent: self.agent_ctx}
        signoff_ports = SignoffPorts(execution=HostExecution(), peers=HostPeers(), tasks=HostTasks(),
            references=HostReferences(), platform=ABSENT, email=ABSENT, management=ABSENT, focus=ABSENT,
            sources=HostInputSources())
        self.signoffs = SignoffService(self.db, signoff_ports, locks=LockPaths.under(root / 'locks'))
        self.registry = OperationRegistry()
        self.app = Application(self.db, self.registry, policy=self.policy, signoffs=self.signoffs)
        self.signoffs.bind(self.app)
        noop = lambda *a, **k: None
        lookup = NS(resource=noop, resolve=noop, relationship_item=noop, fingerprint=noop)
        items = ItemResolver(self.app, [ItemContribution('test', ('task',), lookup)], candidates=NS(candidates=lambda *a: ()))
        self.tasks = TaskOperations(self.app, items, ports=task_ports())
        for contribution in (self.signoffs.contribution(), self.tasks.contribution()):
            for entry in contribution.entries:
                self.registry.declare(entry)
            for descriptor in contribution.descriptors:
                self.registry.register(descriptor)
        self.registry.freeze()

    # -- helpers ---------------------------------------------------------------------------------------------------

    def call(self, operation, arguments, ctx=None, **options):
        if self.registry.get(operation).effect_kind != 'read':
            options.setdefault('idempotency_key', str(uuid4()))
        return self.app.invoke(ctx or self.agent_ctx, operation, arguments, options)

    def ask(self, project, key='question', ctx=None, **form):
        """A pending input request reviewed in this project (``None`` is Global), asked by the agent unless ``ctx``."""
        scope = {'project_id': project} if project else {}
        arguments = {'request_key': key, 'form': {**FORM, **form}, **({} if project else {'scope': 'global'})}
        created = self.call('signoffs_input_create', arguments, ctx, **scope)
        self.assertEqual(created.status, 'ok', created.to_dict())
        return plain(created.data['signoff'])

    def notes(self, signoff_id):
        with self.db.read() as uow:
            return [row[0] for row in uow.connection.execute(
                'SELECT body FROM signoff_notes WHERE signoff_id=? ORDER BY sequence', (signoff_id,))]

    def receipts(self, key):
        with self.db.read() as uow:
            return [row[0] for row in uow.connection.execute(
                'SELECT target_namespace FROM idempotency_receipts WHERE idempotency_key=?', (key,))]

    def refused(self, result, message, code='not_found'):
        self.assertEqual(result.status, 'error', result.to_dict())
        self.assertEqual((result.error['code'], result.error['message']), (code, message))
        self.assertNotIn('details', result.error)


class SignoffScopeLookupTests(Harness):
    # -- nothing selected --------------------------------------------------------------------------------------------

    def test_a_project_signoff_reads_and_writes_in_its_own_review_scope(self):
        signoff = self.ask(self.alpha)
        read = self.call('signoffs_get', {'signoff_id': signoff['id']})
        self.assertEqual(read.status, 'ok', read.to_dict())
        self.assertEqual(read.data['signoff']['review_project_id'], self.alpha)
        key = str(uuid4())
        comment = self.call('signoffs_comment', {'signoff_id': signoff['id'], 'text': 'Any day but Friday.'},
                            idempotency_key=key)
        self.assertEqual(comment.status, 'ok', comment.to_dict())
        self.assertEqual(self.receipts(key), ['project:' + self.alpha])
        listed = self.call('signoffs_notes_list', {'signoff_id': signoff['id']})
        self.assertEqual([note['body'] for note in listed.data['notes']], ['Any day but Friday.'])
        urgent = self.call('signoffs_attention_set', {'signoff_id': signoff['id'], 'attention': {
            'urgent': True, 'reason': 'The venue holds the date until tonight'}})
        self.assertEqual(urgent.status, 'ok', urgent.to_dict())
        withdrawn = self.call('signoffs_input_cancel', {'signoff_id': signoff['id']})
        self.assertEqual(withdrawn.status, 'ok', withdrawn.to_dict())
        self.assertEqual(self.call('signoffs_get', {'signoff_id': signoff['id']}).data['signoff']['state'], 'cancelled')

    def test_a_global_signoff_runs_as_scope_global(self):
        signoff = self.ask(None)
        read = self.call('signoffs_get', {'signoff_id': signoff['id']})
        self.assertEqual(read.status, 'ok', read.to_dict())
        self.assertIsNone(read.data['signoff']['review_project_id'])
        self.assertEqual(plain(read.data), plain(self.call('signoffs_get', {'signoff_id': signoff['id'], 'scope': 'global'}).data))
        key = str(uuid4())
        comment = self.call('signoffs_comment', {'signoff_id': signoff['id'], 'text': 'Asked in Global.'}, idempotency_key=key)
        self.assertEqual(comment.status, 'ok', comment.to_dict())
        self.assertEqual(self.receipts(key), ['global'])
        self.assertEqual(self.call('signoffs_notes_list', {'signoff_id': signoff['id']}).data['notes'][0]['body'],
                         'Asked in Global.')
        withdrawn = self.call('signoffs_input_cancel', {'signoff_id': signoff['id']})
        self.assertEqual(withdrawn.status, 'ok', withdrawn.to_dict())

    def test_a_located_write_replays_exactly_like_the_explicit_one(self):
        for project, namespace, explicit in ((self.beta, 'project:' + self.beta, ({}, {'project_id': self.beta})),
                                              (None, 'global', ({'scope': 'global'}, {}))):
            signoff = self.ask(project)
            key, arguments = str(uuid4()), {'signoff_id': signoff['id'], 'text': 'Sent.'}
            first = self.call('signoffs_comment', arguments, idempotency_key=key)
            again = self.call('signoffs_comment', arguments, idempotency_key=key)
            named = self.call('signoffs_comment', {**arguments, **explicit[0]}, idempotency_key=key, **explicit[1])
            self.assertEqual(first.status, 'ok', first.to_dict())
            # The same receipt answers all three: one note, one receipt, the same stored result.
            self.assertEqual(plain(again.data), plain(first.data))
            self.assertEqual(plain(named.data), plain(first.data))
            self.assertEqual(self.notes(signoff['id']), ['Sent.'])
            self.assertEqual(self.receipts(key), [namespace])
            # Different input under the same key is still a conflict.
            changed = self.call('signoffs_comment', {**arguments, 'text': 'Other.'}, idempotency_key=key)
            self.assertEqual(changed.error['code'], 'idempotency_conflict')
            # The explicit call first, the located call after: the same receipt again.
            key = str(uuid4())
            named = self.call('signoffs_comment', {**arguments, **explicit[0]}, idempotency_key=key, **explicit[1])
            located = self.call('signoffs_comment', arguments, idempotency_key=key)
            self.assertEqual(plain(located.data), plain(named.data))
            self.assertEqual(self.notes(signoff['id']), ['Sent.', 'Sent.'])
            self.assertEqual(self.receipts(key), [namespace])

    def test_a_signoff_the_caller_cannot_read_does_not_exist_anywhere_it_can_reach(self):
        hidden = self.ask(self.gamma, ctx=self.owner_ctx, title='Confidential plan')
        for signoff_id in (hidden['id'], str(uuid4())):
            for operation, arguments in (('signoffs_get', {}), ('signoffs_notes_list', {}),
                                         ('signoffs_comment', {'text': 'Hello'}), ('signoffs_input_cancel', {})):
                refused = self.call(operation, {'signoff_id': signoff_id, **arguments})
                self.refused(refused, ELSEWHERE)
                self.assertNotIn('Gamma', str(refused.to_dict()))
        self.assertEqual(self.notes(hidden['id']), [])
        # A project the agent may reach but may not read Signoffs in is not disclosed either.
        denied = self.ask(self.beta)
        self.policy.modes[(self.agent, self.beta, 'signoffs_get')] = 'deny'
        self.refused(self.call('signoffs_notes_list', {'signoff_id': denied['id']}), ELSEWHERE)
        # An archived project is outside every agent's reach: nothing says the Signoff is there.
        archived = self.ask(self.alpha, key='archived')
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE projects SET archived_at=? WHERE id=?', (STAMP, self.alpha))
        narrowed = replace(self.agent_ctx, allowed_project_ids={self.beta})
        self.refused(self.call('signoffs_get', {'signoff_id': archived['id']}, ctx=narrowed), ELSEWHERE)

    # -- a selection stands ------------------------------------------------------------------------------------------

    def test_a_wrong_project_says_where_the_signoff_is(self):
        signoff, general = self.ask(self.alpha, title='Book the venue'), self.ask(None, title='Review the week')
        for operation, arguments in (('signoffs_get', {}), ('signoffs_comment', {'text': 'Booked.'})):
            refused = self.call(operation, {'signoff_id': signoff['id'], **arguments}, project_id=self.beta)
            self.assertEqual(refused.error['code'], 'not_found', refused.to_dict())
            self.assertEqual(refused.error['message'], 'Proposal is not in the selected review scope; it is in Alpha. '
                             'Call again with signoff_id alone, without project_id or scope')
            self.assertEqual(plain(refused.error['details']), {'signoff': {
                'id': signoff['id'], 'review_project_id': self.alpha, 'project_name': 'Alpha', 'title': 'Book the venue'}})
            refused = self.call(operation, {'signoff_id': general['id'], **arguments}, project_id=self.alpha)
            self.assertEqual(refused.error['code'], 'not_found', refused.to_dict())
            self.assertEqual(plain(refused.error['details']), {'signoff': {
                'id': general['id'], 'review_project_id': None, 'project_name': 'Global', 'title': 'Review the week'}})
        self.assertEqual(self.notes(signoff['id']) + self.notes(general['id']), [])
        # The right project still works, with the id alone or with the project named.
        self.assertEqual(self.call('signoffs_get', {'signoff_id': signoff['id']}, project_id=self.alpha).status, 'ok')

    def test_a_selected_project_discloses_nothing_the_caller_cannot_read(self):
        hidden = self.ask(self.gamma, ctx=self.owner_ctx)
        for signoff_id in (hidden['id'], str(uuid4())):
            self.refused(self.call('signoffs_get', {'signoff_id': signoff_id}, project_id=self.alpha), HERE)
        denied = self.ask(self.beta)
        self.policy.modes[(self.agent, self.beta, 'signoffs_get')] = 'deny'
        self.refused(self.call('signoffs_get', {'signoff_id': denied['id']}, project_id=self.alpha), HERE)

    def test_an_explicit_scope_or_review_selector_is_left_as_it_was(self):
        signoff, general = self.ask(self.alpha), self.ask(None)
        with patch.object(SignoffLookup, 'place', side_effect=AssertionError('looked up')):
            # scope=global is the caller's own selection of Global, answered as before: a Global read still shows a
            # project Signoff in the caller's reach, and its conversation still asks for its own review scope.
            for chosen in (signoff, general):
                self.assertEqual(self.call('signoffs_get', {'signoff_id': chosen['id'], 'scope': 'global'}).status, 'ok')
            self.refused(self.call('signoffs_notes_list', {'signoff_id': signoff['id'], 'scope': 'global'}),
                         'Select this signoff\u2019s owning review scope')
            # scope=project without a project keeps the operation's own refusal.
            refused = self.call('signoffs_get', {'signoff_id': signoff['id'], 'scope': 'project'})
            self.assertEqual(refused.error['code'], 'scope_required', refused.to_dict())
            # A review selector, as an argument or as the transport's option, is the caller's own selection too.
            for arguments, options in (({'review_project_id': self.alpha}, {}), ({}, {'review_project_id': self.alpha})):
                refused = self.call('signoffs_get', {'signoff_id': signoff['id'], **arguments}, **options)
                self.assertEqual(refused.status, 'error', refused.to_dict())
                self.assertNotIn('details', refused.error)

    # -- other callers ---------------------------------------------------------------------------------------------

    def test_the_dashboard_is_located_and_internal_workers_select_their_scope_themselves(self):
        signoff = self.ask(self.alpha)
        # The dashboard is located under the same rules as an agent: nothing selected runs where the Signoff is reviewed,
        # and a selection stands, saying where the Signoff is.
        found = self.call('signoffs_get', {'signoff_id': signoff['id']}, ctx=self.owner_ctx)
        self.assertEqual(found.status, 'ok', found.to_dict())
        elsewhere = self.call('signoffs_get', {'signoff_id': signoff['id']}, ctx=self.owner_ctx, project_id=self.beta)
        self.assertEqual((elsewhere.status, elsewhere.error['code']), ('error', 'not_found'))
        self.assertEqual(elsewhere.error['details']['signoff']['review_project_id'], self.alpha)
        # An internal worker is never looked up: its namespaces are the ones stored with its work.
        worker = replace(self.owner_ctx, source='worker')
        with patch.object(SignoffLookup, '__call__', side_effect=AssertionError('lookup for a worker')):
            refused = self.call('signoffs_get', {'signoff_id': signoff['id']}, ctx=worker)
            self.assertEqual(refused.status, 'error', refused.to_dict())
            self.assertNotEqual(refused.error['message'], ELSEWHERE)
            self.refused(self.call('signoffs_get', {'signoff_id': signoff['id']}, ctx=worker, project_id=self.beta), HERE)
            read = self.call('signoffs_get', {'signoff_id': signoff['id']}, ctx=worker, project_id=self.alpha)
            self.assertEqual(read.status, 'ok', read.to_dict())
            # The service's own readers are not operations and never consult it.
            direct = self.signoffs.get(replace(worker, project_id=self.alpha, review_project_id=self.alpha),
                                       signoff['id'])
            self.assertEqual(direct.status, 'ok', direct.to_dict())

    def test_an_owner_session_stays_in_its_bound_project(self):
        mine, elsewhere = self.ask(self.alpha, ctx=self.owner_ctx), self.ask(self.beta, ctx=self.owner_ctx)
        session = replace(self.owner_ctx, source='mcp', project_id=self.alpha, review_project_id=self.alpha,
                          allowed_project_ids=frozenset({self.alpha}), owner_session_project_id=self.alpha)
        with patch.object(SignoffLookup, 'place', side_effect=AssertionError('looked up')):
            self.assertEqual(self.call('signoffs_get', {'signoff_id': mine['id']}, ctx=session).status, 'ok')
            self.refused(self.call('signoffs_get', {'signoff_id': elsewhere['id']}, ctx=session), HERE)

    # -- which operations --------------------------------------------------------------------------------------------

    def test_every_agent_operation_naming_one_signoff_locates_it_and_says_so(self):
        located = {descriptor.name: descriptor for descriptor in self.registry.installed()
                   if isinstance(descriptor.locate_scope, SignoffLookup)}
        self.assertEqual(set(located), {'signoffs_get', 'signoffs_notes_list', 'signoffs_comment', 'signoffs_attention_set',
                                        'signoffs_input_cancel', 'signoffs_source_link', 'signoffs_source_unlink',
                                        'signoffs_reject',
                                        # Owner-submission handling.
                                        'signoffs_submission_block', 'signoffs_submission_claim', 'signoffs_submission_track',
                                        'signoffs_submission_resolve', 'signoffs_submission_handle'})
        for name, descriptor in located.items():
            self.assertIs(descriptor.locate_scope, self.signoffs.lookup, name)
            self.assertTrue(descriptor.description.endswith(LOCATED), name)
            self.assertIn('signoff_id', descriptor.input_schema['required'], name)
        self.assertIn('Pass signoff_id alone', LOCATED)
        self.assertIsNone(self.registry.get('signoffs_list').locate_scope)
        self.assertEqual(self.registry.get('signoffs_input_create').locate_scope, self.signoffs.inputs.locate_source)

    def test_the_hook_leaves_calls_it_does_not_decide_untouched(self):
        signoff = self.ask(self.alpha)
        with self.db.read() as uow:
            for arguments in ({}, {'signoff_id': 7}, {'signoff_id': signoff['id'], 'scope': 'global'},
                              {'signoff_id': signoff['id'], 'scope': 'project'},
                              {'signoff_id': signoff['id'], 'review_project_id': self.alpha}):
                self.assertEqual(self.signoffs.lookup(self.agent_ctx, arguments, uow), (arguments, None), arguments)
            arguments = {'signoff_id': signoff['id']}
            reviewing = replace(self.agent_ctx, review_project_id=self.alpha)
            self.assertEqual(self.signoffs.lookup(reviewing, arguments, uow), (arguments, None))
            # A project Signoff keeps the caller's arguments; only a Global one states its scope.
            self.assertEqual(self.signoffs.lookup(self.agent_ctx, arguments, uow), (arguments, 'project:' + self.alpha))
            self.assertIs(self.signoffs.lookup(self.agent_ctx, arguments, uow)[0], arguments)


class TransportLookupTests(Harness):
    """The registered-agent MCP route: the agent's context carries only what the call's options select."""

    def setUp(self):
        super().setUp()
        base = self.agent_ctx

        def agent_context(principal, *, diagnostic=False, project_id=None, session_registration_id=None,
                          review_project_id=None):
            return replace(base, project_id=project_id, review_project_id=review_project_id)
        # The scope options' public ids are read from the database.
        runtime = NS(registry=self.registry, application=self.app, agent_context=agent_context, database=self.db)
        self.transport = mcp.MCPTransport(runtime, None, None)
        self.actor = NS(principal=base.principal, registration_id=None, credential_id=str(uuid4()))

    def shown(self, internal):
        """Agents over MCP are shown a record's public id, never its internal one."""
        with self.db.read() as uow:
            return public_ids.registered(uow.connection, internal)

    def send(self, name, arguments):
        return asyncio.run(self.transport._single_result(name, arguments, self.actor))

    def test_the_mcp_route_finds_the_review_scope_from_the_id(self):
        signoff, general = self.ask(self.alpha), self.ask(None)
        for chosen, project in ((signoff, self.alpha), (general, None)):
            read = self.send('signoffs_get', {'signoff_id': chosen['id']})
            self.assertEqual(read['status'], 'ok', read)
            self.assertEqual(read['data']['signoff']['id'], self.shown(chosen['id']))
            written = self.send('signoffs_comment', {'signoff_id': chosen['id'], 'text': 'Over MCP.',
                                                     'idempotency_key': str(uuid4())})
            self.assertEqual(written['status'], 'ok', written)
            self.assertEqual(self.notes(chosen['id']), ['Over MCP.'])
            with self.db.read() as uow:
                stored = uow.connection.execute('SELECT review_project_id FROM signoffs WHERE id=?', (chosen['id'],)).fetchone()
            self.assertEqual(stored[0], project)
        wrong = self.send('signoffs_get', {'signoff_id': signoff['id'], 'project_id': self.beta})
        self.assertEqual(wrong['error']['details']['signoff']['review_project_id'], self.alpha)
        missing = self.send('signoffs_get', {'signoff_id': str(uuid4())})
        self.assertEqual((missing['error']['code'], missing['error']['message']), ('not_found', ELSEWHERE))

    # -- a reference to a Signoff -------------------------------------------------------------------------------------

    def test_a_signoff_reference_is_completed_only_for_a_signoff_the_caller_may_read(self):
        references = References(Ref(('item',)), kinds={**KINDS, 'signoff': reference_kind(self.signoffs)})
        visible, in_global = self.ask(self.alpha), self.ask(None)
        outside = self.ask(self.gamma, ctx=self.owner_ctx, key='outside')
        denied = self.ask(self.beta, key='denied')
        self.policy.modes[(self.agent, self.beta, 'signoffs_get')] = 'deny'

        def project_of(signoff_id, kinds=references):
            with self.db.read() as uow:
                done = kinds(self.app, self.agent_ctx, {'item': {'type': 'signoff', 'id': signoff_id}}, uow)
            return plain(done)['item']['project_id']
        self.assertEqual(project_of(visible['id']), self.alpha)
        unknown = project_of(str(uuid4()))
        self.assertIsNone(unknown)
        for signoff in (in_global, outside, denied):
            self.assertEqual(project_of(signoff['id']), unknown, signoff['request_key'])
        # The Signoff visibility rule is applied to the one record: where it says the caller may not read it, the
        # reference reads as Global, while the same record is completed by a kind without that rule.
        blind = NS(sources=NS(readable=lambda ctx, candidates, uow: {}))
        withheld = References(Ref(('item',)), kinds={**KINDS, 'signoff': reference_kind(blind)})
        self.assertIsNone(project_of(visible['id'], withheld))
        self.assertEqual(project_of(visible['id'], References(Ref(('item',)))), self.alpha)


class AnyRecord:
    """A record boundary that admits every id."""

    def __contains__(self, identity):
        return True


if __name__ == '__main__':
    unittest.main()

class SignoffSearchTests(Harness):
    def seed(self, count, *, operation='whatsapp_send', preview=None, target='edwin@example.com', project=None, state='pending'):
        import json
        original = self.ask(project, key=str(uuid4()), ctx=self.owner_ctx if project == self.gamma else None)
        ids = [str(uuid4()) for _ in range(count)]
        with self.db.transaction() as uow:
            columns = [row[1] for row in uow.connection.execute('PRAGMA table_info(signoffs)')]
            substitutions = {'id': '?', 'updated_sequence': '?', 'operation_name': '?', 'preview_json': '?',
                             'expected_targets_json': '?', 'state': '?', 'request_key': 'NULL'}
            select = ','.join(substitutions.get(column, column) for column in columns)
            maximum = uow.connection.execute('SELECT MAX(updated_sequence) FROM signoffs').fetchone()[0]
            sql = f"INSERT INTO signoffs ({','.join(columns)}) SELECT {select} FROM signoffs WHERE id=?"
            uow.connection.executemany(sql, [(sid, operation,
                json.dumps(preview or {'title': 'Sent message', 'explanation': 'Hello Edwin'}, ensure_ascii=False),
                json.dumps([{'resource': {'resource_id': target}}]), state, maximum + n + 1, original['id'])
                for n, sid in enumerate(ids)])
            uow.connection.execute("UPDATE change_sequences SET value=? WHERE name='signoffs'", (maximum + count,))
        return ids

    def listed(self, project=None, **args):
        result = (self.call('signoffs_list', args, project_id=project) if project else
                  self.call('signoffs_list', {'scope': 'global', **args}))
        self.assertEqual(result.status, 'ok', result.to_dict())
        return plain(result.data)

    def test_filters_order_limit_and_sync(self):
        ids = self.seed(12)
        self.seed(1, operation='fastmail_send', preview={'title': 'Another topic'}, target='other')
        operation = self.listed(operation_name='whatsapp_send', order='updated_desc')
        self.assertEqual([row['id'] for row in operation['items']], list(reversed(ids))[:10])
        self.assertEqual([row['id'] for row in self.listed(target='edwin@example.com', order='updated_desc')['items']], list(reversed(ids))[:10])
        self.assertEqual([row['id'] for row in self.listed(query='HELLO edwin', order='updated_desc')['items']], list(reversed(ids))[:10])
        self.assertEqual(self.listed(target='edwin')['items'], [])
        sync = self.listed(operation_name='whatsapp_send', updated_after=0, limit=100)
        self.assertEqual([row['id'] for row in sync['items']], ids)
        page = self.listed(operation_name='whatsapp_send', order='updated_desc', limit=3)
        following = self.listed(operation_name='whatsapp_send', order='updated_desc', limit=3, cursor=page['next_cursor'])
        self.assertEqual([row['id'] for row in following['items']], list(reversed(ids))[3:6])
        chat = self.seed(1, target='account', preview={'title': 'Sent', 'changes': [{'fields': [
            {'path': 'chat_id', 'after': 'chat-123'}, {'path': 'text', 'after': 'not-a-recipient'}]}]})[0]
        self.assertEqual([row['id'] for row in self.listed(target='chat-123')['items']], [chat])
        self.assertEqual(self.listed(target='not-a-recipient')['items'], [])

    def test_the_window_bounds_a_search_that_finds_something_and_never_one_that_finds_nothing(self):
        old = self.seed(2, preview={'title': 'Needle and thread'})
        new = self.seed(1, preview={'title': 'Needle'})[0]
        self.seed(3, preview={'title': 'Other'})
        with patch('qorqut_operations.signoffs.service.SEARCH_WINDOW', 5):
            first = self.listed(query='needle')
            self.assertEqual([row['id'] for row in first['items']], [new])
            self.assertTrue(first['search_capped'])
            older = self.listed(query='needle', search_cursor=first['search_cursor'])
            self.assertEqual({row['id'] for row in older['items']}, set(old))
            self.assertFalse(older['search_capped'])
            only_old = self.listed(query='thread', limit=1)
            self.assertFalse(only_old['search_capped'])
            rest = self.listed(query='thread', limit=1, cursor=only_old['next_cursor'])
            self.assertEqual({row['id'] for page in (only_old, rest) for row in page['items']}, set(old))

    # -- a search that finds nothing ---------------------------------------------------------------------------------

    @staticmethod
    def message(name, text='See you on Friday'):
        return {'title': 'Send WhatsApp message', 'changes': [{'fields': [
            {'path': 'chat_name', 'after': name}, {'path': 'text', 'after': text}]}]}

    def test_a_name_is_found_in_any_case_and_offered_in_another_spelling(self):
        sent = self.seed(1, preview=self.message('Çağla'))[0]
        found = self.listed(query='ÇAĞLA')
        self.assertEqual([row['id'] for row in found['items']], [sent])
        self.assertNotIn('near_spellings', found)
        self.assertNotIn('left_out', found)
        place = {'id': sent, 'title': 'Send WhatsApp message', 'project_id': None, 'project_name': 'Global'}
        for scope in ({}, {'scope': 'project'}):
            nothing = self.listed(query='Cagla friday', **scope, project=self.alpha if scope else None)
            self.assertEqual(nothing['items'], [])
            self.assertEqual([(word['asked'], word['written'], word['in']) for word in nothing['near_spellings']['words']],
                             [('Cagla', 'Çağla', [place])])

    def test_a_hit_inside_another_word_still_offers_the_near_word(self):
        self.seed(1, preview={'title': 'Ask Lorena'})
        near = self.seed(1, preview={'title': 'Publish Ören'})[0]
        found = self.listed(query='oren')
        self.assertEqual(len(found['items']), 1)
        self.assertEqual([(word['written'], word['in'][0]['id']) for word in found['near_spellings']['words']], [('Ören', near)])
        # Once a card the search's own state filter hides holds the word itself, that is what the answer says.
        hidden = self.seed(1, preview={'title': 'Where is Oren'}, project=self.beta, state='applied')[0]
        found = self.listed(query='oren', states=['pending'])
        self.assertEqual([(entry['matches'], entry['with'], [place['id'] for place in entry['in']]) for entry in found['left_out']],
                         [(1, {'states': ['applied']}, [hidden])])

    def test_every_offered_call_lists_the_cards_it_counts(self):
        self.seed(2, preview=self.message('Bryn'), state='applied')
        self.seed(1, preview=self.message('Bryn'), state='rejected', project=self.alpha)
        self.seed(3, preview=self.message('Bryn'), operation='fastmail_send', project=self.beta)
        self.seed(1, preview=self.message('Bryn'), project=self.gamma)
        for project, filters, counts in (
                (None, {'states': ['pending'], 'operation_name': 'whatsapp_send'}, [3, 3]),
                (self.alpha, {'states': ['pending'], 'operation_name': 'whatsapp_send'}, [3, 3]),
                (self.alpha, {'states': ['pending']}, [6]), (None, {'category': 'platform_action'}, [6]),
                (self.alpha, {'responded': True}, [6])):
            with self.subTest(project=project, filters=filters):
                search = {'query': 'bryn', **filters}
                nothing = self.listed(project=project, **search)
                self.assertEqual(nothing['items'], [])
                self.assertNotIn('near_spellings', nothing)
                self.assertEqual([entry['matches'] for entry in nothing['left_out']], counts)
                for entry in nothing['left_out']:
                    shown = [row['id'] for row in self.listed(project=project, **{**search, **entry['with']})['items']]
                    self.assertEqual(len(shown), entry['matches'])
                    self.assertLessEqual({place['id'] for place in entry['in']}, set(shown))

    def test_a_card_out_of_reach_is_neither_offered_nor_counted(self):
        self.seed(1, preview=self.message('Çağla'), project=self.gamma)
        self.seed(1, preview=self.message('Bryn'), project=self.beta)
        for query in ('Cagla', 'çağla'):
            nothing = self.listed(query=query, states=['applied'])
            self.assertFalse({'near_spellings', 'left_out'} & nothing.keys())
        # A caller that may not list Global hears of its own project only.
        self.policy.modes[(self.agent, None, 'signoffs_list')] = 'deny'
        for query in ('Brynn', 'bryn'):
            nothing = self.listed(project=self.alpha, query=query)
            self.assertFalse({'near_spellings', 'left_out'} & nothing.keys())
