"""The four Trace read tools over the real operations layer: registration, who may call them, arguments, the owner's zone and
what comes back. The Trace file is the synthetic fixture of ``test_trace_read``."""
from datetime import datetime, timezone
import json
import tempfile
import unittest
from unittest.mock import patch

from qorqut.composition.policy import EXPERIENCE_READS, EXPERIENCE_WORK, TRACE_READS, resolve_operation_policy
from qorqut.trace import read
from qorqut.trace.tools import NAMES, Trace

import test_experience
import test_trace_read as fixtures
from test_trace_read import T

NOW = datetime(2026, 12, 3, 20, 30, tzinfo=timezone.utc)          # 21:30 in Oslo
SIZE = read.PAGE_CHARACTERS


class TraceCase(test_experience.ExperienceCase):
    """The tools registered on the experience tests' runtime (a Learning Applier, Ordubashy and a worker), reading a fixture."""

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = fixtures.Fixture(directory.name)
        self.addCleanup(self.store.connection.close)
        with self.runtime.database.transaction() as uow:
            for identity, name in ((self.lead, 'Ordubashy'), (self.worker, 'Atlas'), (self.applier.principal_id, 'Overseer')):
                uow.connection.execute('UPDATE principals SET display_name=? WHERE id=?', (name, identity))
        self.trace = Trace(self.runtime, root=self.store.root, zone='Europe/Oslo', clock=lambda: NOW,
                           body=lambda root, source: self.store.bodies.get(source)).register()

    def event(self, ts, kind, summary, agent='lead', **more):
        agent_id = {'lead': self.lead, 'worker': self.worker, 'applier': self.applier.principal_id, None: None}[agent]
        return self.store.add(ts, kind, summary, agent=agent_id, **more)

    def read(self, **more):
        return self.ok('trace_read', {'from': '2026-12-03', 'to': '2026-12-04', **more})

    def lines(self, result):
        return result['report'].split('\n')

    @staticmethod
    def ids(result):
        return fixtures.StoreCase.ids([result])


class RegistrationTests(TraceCase):
    def test_four_read_only_tools_for_agents_on_the_global_scope(self):
        self.assertEqual({entry.name for entry in self.runtime.registry.entries() if entry.name.startswith('trace_')}, set(NAMES))
        found = {name: self.runtime.registry.get(name) for name in NAMES}
        self.assertEqual(set(NAMES) | {'instruction_at'}, TRACE_READS)   # instruction_at is registered by the experience tools
        for name, entry in found.items():
            self.assertEqual((entry.effect_kind, entry.exposure, entry.scope_kinds, entry.supports_signoff),
                             ('read', frozenset({'mcp'}), frozenset({'global'}), False), name)
            self.assertTrue(entry.description.startswith('Learning Applier and Watcher only.'), name)
            self.assertTrue(entry.description.rstrip().endswith('Changes nothing.'), name)

    def test_the_arguments(self):
        schemas = {name: self.runtime.registry.get(name).input_schema for name in NAMES}
        self.assertEqual(list(schemas['trace_overview']['required']), ['from', 'to'])
        self.assertEqual(list(schemas['trace_read']['required']), ['from', 'to'])
        self.assertEqual(list(schemas['trace_open']['required']), ['event_id'])
        self.assertEqual(list(schemas['trace_search']['required']), ['text'])
        self.assertEqual(set(schemas['trace_read']['properties']), {'scope', 'from', 'to', 'agent', 'kinds', 'expand', 'cursor'})
        self.assertEqual(set(schemas['trace_overview']['properties']), {'scope', 'from', 'to', 'agent'})
        self.assertEqual(set(schemas['trace_open']['properties']), {'scope', 'event_id', 'part', 'cursor'})
        self.assertEqual(set(schemas['trace_search']['properties']), {'scope', 'text', 'from', 'to', 'agent', 'kinds', 'cursor'})
        self.assertEqual(list(schemas['trace_open']['properties']['part']['enum']), ['input', 'result', 'text', 'handoff'])
        for schema in schemas.values():
            self.assertFalse(schema['additionalProperties'])

    def test_the_descriptions_say_what_the_contract_says(self):
        text = {name: self.runtime.registry.get(name).description for name in NAMES}
        for needle in ('HH:MM:SS ±hh:mm  actor → target  kind  text-or-summary  [id]', 'next_cursor', '30,000 characters',
                       'trace_open', 'inbox · n items · cleared in s', 'expand', 'owner\'s time zone'):
            self.assertIn(needle, text['trace_read'])
        self.assertIn('trace_open', text['trace_read'])
        self.assertIn('part', text['trace_open'])
        self.assertIn('double quotes', text['trace_search'])
        self.assertIn('hour', text['trace_overview'])
        for description in text.values():
            self.assertNotIn('Timeline', description)


