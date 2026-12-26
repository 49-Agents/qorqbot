import json
import threading
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from qorqut_agentic.behavior.tool_help import ToolInstructions, defaults
from qorqut.transport import mcp


class Registry:
    def __init__(self, frozen=True):
        self.frozen = frozen
        self.descriptor = SimpleNamespace(name='sample', description='Example', effect_kind='read',
            external_read=False, input_schema={'type': 'object', 'properties': {}},
            transport_only=False, supports_signoff=False, alias_bindings={})

    def get(self, name):
        if name not in ('sample', 'alias'):
            raise KeyError(name)
        return self.descriptor


class View:
    def __init__(self):
        self.messages = dict(defaults())
        self.local = threading.local()
        self.snapshots = 0

    @contextmanager
    def read_snapshot(self):
        self.snapshots += 1
        self.local.active = True
        try:
            yield
        finally:
            self.local.active = False

    def tool_instructions(self):
        assert self.local.active
        return ToolInstructions(json.dumps({'format': 1, 'messages': self.messages}))


class Caller:
    def __init__(self, view):
        self.view = view

    def inventory(self, actor):
        assert self.view.local.active
        return actor


def row(available=True, aliases=('alias',)):
    return {'canonical_operation': 'sample', 'available': available, 'exposed_aliases': aliases}


