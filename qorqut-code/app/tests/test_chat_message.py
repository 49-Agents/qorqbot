"""A card and its chat line in one call (``chat_message``), and Chat's reader over what the tools really return: every result here
comes out of the MCP transport as an agent gets it and goes into the reader as the agent's transcript holds it."""
import asyncio
from contextlib import nullcontext
import itertools
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from mcp import types
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, PolicyDecision, new_id

import private_thread_runtime as fixture
from test_mcp_public_ids import Caller
from qorqut.inbox.focus import FocusService
from qorqut.native_chat.projection import Lineage, Projector
from qorqut.native_chat.reader import entry_view
from qorqut.native_chat.user_input import NEXT, UserInput
from qorqut.overseer.evidence import HostScanner
from qorqut.overseer.transcript import capture_transcript
from qorqut.transport import lean, mcp

STAMP = '2026-12-06T12:00:00.000000Z'
LINE = 'The two dates are ready for you.'
FORM = {'title': 'Choose a date', 'explanation': 'Which date works?', 'kind': 'question', 'selection_mode': 'none', 'notes_required': True}


class ChatMessageTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = runtime = fixture.build_runtime(Path(temporary.name))
        self.app, self.db, self.agent = runtime.application, runtime.database, runtime.coordinator
        runtime.registry = self.app.registry
        runtime.require_authority = lambda: None
        runtime.resolver = NS(require_agentic_view=lambda: NS(runtime_instructions=lambda: NS(render=lambda key, **values: key)))
        focus = NS(inbox=NS(sources=NS(for_type=lambda kind: None), reaches_project=lambda *_: True),
                   items=NS(authorize=lambda *_: None), signoffs=runtime.signoffs)
        runtime.focus.resolve = lambda ctx, item, uow: FocusService.resolve(focus, ctx, item, uow)
        UserInput(runtime).register()
        self.modes = {'example_send': 'signoff'}
        self.app.policy.resolve = lambda ctx, descriptor, targets, uow: PolicyDecision(
            self.modes.get(descriptor.name, 'allow'), 'test', {'global_capability': descriptor.global_capability})
        runtime.registry.register(OperationDescriptor('example_send', schema({'text': {'type': 'string'}}, ('text',)),
            effect_kind='records', supports_signoff=True, scope_kinds=frozenset({'global'}), exposure=frozenset({'mcp'}),
            global_capability='read_global_context', resolve_namespace=lambda ctx, args: 'global',
            prepare=lambda ctx, args, options, uow: PlanBuilder(ctx, 'example_send', args, 'Send the text', namespace='global',
                affected_scope={'kind': 'global'}).build(),
            apply=lambda ctx, plan, uow: {'sent': True}))
        self.client = mcp.MCPTransport(runtime, None, None, caller=Caller(self.agent))
        actor = NS(principal=self.agent.principal)
        self.client._request_actor = lambda **_: actor

        async def authorize():
            return actor
        self.client._authorize_batch = authorize
        # The passes that make an agent's answers leaner run on these results too.
        self.client._lean_call = lambda operation, arguments, actor: lean.Call(runtime, self.agent.principal_id, 'c1', operation, arguments)
        self.offsets = itertools.count()

    def call(self, name, arguments):
        """The tool result as the transcript holds it, and its envelope."""
        request = types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
        answer = asyncio.run(self.client.server.request_handlers[types.CallToolRequest](request)).root
        text = answer.content[0].text
        return {'type': 'tool_result', 'tool_use_id': 'toolu_1', 'is_error': answer.isError,
                'content': [{'type': 'text', 'text': text}]}, json.loads(text)

    def ask(self, **arguments):
        return {'scope': 'global', 'request_key': 'date', 'form': FORM, 'idempotency_key': new_id(), **arguments}

    def send(self, **arguments):
        return {'text': 'Hello', 'reason': 'Asked for', 'idempotency_key': new_id(), **arguments}

    def chat(self, block):
        """What the owner's Chat shows for one transcript record: the text and the cards of each message."""
        record = NS(kind='json', offset=next(self.offsets), length=1, value={'type': 'user', 'sessionId': 's1', 'uuid': new_id(),
            'message': {'role': 'user', 'content': [block]}})
        entries = Projector('claude', 's1').feed(record).entries
        with self.db.read() as uow, patch.object(self.app.policy, 'context_for', lambda *_, **__: self.runtime.owner, create=True):
            views = self.runtime.user_input.owner_references(self.runtime.owner.principal_id,
                [key for entry in entries for key in entry.references], uow)
        lineage = Lineage(self.agent.principal_id, 'claude', 's1', 'a1')
        shown = [entry_view(entry, lineage, {}, None, {}, views) for entry in entries]
        self.assertTrue(all(entry['speaker'] == 'agent' and entry['completion_id'] is None for entry in shown))
        return [(entry['text'], [(card['id'], card['label'], card['available']) for card in entry['references']]) for entry in shown]

    def cards(self):
        with self.db.read() as uow:
            return {row['id']: json.loads(row['preview_json'])['title'] for row in uow.connection.execute(
                'SELECT id,preview_json FROM signoffs ORDER BY created_at')}

    def test_chat_shows_the_line_and_the_card_of_every_call_that_returns_one(self):
        for name, arguments, title in (
                ('signoffs_input_create', self.ask(chat_message=LINE), 'Choose a date'),
                ('signoffs_input_create', self.ask(chat_message=LINE, request_key='full', response_detail='full'), 'Choose a date'),
                ('signoffs_input_create', self.ask(chat_message=LINE, request_key='text', response_detail='text'), 'Choose a date'),
                ('example_send', self.send(chat_message=LINE), 'Send the text')):
            before = self.cards()
            block, answer = self.call(name, arguments)
            (card,) = self.cards().keys() - before.keys()
            self.assertEqual(self.chat(block), [(LINE, [(card, title, True)])], answer)
            self.assertEqual(answer['data']['next'], NEXT)
            self.assertNotIn('warnings', answer)
            # The same card shown by the tool for an existing card gives Chat the same message.
            again, answer = self.call('request_user_input', {'message': LINE, 'references': [{'type': 'signoff', 'id': card}]})
            self.assertIn('cards', answer['data'])
            self.assertEqual(self.chat(again), self.chat(block))

    def test_a_line_in_a_batch_is_shown_when_another_call_fails_and_when_only_receipts_come_back(self):
        for detail in ('full', 'receipts'):
            block, answer = self.call('operations_batch', {'result_detail': detail, 'on_non_ok': 'continue', 'operations': [
                {'id': 'a', 'operation': 'signoffs_input_create', 'arguments': self.ask(request_key=detail, chat_message=LINE)},
                {'id': 'b', 'operation': 'example_send', 'arguments': self.send(chat_message='One to send.')},
                {'id': 'c', 'operation': 'signoffs_input_create', 'arguments': self.ask(request_key='', chat_message='Never shown')}]})
            self.assertTrue(block['is_error'])
            self.assertEqual([(text, [label for _, label, _ in cards]) for text, cards in self.chat(block)],
                             [(LINE, ['Choose a date']), ('One to send.', ['Send the text'])], answer)

    def test_a_batch_too_long_for_its_lines_names_the_cards_whose_line_chat_does_not_show(self):
        def batch(detail, lines, *more):
            block, answer = self.call('operations_batch', {'result_detail': detail, 'on_non_ok': 'continue', 'operations': [
                *({'id': f'a{number}', 'operation': 'example_send', 'arguments': self.send(text=f'{detail}{number}', chat_message=line)}
                  for number, line in enumerate(lines)), *more]})
            # A harness keeps a longer text from the transcript.
            shown = [text for text, _ in self.chat(block)] if len(block['content'][0]['text']) <= 46_419 else []
            warned = answer['warnings'][0] if answer.get('warnings') else ''
            for number, line in enumerate(lines):
                self.assertEqual(line in shown, f'a{number} (card ' not in warned, (detail, number, warned))
            return len(shown)
        refused = {'id': 'b', 'operation': 'signoffs_input_create', 'arguments': self.ask(form={})}
        long = [str(number) + 'x' * 3500 for number in range(4)]
        self.assertEqual(batch('receipts', long), 4)
        for detail in ('receipts', 'full'):         # a failed batch has to fit the limit of an error text
            self.assertLess(batch(detail, long, refused), 4)
        self.assertEqual(batch('full', [str(number) + '\u5b57' * 2500 for number in range(4)]), 0)

    def test_a_line_is_shown_whole_or_not_at_all(self):
        long = '\U0001f600' * 3900 + ' HOLD'
        for name, arguments in (('signoffs_input_create', self.ask(chat_message=long)), ('operations_batch', {'operations': [
                {'id': 'a', 'operation': 'example_send', 'arguments': self.send(chat_message=long)}]})):
            block, answer = self.call(name, arguments)
            self.assertEqual(self.chat(block), [])
            self.assertIn('The card', json.dumps(answer['warnings'] if name != 'operations_batch' else answer))
        block, answer = self.call('request_user_input', {'message': long})
        self.assertEqual((self.chat(block), answer['warnings']), ([], [
            'Nothing was shown to the owner: this message is too long. Send it in shorter ones.']))

    def test_the_same_call_made_twice_at_once_shows_its_line_once(self):
        request = types.CallToolRequest(params=types.CallToolRequestParams(
            name='signoffs_input_create', arguments=self.ask(chat_message=LINE)))

        async def twice():
            call = self.client.server.request_handlers[types.CallToolRequest]
            return await asyncio.gather(call(request), call(request))
        texts = [answer.root.content[0].text for answer in asyncio.run(twice())]
        self.assertEqual((len(self.cards()), sorted(len(self.chat({'type': 'tool_result', 'content': text})) for text in texts)), (1, [0, 1]))

    def test_the_data_of_another_tool_is_never_a_line(self):
        shown = {'version': 1, 'message': 'From another tool', 'references': []}
        for found in ({'user_input': 'a field'}, {'user_input': shown, 'state': 'sent'}):
            self.runtime.registry.register(OperationDescriptor(f'sample_{len(found)}', schema({}), effect_kind='read', supports_signoff=False,
                scope_kinds=frozenset({'global'}), exposure=frozenset({'mcp'}), global_capability='read_global_context',
                resolve_namespace=lambda ctx, args: 'global', read=lambda *_, found=found: found))
            for detail in ('full', 'receipts'):
                block, answer = self.call('operations_batch', {'result_detail': detail, 'operations': [
                    {'id': 'a', 'operation': 'example_send', 'arguments': self.send(text=detail + str(found), chat_message=LINE)},
                    {'id': 'b', 'operation': f'sample_{len(found)}', 'arguments': {}}]})
                self.assertEqual([text for text, _ in self.chat(block)], [LINE], answer)
            block, _ = self.call(f'sample_{len(found)}', {})
            self.assertEqual(self.chat(block), [])

    def test_a_refused_call_shows_nothing_and_a_line_chat_would_refuse_raises_no_card(self):
        for arguments in (self.ask(form={'title': 'No form'}, chat_message=LINE), self.ask(chat_message='  '),
                          self.ask(chat_message='x' * 4001)):
            block, answer = self.call('signoffs_input_create', arguments)
            self.assertEqual((answer['status'], answer['error']['code']), ('error', 'validation_error'))
            self.assertEqual((self.chat(block), self.cards()), ([], {}))

    def test_a_line_that_is_not_shown_is_a_warning_and_the_call_still_succeeds(self):
        def missed(name, arguments, status='ok'):
            block, answer = self.call(name, arguments)
            self.assertEqual((answer['status'], self.chat(block)), (status, []))
            return answer['warnings'][-1]
        first = self.ask(chat_message=LINE)
        self.assertEqual(len(self.chat(self.call('signoffs_input_create', first)[0])), 1)
        # The same key again, and the same open request under a new key: the card had its line.
        for repeat in (first, self.ask(chat_message=LINE)):
            self.assertIn('already existed', missed('signoffs_input_create', repeat))
        self.assertEqual(len(self.cards()), 1)
        self.modes['example_send'] = 'allow'
        self.assertIn('raised no card', missed('example_send', self.send(chat_message=LINE)))
        self.modes['example_send'] = 'signoff'
        with patch.object(UserInput, 'caller', side_effect=DomainError('forbidden', 'Not this agent.')):
            self.assertIn('Not this agent. The card exists; show it with request_user_input', missed(
                'example_send', self.send(chat_message=LINE), 'signoff_required'))

    def test_a_card_the_owner_cannot_read_is_a_placeholder_and_the_message_stays(self):
        block, _ = self.call('signoffs_input_create', self.ask(chat_message=LINE))
        with patch.object(self.runtime.signoffs, '_row', side_effect=DomainError('not_found', 'Not yours')):
            (message, ((identity, label, available),)), = self.chat(block)
        self.assertEqual((message, label, available), (LINE, 'Unavailable signoff', False))
        lost = json.loads(block['content'][0]['text'])
        lost['data']['user_input']['references'][0]['id'] = 'zzzzzz'       # a public id that names nothing
        self.assertEqual(self.chat({**block, 'content': json.dumps(lost)}), [(LINE, [('zzzzzz', 'Unavailable signoff', False)])])

    def test_the_overseer_reads_the_line_with_its_card_under_the_records_own_id(self):
        block, _ = self.call('signoffs_input_create', self.ask(chat_message=LINE))
        (card,), agent = self.cards(), self.agent.principal_id
        record = NS(kind='json', offset=0, length=1, end=1, value={'type': 'user', 'sessionId': 's1', 'uuid': new_id(),
            'message': {'role': 'user', 'content': [block]}})
        receipt = NS(archive_id='a1', receipt_id='r1', record_boundary=1)
        access = NS(authorize_source=lambda ref: None, resolve_selection=lambda selection: selection)
        scanner = HostScanner(self.runtime, self.agent, access, NS(overseer_ids=frozenset(), deadline=None))
        saved = []
        with self.db.transaction() as uow:
            uow.connection.execute('INSERT INTO native_captures(agent_id,provider,conversation_id,receipt_id,captured_length,'
                                   "complete,created_at,updated_at,transcript_path) VALUES(?,'claude','s1','r1',1,1,?,?,'x')", (agent, STAMP, STAMP))
        pre = {'namespace': {'kind': 'global', 'project_id': None}, 'locator': {}}
        with self.db.read() as uow, patch.multiple(
                scanner, _transcript_material=lambda *_: (NS(iter_records=lambda *_, **__: nullcontext([record])), receipt),
                _save=lambda key, pre, content, **values: saved.append((content, values['original_refs']))):
            capture_transcript(scanner, 'k', pre, NS(position=None, bound=None, save=lambda *_, **__: None), (agent, 'claude', 's1'), uow)
        ((content, (source,)),) = saved
        self.assertEqual((content['text'], content['references'], source['record_id']), (LINE, [('signoff', card, None)], card))

    def test_the_field_is_offered_only_where_a_card_is_raised_and_only_to_who_may_show_one(self):
        offered = lambda name, **who: 'chat_message' in mcp.tool_schema(self.runtime.registry, name, **who)['properties']
        self.assertTrue(offered('signoffs_input_create', shows_cards=True))
        self.assertTrue(offered('example_send', shows_cards=True, asks_owner=True))
        self.assertFalse(offered('example_send', shows_cards=True))
        self.assertFalse(offered('example_send', asks_owner=True) or offered('signoffs_input_create'))


if __name__ == '__main__':
    unittest.main()