class PolicyTests(TraceCase):
    def decision(self, name, role, *, defaults=None, overrides=None):
        return resolve_operation_policy(name, defaults or {}, overrides or {}, self.runtime.registry, role_id=role, scope='global').mode

    def test_they_are_the_learning_appliers_and_the_watchers_alone(self):
        self.assertLessEqual(TRACE_READS, EXPERIENCE_WORK)
        self.assertFalse(TRACE_READS & EXPERIENCE_READS)
        for name in NAMES:
            self.assertEqual([self.decision(name, role) for role in ('learning-applier', 'watcher', 'ordubashy', 'global-worker', None)],
                             ['allow', 'allow', 'deny', 'deny', 'deny'], name)
            # no role file and no override gives one to another role; a deny on another role is respected
            self.assertEqual(self.decision(name, 'ordubashy', overrides={name: 'allow'}), 'deny')
            self.assertEqual(self.decision(name, 'global-worker', defaults={name: 'allow'}), 'deny')
            self.assertEqual(self.decision(name, 'learning-applier', defaults={name: 'deny'}), 'deny')

    def test_only_the_learning_applier_and_the_watcher_get_through_the_handler(self):
        watcher = self.agent('watcher', 'Sentinel')
        for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker):
            for name, args in (('trace_overview', {'from': '2026-12-03', 'to': '2026-12-04'}), ('trace_read', {'from': '2026-12-03', 'to': '2026-12-04'}),
                               ('trace_open', {'event_id': '0' * 32}), ('trace_search', {'text': 'x'})):
                self.refused(name, args, ctx=ctx, code='forbidden')
        for ctx in (self.applier, watcher):
            self.assertIn('report', self.ok('trace_read', {'from': '2026-12-03', 'to': '2026-12-04'}, ctx=ctx))
            self.assertIn('report', self.ok('trace_overview', {'from': '2026-12-03', 'to': '2026-12-04'}, ctx=ctx))