class DiscoveryCacheTests(unittest.TestCase):
    def setUp(self):
        self.view = View()
        self.registry = Registry()
        resolver = SimpleNamespace(require_agentic_view=lambda: self.view)
        self.runtime = SimpleNamespace(registry=self.registry, resolver=resolver)
        self.transport = mcp.MCPTransport(self.runtime, None, None, caller=Caller(self.view))

    def test_relay_is_listed_only_for_the_caller_who_may_relay_and_each_gets_its_own_cached_definition(self):
        self.registry.descriptor.input_schema = {'type': 'object', 'required': ['relay'], 'properties': {
            'note': {'type': 'string'}, 'relay': {'type': 'object'}}}
        with patch.object(self.transport, '_may_relay', return_value=False):
            others = self.transport._discover_tools([row(aliases=())])
        with patch.object(self.transport, '_may_relay', return_value=True):
            ordubashy = self.transport._discover_tools([row(aliases=())])
        self.assertNotIn('relay', others[0].inputSchema['properties'])
        self.assertNotIn('relay', others[0].inputSchema.get('required', []))
        self.assertIn('note', others[0].inputSchema['properties'])
        self.assertIn('relay', ordubashy[0].inputSchema['properties'])

    def test_the_short_form_is_ordubashys_alone_and_never_shared_through_the_cache(self):
        listed = []
        for coordinator in (True, False, None, True, False):  # None: who is calling cannot be told
            with patch.object(self.transport, '_may_relay', return_value=coordinator):
                tool, = self.transport._discover_tools([row(aliases=())])
            listed.append(tool.inputSchema['properties']['project_id'])
        short, whole = {'type': 'string'}, mcp.OPTION_SCHEMAS['project_id']
        self.assertEqual(listed, [short, whole, whole, short, whole])
        # This fixture has no store to ask, so the real check cannot tell: the forms stay whole.
        self.assertIsNone(self.transport._may_relay(SimpleNamespace(principal=SimpleNamespace(id='x'))))

    def test_the_handoff_tool_is_kept_loaded_for_ordubashy_only(self):
        self.registry.descriptor.name = mcp.HANDOFF
        self.registry.get = lambda name: self.registry.descriptor
        for relays, mark in ((True, {'anthropic/alwaysLoad': True}), (False, None), (True, {'anthropic/alwaysLoad': True})):
            with patch.object(self.transport, '_may_relay', return_value=relays):
                tool, = self.transport._discover_tools([row(aliases=())])
            self.assertEqual(tool.model_dump(by_alias=True)['_meta'], mark)
        self.registry.descriptor.name = 'sample'
        with patch.object(self.transport, '_may_relay', return_value=True):
            tool, = self.transport._discover_tools([{**row(aliases=()), 'canonical_operation': 'other'}])
        self.assertIsNone(tool.meta)

    def test_a_reason_is_asked_only_of_the_caller_whose_call_waits_for_the_owner(self):
        self.registry.descriptor.supports_signoff = True
        listed = {mode: self.transport._discover_tools([{**row(aliases=()), 'effective_mode': mode}])[0].inputSchema
                  for mode in ('allow', 'signoff')}
        self.assertNotIn('reason', listed['allow']['properties'])
        self.assertIn('reason', listed['signoff']['properties'])
        self.assertIn('reason', listed['signoff']['required'])

    def test_without_relay_takes_it_out_of_every_branch_and_leaves_other_schemas_alone(self):
        schema = {'type': 'object', 'properties': {'relay': {}, 'a': {}}, 'required': ['relay', 'a'],
                  'oneOf': [{'type': 'object', 'properties': {'relay': {}, 'b': {}}, 'required': ['relay']}]}
        trimmed = mcp.without_relay(schema)
        self.assertEqual(trimmed['properties'], {'a': {}})
        self.assertEqual(trimmed['required'], ['a'])
        self.assertEqual(trimmed['oneOf'][0]['properties'], {'b': {}})
        self.assertIn('relay', schema['properties'])                 # the given schema is not changed
        plain = {'type': 'object', 'properties': {'a': {}}}
        self.assertIs(mcp.without_relay(plain), plain)

    def test_cache_filters_copies_and_rebuilds(self):
        with patch.object(mcp, 'tool_schema', wraps=mcp.tool_schema) as schema:
            first = self.transport._discover_tools([row()])
            original = [tool.model_dump() for tool in first]
            first[0].inputSchema['properties']['damage'] = {}
            first[0].annotations.readOnlyHint = False
            self.assertEqual([tool.model_dump() for tool in self.transport._discover_tools([row()])], original)
            self.assertEqual(schema.call_count, 2)
            self.assertEqual(self.transport._discover_tools([row(False)]), [])
            self.assertEqual([x.name for x in self.transport._discover_tools([row(aliases=())])], ['sample'])
            self.assertEqual(schema.call_count, 2)
            key = next(iter(self.view.messages))
            self.view.messages[key] += ' changed'
            self.transport._discover_tools([row()])
            self.assertEqual(schema.call_count, 4)
            self.runtime.registry = Registry()
            self.transport._discover_tools([row()])
            self.assertEqual(schema.call_count, 6)
            self.runtime.registry = Registry(frozen=False)
            self.transport._discover_tools([row()])
            self.transport._discover_tools([row()])
            self.assertEqual(schema.call_count, 10)
        self.assertEqual(self.view.snapshots, 8)

    def test_invalid_instructions_fail_even_when_warm(self):
        self.transport._discover_tools([row()])
        self.view.messages.clear()
        with self.assertRaises(ValueError):
            self.transport._discover_tools([row()])

    def test_older_reader_cannot_replace_newer_generation(self):
        entered, resume = threading.Event(), threading.Event()
        original = self.view.tool_instructions
        old_messages = dict(self.view.messages)
        def instructions():
            if threading.current_thread().name == 'old':
                entered.set()
                self.assertTrue(resume.wait(5))
                return ToolInstructions(json.dumps({'format': 1, 'messages': old_messages}))
            return original()
        self.view.tool_instructions = instructions
        errors = []
        def old_reader():
            try:
                self.transport._discover_tools([row()])
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=old_reader, name='old')
        thread.start()
        self.assertTrue(entered.wait(5))
        self.view.messages[next(iter(self.view.messages))] += ' new'
        with patch.object(mcp, 'tool_schema', wraps=mcp.tool_schema) as schema:
            self.transport._discover_tools([row()])
            resume.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertFalse(errors)
            count = schema.call_count
            self.transport._discover_tools([row()])
            self.assertEqual(schema.call_count, count)


class RegisteredCallerTests(unittest.TestCase):
    def test_inventory_and_batch_skip_preparation(self):
        calls = []
        rows = [{'canonical_operation': mcp.BATCH_NAME, 'exposed_aliases': [],
                 'available': True, 'effective_mode': 'allow'}]
        def resolve(principal, *, include_preparation=True):
            calls.append((principal, include_preparation))
            return SimpleNamespace(data={'tools': rows})
        caller = mcp.RegisteredAgentCaller(SimpleNamespace(
            resolver=SimpleNamespace(resolve_agent_config=resolve)), None)
        actor = SimpleNamespace(principal='principal')
        self.assertEqual(caller.inventory(actor), rows)
        self.assertIs(caller.check_batch(actor), actor)
        self.assertEqual(calls, [('principal', False), ('principal', False)])


if __name__ == '__main__':
    unittest.main()