class ReadTests(TraceCase):
    def setUp(self):
        super().setUp()
        self.first = self.event(T(9, 0), 'owner_message', 'Send the invoice.', agent='lead', actor='owner', refs={'via': 'chat'},
                                body='Send the invoice.')
        self.second = self.event(T(9, 1), 'tool_call', 'mail_send → ok', agent='lead', refs={'tool': 'mail_send'},
                                 body={'input': {'to': 'x@example.com'}, 'result': 'sent'})
        self.third = self.event(T(9, 2), 'thinking', 'thinking · 2 s', agent='worker', conversation='c2', body='Checking the numbers.')
        self.outside = self.event(T(23, 30), 'wake', 'next day', agent='lead')           # 00:30 on the 4th in Oslo

    def test_a_page_has_the_period_the_zone_and_the_lines(self):
        result = self.read()
        self.assertEqual(result['period'], {'from': '2026-12-03 00:00 +01:00', 'to': '2026-12-04 00:00 +01:00'})
        self.assertEqual(result['time_zone'], 'Europe/Oslo')
        self.assertNotIn('agent', result)
        self.assertNotIn('next_cursor', result)
        self.assertEqual(result['events'], 3)
        self.assertEqual(self.lines(result)[1:], [
            f'10:00:00 +01:00  owner  owner_message  Send the invoice.  [{self.first}]',
            f'10:01:00 +01:00  Ordubashy  tool_call  mail_send → ok  [{self.second}]',
            f'10:02:00 +01:00  Atlas  thinking  thinking · 2 s  [{self.third}]'])

    def test_an_agent_is_named_by_name_or_id(self):
        for name in ('Atlas', 'atlas', ' ATLAS ', self.worker):
            result = self.read(agent=name)
            self.assertEqual(result['agent'], 'Atlas')
            self.assertEqual(result['events'], 1, name)

    def test_an_unknown_agent_is_refused_with_the_names_there_are(self):
        error = self.refused('trace_read', {'from': '2026-12-03', 'to': '2026-12-04', 'agent': 'Nobody'}, code='not_found')
        self.assertIn('Atlas', error['message'])
        self.assertIn('Ordubashy', error['message'])

    def test_an_agent_the_trace_holds_events_of_is_found_by_id_even_when_it_is_gone(self):
        self.store.add(T(9, 30), 'wake', 'from a gone agent', agent='gone-agent')
        result = self.read(agent='gone-agent')
        self.assertEqual(result['events'], 1)
        self.assertIn('gone-agent  wake', result['report'])

    def test_two_agents_with_one_name_are_refused(self):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute('UPDATE principals SET display_name=? WHERE id=?', ('Atlas', self.lead))
        error = self.refused('trace_read', {'from': '2026-12-03', 'to': '2026-12-04', 'agent': 'atlas'})
        self.assertIn('More than one agent', error['message'])

    def test_kinds_and_expand_reach_the_page(self):
        result = self.read(kinds=['tool_call', 'thinking'], expand=['tool_call'])
        self.assertIn('    input:\n', result['report'])
        self.assertNotIn('owner_message', result['report'])
        self.assertNotIn('Checking the numbers.', result['report'])

    def test_a_date_and_a_time_are_read_in_the_owners_zone(self):
        self.assertEqual(self.read(**{'from': '10:01', 'to': '10:02'})['events'], 1)          # 10:01 Oslo today
        self.assertEqual(self.read(**{'from': '2026-12-03T10:01:00+01:00', 'to': '2026-12-03T09:02:00Z'})['events'], 1)
        self.assertEqual(self.read(**{'from': '2026-12-03T10:01:00', 'to': '2026-12-03T10:03:00'})['events'], 2)
        self.assertEqual(self.read(**{'from': '2026-12-02', 'to': '2026-12-05'})['events'], 4)

    def test_a_bad_period_is_refused(self):
        for bad in ({'from': 'yesterday'}, {'to': '2026-12-02'}, {'from': '2026-12-03', 'to': '2026-12-03'}):
            error = self.refused('trace_read', {'from': '2026-12-03', 'to': '2026-12-04', **bad})
            self.assertTrue(error['message'])
        self.refused('trace_read', {'from': '2026-12-03'})          # to is required

    def test_the_owners_zone_comes_from_the_workflow_zone_when_none_is_given(self):
        self.trace._zone = None
        with patch('qorqut.experience.runs.zone_name', lambda *a, **k: 'America/La_Paz'):
            result = self.read()
        self.assertEqual(result['time_zone'], 'America/La_Paz')
        self.assertIn('05:00:00 -04:00  owner  owner_message', result['report'])
        self.assertEqual(result['period']['from'], '2026-12-03 00:00 -04:00')
        with patch('qorqut.experience.runs.zone_name', lambda *a, **k: 'Not/AZone'):
            self.assertEqual(self.read()['time_zone'], 'UTC')

    def test_pages_are_under_the_bound_and_next_cursor_goes_back_unchanged(self):
        made = [self.event(T(10, i), 'owner_message', f'message {i}', actor='owner', refs={'via': 'chat'},
                           body=f'message {i} ' + ('words, "quoted"\n' * 700)) for i in range(7)]
        found, cursor, sizes = [], None, []
        while True:
            result = self.read(**({'cursor': cursor} if cursor else {}), kinds=['owner_message'])
            sizes.append(len(json.dumps(result, separators=(',', ':'))))
            found += self.ids(result)
            cursor = result.get('next_cursor')
            if not cursor:
                break
        self.assertGreater(len(sizes), 2)
        self.assertTrue(all(size < SIZE for size in sizes), sizes)
        self.assertEqual(found[1:], made)                      # the first event of the day comes before them

    def test_the_trace_not_being_there_yet_is_said(self):
        with tempfile.TemporaryDirectory() as empty:
            self.trace._root = empty
            error = self.refused('trace_read', {'from': '2026-12-03', 'to': '2026-12-04'}, code='trace_unavailable')
        self.assertIn('has not been built yet', error['message'])


class OpenTests(TraceCase):
    def test_an_event_opens_by_its_id(self):
        identity = self.event(T(9, 1), 'tool_call', 'mail_send → ok', refs={'tool': 'mail_send'},
                              body={'input': {'to': 'x@example.com'}, 'result': 'sent'})
        opened = self.ok('trace_open', {'event_id': identity})
        self.assertEqual(opened['parts'], ['input', 'result'])
        self.assertEqual(opened['event']['actor'], 'Ordubashy')
        self.assertEqual(opened['event']['time'], '10:01:00 +01:00')
        self.assertIn('x@example.com', opened['text'])
        self.assertEqual(self.ok('trace_open', {'event_id': identity, 'part': 'result'})['text'], 'sent')

    def test_a_long_body_pages_by_character(self):
        body = 'line "x"\n' * 9000
        identity = self.event(T(9, 1), 'thinking', 'thinking · 30 s', body=body)
        first = self.ok('trace_open', {'event_id': identity})
        self.assertLess(len(json.dumps(first, separators=(',', ':'))), SIZE)
        second = self.ok('trace_open', {'event_id': identity, 'cursor': first['next_cursor']})
        self.assertEqual(second['from_character'], first['to_character'])
        self.assertEqual(body[:first['to_character']], first['text'])

    def test_refusals(self):
        self.refused('trace_open', {'event_id': '0' * 32}, code='not_found')
        self.refused('trace_open', {'event_id': 'not hex'})
        identity = self.event(T(9, 1), 'thinking', 'thinking', body='x')
        self.refused('trace_open', {'event_id': identity, 'part': 'input'}, says='its parts are: text')
        self.refused('trace_open', {'event_id': identity, 'cursor': '5'}, says='beyond the end')


class SearchAndOverviewTests(TraceCase):
    def setUp(self):
        super().setUp()
        self.a = self.event(T(9, 0), 'owner_message', 'invoice for Acme', actor='owner', refs={'via': 'chat'}, body='x',
                            text='Please send the invoice for Acme')
        self.b = self.event(T(9, 5), 'assistant_text', 'Sent the invoice', agent='worker', conversation='c2', text='Sent the invoice to Acme')
        self.event(T(9, 6), 'tool_call', 'mail_send → error', refs={'tool': 'mcp__qorqut__mail_send', 'is_error': True, 'error_code': 'smtp_down'})

    def test_search_finds_newest_first_and_narrows(self):
        result = self.ok('trace_search', {'text': 'invoice acme'})
        self.assertEqual(self.ids(result), [self.b, self.a])
        self.assertEqual((result['matches'], result['period'], result['time_zone']), (2, {'from': None, 'to': None}, 'Europe/Oslo'))
        narrowed = self.ok('trace_search', {'text': 'invoice acme', 'agent': 'atlas', 'from': '2026-12-03', 'to': '2026-12-04', 'kinds': ['assistant_text']})
        self.assertEqual(narrowed['matches'], 1)
        self.assertEqual(narrowed['agent'], 'Atlas')
        self.assertEqual(narrowed['period']['from'], '2026-12-03 00:00 +01:00')

    def test_search_pages_with_a_cursor(self):
        for i in range(120):
            self.event(T(10, i // 60, i % 60), 'thinking', f'needle {i} ' + 'z' * 200, text=f'needle {i} ' + 'z' * 200)
        seen, cursor = [], None
        while True:
            result = self.ok('trace_search', {'text': 'needle', **({'cursor': cursor} if cursor else {})})
            self.assertLess(len(json.dumps(result, separators=(',', ':'))), SIZE)
            seen += [line for line in result['report'].split('\n') if '  thinking  ' in line]
            cursor = result.get('next_cursor')
            if not cursor:
                break
        self.assertEqual(len(seen), 120)
        self.assertEqual(len(set(seen)), 120)

    def test_the_overview_counts_and_names_the_agent(self):
        result = self.ok('trace_overview', {'from': '2026-12-03', 'to': '2026-12-04'})
        self.assertEqual(result['events'], 3)
        self.assertIn('Events per agent\n  Ordubashy: 2 · ', result['report'])
        self.assertIn('  Atlas: 1 · assistant_text 1', result['report'])
        self.assertIn('  mail_send · smtp_down: 1 (of 1 failed, 1 calls of this tool)', result['report'])
        self.assertIn('2026-12-03 10:00 +01:00: 3', result['report'])
        narrowed = self.ok('trace_overview', {'from': '2026-12-03', 'to': '2026-12-04', 'agent': 'Atlas'})
        self.assertEqual((narrowed['events'], narrowed['agent']), (1, 'Atlas'))
        self.assertIn('· Atlas\n', narrowed['report'])


class WiringTests(unittest.TestCase):
    def test_the_service_registers_the_tools_beside_the_experience_tools(self):
        import inspect
        from qorqut.service import runtime
        source = inspect.getsource(runtime)
        self.assertIn('from qorqut.trace.tools import Trace', source)
        self.assertLess(source.index('Experience(runtime).register()'), source.index('Trace(runtime).register()'))


if __name__ == '__main__':
    unittest.main()
