"""The read side of the Trace: pages, cursors, expansion, folds, zones, search, overview and the opening of one event.

The store is a fixture: a file with the schema of docs/TRACE.md section 1 and rows inserted directly (all of it synthetic),
read through ``qorqut.trace.read`` exactly as the tools read it."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from zoneinfo import ZoneInfo

from qorqut_operations.contracts import DomainError

from qorqut.trace import read, store

SCHEMA = """
CREATE TABLE events (
  id TEXT PRIMARY KEY, ts TEXT NOT NULL, ts_end TEXT, agent_id TEXT, actor TEXT NOT NULL, target TEXT, kind TEXT NOT NULL,
  summary TEXT NOT NULL, full INTEGER NOT NULL, conversation_id TEXT, turn_id TEXT, refs_json TEXT NOT NULL DEFAULT '{}',
  source TEXT NOT NULL, producer TEXT NOT NULL);
CREATE INDEX events_ts ON events(ts);
CREATE INDEX events_kind_ts ON events(kind, ts);
CREATE INDEX events_conv ON events(conversation_id, ts);
CREATE TABLE event_agents (event_id TEXT NOT NULL, agent_id TEXT NOT NULL, PRIMARY KEY (event_id, agent_id)) WITHOUT ROWID;
CREATE INDEX event_agents_agent ON event_agents(agent_id, event_id);
CREATE VIRTUAL TABLE events_text USING fts5(id UNINDEXED, text);
CREATE TABLE index_state (producer TEXT, source TEXT, position TEXT, updated_at TEXT, PRIMARY KEY (producer, source));
"""
FULL_KINDS = {'owner_message', 'owner_interrupt', 'agent_message_sent', 'signoff_raised', 'signoff_answered', 'signoff_note',
              'signoff_draft_edit', 'owner_action', 'agent_message', 'thread_comment', 'telegram_in'}
OSLO, LA_PAZ = ZoneInfo('Europe/Oslo'), ZoneInfo('America/La_Paz')


def T(hour, minute=0, second=0, *, day=3, micro=0, month=12):
    """A stored timestamp of December 2026."""
    return f'2026-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}.{micro:06d}Z'


NAMES = {'a1': 'Ordubashy', 'a2': 'Sentinel', 'a3': 'Scribe'}


class Fixture:
    """A synthetic Trace file and the bodies the (also synthetic) archive would hold."""

    def __init__(self, directory):
        self.root = Path(directory)
        path = store.trace_path(self.root)
        path.parent.mkdir(parents=True)
        self.connection = sqlite3.connect(path)
        self.connection.executescript('PRAGMA synchronous=OFF; PRAGMA journal_mode=MEMORY;' + SCHEMA + f'PRAGMA user_version={store.SCHEMA_VERSION};')
        self.bodies, self.count = {}, 0

    def add(self, ts, kind, summary, *, agent='a1', actor=None, target=None, full=None, conversation='c1', turn=None, refs=None,
            body=None, agents=None, ts_end=None, text=None, source=None):
        self.count += 1
        source = source or f'archive:claude/{conversation}#{self.count * 100}+90'
        identity = hashlib.sha256(f'{source}|{kind}|{self.count}'.encode()).hexdigest()[:32]
        actor = actor or (f'agent:{agent}' if agent else 'owner')
        full = int(kind in FULL_KINDS) if full is None else int(full)
        self.connection.execute('INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                (identity, ts, ts_end, agent, actor, target, kind, summary, full, conversation, turn,
                                 json.dumps(refs or {}), source, 'transcript'))
        for owner in (agents if agents is not None else ([agent] if agent else [])):
            self.connection.execute('INSERT OR REPLACE INTO event_agents VALUES (?,?)', (identity, owner))
        self.connection.execute('INSERT INTO events_text(id, text) VALUES (?,?)', (identity, text if text is not None else summary))
        if body is not None:
            self.bodies[source] = body if isinstance(body, str) else json.dumps(body)
        self.connection.commit()
        return identity

    def ctx(self, zone=OSLO, bodies=True):
        return read.Ctx(zone, lambda agent_id: NAMES.get(agent_id, agent_id),
                        (lambda source: self.bodies.get(source)) if bodies else (lambda source: None))

    def open(self):
        return read.open_trace(self.root)

    def query(self, lo=T(0), hi='2026-12-31T00:00:00.000000Z', **more):
        return read.Query(lo, hi, **more)


class StoreCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Fixture(directory.name)
        self.addCleanup(self.store.connection.close)
        self.reader = self.store.open()
        self.addCleanup(self.reader.close)

    def pages(self, query=None, *, budget=None, expand=(), ctx=None, limit=200):
        """Every page of a read, as the list of result dicts."""
        out, cursor = [], None
        for _ in range(limit):
            result = read.read_page(self.reader, query or self.store.query(), ctx or self.store.ctx(), cursor=cursor, expand=expand,
                                    **({'budget': budget} if budget else {}))
            out.append(result)
            cursor = result.get('next_cursor')
            if not cursor:
                return out
        self.fail('the pages did not end')

    @staticmethod
    def ids(pages):
        """The id at the end of each line that starts an event (not the lines of an expansion under it)."""
        found = []
        for page in pages:
            for line in page['report'].split('\n'):
                match = None if line.startswith(' ') else re.search(r'\[([0-9a-f]{32})\]$', line)
                if match:
                    found.append(match.group(1))
        return found

    @staticmethod
    def lines(pages):
        return '\n'.join(page['report'] for page in pages).split('\n')


class TimeTests(unittest.TestCase):
    NOW = datetime(2026, 12, 3, 20, 30, tzinfo=timezone.utc)      # 21:30 in Oslo, 16:30 in La Paz

    def test_an_iso_time_with_an_offset_is_taken_as_it_is(self):
        for text in ('2026-12-03T14:30:00+01:00', '2026-12-03T13:30:00Z', '2026-12-03T08:30:00-05:00', '2026-12-03T13:30:00.000000Z'):
            self.assertEqual(read.parse_when(text, OSLO, self.NOW), datetime(2026, 12, 3, 13, 30, tzinfo=timezone.utc), text)

    def test_a_form_without_an_offset_is_read_in_the_owners_zone(self):
        self.assertEqual(read.parse_when('2026-12-03T14:30:00', OSLO, self.NOW), datetime(2026, 12, 3, 13, 30, tzinfo=timezone.utc))
        self.assertEqual(read.parse_when('2026-12-03 14:30', LA_PAZ, self.NOW), datetime(2026, 12, 3, 18, 30, tzinfo=timezone.utc))

    def test_a_bare_date_is_the_start_of_that_day_there(self):
        self.assertEqual(read.parse_when('2026-12-03', OSLO, self.NOW), datetime(2026, 12, 2, 23, 0, tzinfo=timezone.utc))
        self.assertEqual(read.parse_when('2026-12-03', LA_PAZ, self.NOW), datetime(2026, 12, 3, 4, 0, tzinfo=timezone.utc))

    def test_a_bare_time_is_that_time_today_there(self):
        # 20:30 UTC is already the 3rd in Oslo and still the 3rd in La Paz; 23:30 UTC would be the 4th in Oslo
        self.assertEqual(read.parse_when('14:30', OSLO, self.NOW), datetime(2026, 12, 3, 13, 30, tzinfo=timezone.utc))
        self.assertEqual(read.parse_when('9:05:07', LA_PAZ, self.NOW), datetime(2026, 12, 3, 13, 5, 7, tzinfo=timezone.utc))
        late = datetime(2026, 12, 3, 23, 30, tzinfo=timezone.utc)
        self.assertEqual(read.parse_when('08:00', OSLO, late), datetime(2026, 12, 4, 7, 0, tzinfo=timezone.utc))

    def test_a_bad_time_names_the_forms(self):
        for text in ('yesterday', '2026-13-01', '25:00', ''):
            with self.assertRaises(DomainError) as caught:
                read.parse_when(text, OSLO, self.NOW)
            self.assertEqual(caught.exception.code, 'validation_error')
            self.assertIn('ISO', str(caught.exception))

    def test_times_are_shown_with_the_zones_offset(self):
        self.assertEqual(read.clock(T(13, 30, 5), OSLO), '14:30:05 +01:00')
        self.assertEqual(read.clock(T(13, 30, 5), LA_PAZ), '09:30:05 -04:00')
        self.assertEqual(read.clock(T(13, 30, 5), ZoneInfo('Asia/Kolkata')), '19:00:05 +05:30')
        self.assertEqual(read.clock(T(13, 30, 5, month=7), OSLO), '15:30:05 +02:00')

    def test_durations(self):
        self.assertEqual([read.duration(seconds) for seconds in (0.6, 23, 125, 3700, 90000)],
                         ['0.6 s', '23 s', '2 min 5 s', '1 h 1 min', '1 d 1 h'])


class SizeTests(unittest.TestCase):
    def test_the_cost_is_the_json_length(self):
        self.assertEqual(read.cost('abc'), 3)
        self.assertEqual(read.cost('a\nb'), 4)
        self.assertEqual(read.cost('say "hi"'), 10)
        self.assertEqual(read.cost('é'), 6)

    def test_fit_takes_the_longest_prefix_that_costs_no_more(self):
        text = 'ab\ncd\nef'
        self.assertEqual(read.fit(text, 100), len(text))
        for room in range(0, 12):
            kept = read.fit(text, room)
            self.assertLessEqual(read.cost(text[:kept]), room)
            if kept < len(text):
                self.assertGreater(read.cost(text[:kept + 1]), room)

    def test_cursors_round_trip_and_refuse_anything_else(self):
        token = read.encode_cursor('r', T(12), 'abc')
        self.assertEqual(read.decode_cursor(token, 'r'), (T(12), 'abc'))
        for bad in (token, 'not a cursor', '', read.encode_cursor('r', 'nonsense', 'x')):
            with self.assertRaises(DomainError):
                read.decode_cursor(bad, 's')


class OpenTraceTests(unittest.TestCase):
    def test_a_missing_file_and_one_that_is_not_a_trace_are_said_plainly(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(DomainError) as missing:
                read.open_trace(directory)
            self.assertEqual(missing.exception.code, 'trace_unavailable')
            path = store.trace_path(directory)
            path.parent.mkdir(parents=True)
            path.write_bytes(b'not a database at all' * 50)
            with self.assertRaises(DomainError) as broken:
                read.open_trace(directory)
            self.assertEqual(broken.exception.code, 'trace_unavailable')
            self.assertTrue(broken.exception.retryable)

    def test_the_connection_is_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Fixture(directory)
            store.connection.close()
            connection = read.open_trace(directory)
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("DELETE FROM events")
            connection.close()


class LineTests(StoreCase):
    def test_a_line_has_time_actor_target_kind_text_and_id(self):
        identity = self.store.add(T(13, 30, 5), 'agent_message_sent', 'to Sentinel: check the build', agent='a1', target='agent:a2',
                                  body={'input': {'to': 'Sentinel', 'message': 'Please check the build.'}, 'result': 'sent'})
        report = self.pages()[0]['report']
        self.assertIn('## Thursday 2026-12-03 (Europe/Oslo)', report)
        self.assertIn(f'14:30:05 +01:00  Ordubashy → Sentinel  agent_message_sent  Please check the build.  [{identity}]', report)

    def test_an_event_that_is_not_in_full_shows_its_summary_and_id(self):
        identity = self.store.add(T(13), 'tool_call', 'tasks_list → ok · 0.4 s', refs={'tool': 'mcp__qorqut__tasks_list'},
                                  body={'input': {'limit': 5}, 'result': 'x'})
        report = self.pages()[0]['report']
        self.assertIn(f'14:00:00 +01:00  Ordubashy  tool_call  tasks_list → ok · 0.4 s  [{identity}]', report)
        self.assertNotIn('input', report)

    def test_a_full_event_carries_its_whole_multi_line_text_under_its_line(self):
        text = 'First line.\nSecond line, with "quotes".\n\nFourth.'
        identity = self.store.add(T(9), 'owner_message', 'First line.', agent='a1', actor='owner', body=text, refs={'via': 'chat'})
        report = self.pages()[0]['report']
        self.assertIn(f'10:00:00 +01:00  owner  owner_message  [{identity}]\n    First line.\n    Second line, with "quotes".\n\n    Fourth.', report)

    def test_a_full_event_whose_body_cannot_be_read_shows_its_summary_and_says_so(self):
        self.store.add(T(9), 'owner_message', 'Summary of it.', actor='owner')
        report = self.pages()[0]['report']
        self.assertIn('owner_message  Summary of it.  (body not available)  [', report)

    def test_events_come_in_time_order_with_a_heading_when_the_local_day_changes(self):
        self.store.add(T(22, 59), 'wake', 'late', agent='a1')       # 23:59 in Oslo on the 3rd
        self.store.add(T(23, 0), 'wake', 'after midnight', agent='a1')   # 00:00 on the 4th
        self.store.add(T(10, 0, day=3), 'wake', 'early', agent='a1')
        lines = self.pages()[0]['report'].split('\n')
        self.assertEqual([line for line in lines if line.startswith('##')],
                         ['## Thursday 2026-12-03 (Europe/Oslo)', '## Friday 2026-12-04 (Europe/Oslo)'])
        order = [line.split('  ')[-2] for line in lines if '  wake  ' in line]
        self.assertEqual(order, ['early', 'late', 'after midnight'])

    def test_the_same_period_in_another_zone_shows_other_times(self):
        self.store.add(T(13, 30), 'wake', 'woke')
        oslo = self.pages(ctx=self.store.ctx(OSLO))[0]['report']
        la_paz = self.pages(ctx=self.store.ctx(LA_PAZ))[0]['report']
        self.assertIn('14:30:00 +01:00', oslo)
        self.assertIn('09:30:00 -04:00', la_paz)

    def test_the_period_agent_and_kinds_select_events(self):
        for hour, agent, kind in ((8, 'a1', 'wake'), (9, 'a2', 'wake'), (10, 'a1', 'system_notice'), (11, 'a1', 'wake')):
            self.store.add(T(hour), kind, f'{agent} {kind} {hour}', agent=agent)
        self.store.add(T(12), 'agent_message_sent', 'to a2', agent='a1', target='agent:a2', agents=['a1', 'a2'], body={'input': {'message': 'hi'}})
        found = lambda **more: sorted(line.split('  ')[-2] for line in self.lines(self.pages(self.store.query(T(8), T(12), **more))) if '  [' in line)
        self.assertEqual(found(), ['a1 system_notice 10', 'a1 wake 11', 'a1 wake 8', 'a2 wake 9'])
        self.assertEqual(found(agent_id='a2'), ['a2 wake 9'])
        self.assertEqual(found(kinds=('system_notice',)), ['a1 system_notice 10'])
        self.assertEqual(len(self.ids(self.pages(self.store.query(T(8), T(13), agent_id='a2')))), 2)   # a message to a2 also belongs to it

    def test_no_events_says_so(self):
        self.assertEqual(self.pages()[0], {'events': 0, 'report': 'No events in this period for these filters.'})

    def test_the_end_of_the_period_is_not_part_of_it(self):
        self.store.add(T(12), 'wake', 'at the end')
        self.assertEqual(self.ids(self.pages(self.store.query(T(0), T(12)))), [])
        self.assertEqual(len(self.ids(self.pages(self.store.query(T(12), T(13))))), 1)


class PagingTests(StoreCase):
    def fill(self, n=40, kind='wake'):
        return [self.store.add(T(10, i // 60, i % 60), kind, f'event number {i:03d} ' + 'x' * 60) for i in range(n)]

    def test_pages_stop_by_size_and_together_hold_every_event_once(self):
        made = self.fill(60)
        pages = self.pages(budget=1500)
        self.assertGreater(len(pages), 3)
        self.assertEqual(self.ids(pages), made)
        for page in pages[:-1]:
            self.assertIn('next_cursor', page)
            self.assertLessEqual(read.cost(page['report']), 1500)
        self.assertNotIn('next_cursor', pages[-1])

    def test_an_event_inserted_between_pages_neither_repeats_nor_skips_anything(self):
        made = self.fill(40)
        first = read.read_page(self.reader, self.store.query(), self.store.ctx(), budget=1500)
        taken = self.ids([first])
        later = self.store.add(T(10, 30), 'wake', 'arrived after the first page, later in time')
        earlier = self.store.add(T(10, 0, 0, micro=1), 'wake', 'arrived late but belongs before the cursor')
        rest, cursor = [], first['next_cursor']
        while cursor:
            page = read.read_page(self.reader, self.store.query(), self.store.ctx(), cursor=cursor, budget=1500)
            rest.append(page)
            cursor = page.get('next_cursor')
        everything = taken + self.ids(rest)
        self.assertEqual(len(everything), len(set(everything)))                  # nothing repeated
        self.assertEqual([identity for identity in everything if identity in made], made)    # nothing skipped, in order
        self.assertIn(later, everything)                                         # an event after the cursor is read
        self.assertNotIn(earlier, everything)                                    # one before it was already passed

    def test_events_with_one_timestamp_page_by_id(self):
        made = [self.store.add(T(10), 'wake', f'same instant {i} ' + 'y' * 80) for i in range(30)]
        pages = self.pages(budget=1200)
        self.assertGreater(len(pages), 3)
        self.assertEqual(sorted(self.ids(pages)), sorted(made))
        self.assertEqual(len(set(self.ids(pages))), 30)

    def test_a_page_of_heavily_escaped_text_stays_under_the_size_bound_as_json(self):
        for i in range(400):
            self.store.add(T(10, i // 60, i % 60), 'owner_message', 'x', actor='owner', refs={'via': 'chat'},
                           body='\n'.join(f'line "{n}" é ü ñ' for n in range(12)))
        pages = self.pages(budget=read.PAGE_CHARACTERS - read.PAGE_RESERVE)
        self.assertGreater(len(pages), 2)
        for page in pages:
            self.assertLess(len(json.dumps(page, separators=(',', ':'))), read.PAGE_CHARACTERS)
        self.assertEqual(len(self.ids(pages)), 400)

    def test_a_row_that_does_not_fit_the_rest_of_a_page_starts_the_next_one(self):
        small = self.store.add(T(10, 0), 'wake', 'small')
        big = self.store.add(T(10, 1), 'owner_message', 'big', actor='owner', body='z' * 3000)
        pages = self.pages(budget=1400)
        # the big body alone is larger than the page, so it is cut; but on its own page, after the small line
        self.assertEqual(self.ids(pages), [small, big])
        self.assertEqual(len(pages), 2)

    def test_a_body_larger_than_a_page_is_cut_and_the_rest_opens_with_trace_open(self):
        body = ''.join(f'row {i:05d} "q"\n' for i in range(9000))
        identity = self.store.add(T(10), 'owner_message', 'start', actor='owner', body=body, refs={'via': 'chat'})
        self.store.add(T(11), 'wake', 'after')
        pages = self.pages()
        self.assertEqual(len(pages), 2)                      # the huge message alone; the next event on the next page
        first = pages[0]
        self.assertLess(len(json.dumps(first, separators=(',', ':'))), read.PAGE_CHARACTERS)
        self.assertRegex(first['report'], rf'\[cut here: \d+ more characters\. Read the rest with trace_open event_id {identity} cursor \d+\]')
        # read the rest as the notice says, and put the text back together
        kept = int(first['report'].rsplit('cursor ', 1)[1].rstrip(']'))
        shown = '\n'.join(line[4:] for line in first['report'].split('\n')[2:-1])
        self.assertEqual(shown + '\n', body[:kept] if body[:kept].endswith('\n') else body[:kept] + '\n')
        text, cursor = '', str(kept)
        while cursor:
            opened = read.open_event(self.reader, self.store.ctx(), identity, cursor=cursor)
            text += opened['text']
            cursor = opened.get('next_cursor')
        self.assertEqual(body[:kept] + text, body)

    def test_an_expanded_body_larger_than_a_page_is_cut_where_trace_open_picks_it_up(self):
        result = ''.join(f'result row {i:05d} "x"\n' for i in range(9000))
        identity = self.store.add(T(10), 'tool_call', 'big_read → ok', refs={'tool': 'big_read'}, body={'input': {'path': '/a'}, 'result': result})
        first = self.pages(expand=['tool_call'])[0]
        self.assertLess(len(json.dumps(first, separators=(',', ':'))), read.PAGE_CHARACTERS)
        notice = re.search(rf'\[cut here: (\d+) more characters\. Read the rest with trace_open event_id {identity} cursor (\d+)\]', first['report'])
        self.assertTrue(notice, first['report'][-300:])
        kept = int(notice.group(2))
        whole = read.open_event(self.reader, self.store.ctx(), identity, budget=10 ** 7)['text']
        shown = first['report'].split('\n    ', 1)[1].rsplit('\n    [cut here', 1)[0].replace('\n    ', '\n')
        self.assertEqual(shown, whole[:kept])                 # what the line carries is the start of what trace_open opens
        self.assertEqual(int(notice.group(1)), len(whole) - kept)
        rest = read.open_event(self.reader, self.store.ctx(), identity, cursor=str(kept))
        self.assertEqual(rest['text'], whole[kept:kept + len(rest['text'])])

    def test_an_expanded_page_respects_the_bound_with_many_large_bodies(self):
        for i in range(30):
            self.store.add(T(10, 0, i), 'tool_call', f'tool {i}', refs={'tool': 'x_read'},
                           body={'input': {'path': f'/f{i}'}, 'result': 'result text "x"\n' * 400})
        pages = self.pages(expand=['tool_call'])
        self.assertGreater(len(pages), 3)
        for page in pages:
            self.assertLess(len(json.dumps(page, separators=(',', ':'))), read.PAGE_CHARACTERS)
        self.assertEqual(len(self.ids(pages)), 30)

    def test_a_bad_cursor_is_refused(self):
        with self.assertRaises(DomainError):
            read.read_page(self.reader, self.store.query(), self.store.ctx(), cursor='garbage')
        search = read.encode_cursor('s', T(10), 'abc')
        with self.assertRaises(DomainError):
            read.read_page(self.reader, self.store.query(), self.store.ctx(), cursor=search)


class ExpandTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.call = self.store.add(T(10, 0), 'tool_call', 'mail_get → ok', refs={'tool': 'mcp__qorqut__mail_get'},
                                   body={'input': {'id': 'm1', 'folder': 'INBOX'}, 'result': [{'type': 'text', 'text': 'Result words.'}]})
        self.think = self.store.add(T(10, 1), 'thinking', 'thinking · 4 s · 120 tokens', body='I should read the mail first.')
        self.empty = self.store.add(T(10, 2), 'thinking', 'thinking · 1 s · 10 tokens', body='')
        self.mail = self.store.add(T(10, 3), 'email_read', 'read: Invoice', refs={'email_subject': 'Invoice'},
                                   body={'input': {'id': 'm2'}, 'result': 'Dear owner, the invoice is attached.'})
        self.start = self.store.add(T(10, 4), 'session_start', 'conversation 2 started', body='Handoff: continue the invoice work.')
        self.lost = self.store.add(T(10, 5), 'browser_action', 'goto example.com')

    def report(self, expand):
        return self.pages(expand=expand)[0]['report']

    def test_nothing_is_expanded_by_default_except_what_is_in_full(self):
        report = self.report([])
        for text in ('Result words.', 'read the mail first', 'invoice is attached', 'Handoff:'):
            self.assertNotIn(text, report)

    def test_a_kind_expands_to_its_body(self):
        report = self.report(['tool_call'])
        self.assertIn(f'tool_call  mail_get → ok  [{self.call}]\n    input:\n    {{\n      "id": "m1",', report)
        self.assertIn('    result:\n    Result words.', report)
        self.assertNotIn('read the mail first', report)

    def test_thinking_email_and_handoff_expand(self):
        report = self.report(['thinking', 'email_read', 'session_start'])
        self.assertIn(f'thinking  thinking · 4 s · 120 tokens  [{self.think}]\n    I should read the mail first.', report)
        self.assertIn('Dear owner, the invoice is attached.', report)
        self.assertIn('    Handoff: continue the invoice work.', report)
        self.assertNotIn('Result words.', report)

    def test_all_expands_every_kind(self):
        report = self.report(['all'])
        for text in ('Result words.', 'read the mail first', 'invoice is attached', 'Handoff:'):
            self.assertIn(text, report)

    def test_an_expanded_event_without_a_body_says_why(self):
        report = self.report(['all'])
        self.assertIn(f'thinking  thinking · 1 s · 10 tokens  (no text kept)  [{self.empty}]', report)
        self.assertIn(f'browser_action  goto example.com  (body not available)  [{self.lost}]', report)

    def test_expanding_a_kind_does_not_change_the_other_lines(self):
        plain = self.report([]).split('\n')
        expanded = self.report(['thinking']).split('\n')
        for line in plain:
            if '  thinking  ' not in line:
                self.assertIn(line, expanded)


class InboxFoldTests(StoreCase):
    def loop(self, hour=10, *, agent='a1', turn='t1', conversation='c1', attempt='att-1', acknowledged=True, minute=0):
        """A nudge at hour:minute:00, three inbox events that arrived before it, and the agent's two inbox calls."""
        items = []
        for i, event_type in enumerate(('task_update', 'direct_message', 'task_update')):
            items.append(self.store.add(T(hour - 1, 59, i), 'inbox_event', f'inbox item {i}', agent=agent,
                                        conversation=None, actor='system',
                                        refs={'event_type': event_type, 'nudge_attempt_id': attempt,
                                              **({'acknowledged_at': T(hour, minute, 23)} if acknowledged else {})}))
        nudge = self.store.add(T(hour, minute, 0), 'nudge', 'inbox nudge', agent=agent, actor='system', target=f'agent:{agent}',
                               conversation=conversation, turn=turn, refs={'nudge_attempt_id': attempt})
        listing = self.store.add(T(hour, minute, 5), 'tool_call', 'inbox_list → ok', agent=agent, conversation=conversation, turn=turn,
                                 refs={'tool': 'mcp__qorqut__inbox_list'}, ts_end=T(hour, minute, 6))
        ack = self.store.add(T(hour, minute, 22), 'tool_call', 'inbox_acknowledge → ok', agent=agent, conversation=conversation, turn=turn,
                             refs={'tool': 'mcp__qorqut__inbox_acknowledge'}, ts_end=T(hour, minute, 23))
        return {'items': items, 'nudge': nudge, 'tools': [listing, ack]}

    def test_a_loop_is_one_line_with_its_items_by_type_and_how_long_it_took(self):
        made = self.loop()
        other = self.store.add(T(10, 0, 30), 'tool_call', 'tasks_list → ok', conversation='c1', turn='t1', refs={'tool': 'mcp__qorqut__tasks_list'})
        report = self.pages()[0]['report']
        self.assertIn(f'11:00:00 +01:00  system → Ordubashy  inbox  inbox · 3 items (2 task updates, 1 message) · cleared in 23 s  [{made["nudge"]}]', report)
        self.assertEqual(self.ids(self.pages()), [made['nudge'], other])         # only the loop line and the unrelated call
        self.assertEqual(self.pages()[0]['events'], 7)                           # the nudge, 3 items, 2 calls and the other call

    def test_expand_inbox_lists_what_the_loop_holds(self):
        made = self.loop()
        report = self.pages(expand=['inbox'])[0]['report']
        for identity in (made['nudge'], *made['items'], *made['tools']):
            self.assertIn(f'[{identity}]', report)
        self.assertIn('    ', report)
        lines = [line for line in report.split('\n') if line.startswith('    ') and '  [' in line]
        self.assertEqual(len(lines), 6)
        self.assertEqual(lines[0].strip().split('  ')[2], 'nudge')       # in time order the nudge comes first, items before it are listed after
        self.assertEqual([line.strip().split('  ')[2] for line in lines[1:]].count('inbox_event'), 3)

    def test_a_loop_with_nothing_acknowledged_says_so(self):
        self.loop(acknowledged=False)
        # the calls include inbox_acknowledge here, so use a loop without it
        self.store.connection.execute("DELETE FROM events WHERE summary LIKE 'inbox_acknowledge%'")
        self.store.connection.commit()
        report = self.pages()[0]['report']
        self.assertIn('inbox · 3 items (2 task updates, 1 message) · not acknowledged', report)

    def test_a_nudge_with_no_calls_and_no_items_is_a_plain_line(self):
        identity = self.store.add(T(10), 'nudge', 'inbox nudge', actor='system', target='agent:a1', turn='t1', refs={'nudge_attempt_id': 'x'})
        report = self.pages()[0]['report']
        self.assertIn(f'nudge  inbox nudge  [{identity}]', report)
        self.assertNotIn('inbox ·', report)

    def test_inbox_calls_outside_a_loop_stay_separate_lines(self):
        call = self.store.add(T(10), 'tool_call', 'inbox_list → ok', conversation='c1', turn='t9', refs={'tool': 'mcp__qorqut__inbox_list'})
        self.assertEqual(self.ids(self.pages()), [call])

    def test_a_loop_does_not_take_the_calls_of_another_turn(self):
        made = self.loop()
        later = self.store.add(T(10, 0, 40), 'tool_call', 'inbox_list → ok', conversation='c1', turn='t2', refs={'tool': 'mcp__qorqut__inbox_list'})
        self.assertEqual(self.ids(self.pages()), [made['nudge'], later])

    def test_two_agents_loops_interleave_and_fold_apart(self):
        first = self.loop(agent='a1', conversation='c1', turn='t1', attempt='att-1')
        second = self.loop(agent='a2', conversation='c2', turn='u1', attempt='att-2')
        self.assertEqual(sorted(self.ids(self.pages())), sorted([first['nudge'], second['nudge']]))
        report = self.pages()[0]['report']
        self.assertEqual(report.count('inbox · 3 items'), 2)
        self.assertEqual(self.ids(self.pages(self.store.query(agent_id='a2'))), [second['nudge']])

    def test_a_loop_reads_the_same_on_every_page_whichever_page_its_parts_fall_on(self):
        first = self.loop(hour=10, attempt='a')
        between = [self.store.add(T(10, 0, 10 + i), 'wake', f'wake {i} ' + 'w' * 70, agent='a3', conversation='c3') for i in range(12)]
        second = self.loop(hour=10, minute=5, attempt='b', agent='a2', conversation='c2', turn='u1')
        after = [self.store.add(T(10, 10, i), 'wake', f'late {i} ' + 'w' * 70, agent='a3', conversation='c3') for i in range(6)]
        expected = sorted([first['nudge'], second['nudge'], *between, *after])
        for budget in (300, 450, 700, 1500, 20000):
            with self.subTest(budget=budget):
                pages = self.pages(budget=budget)
                found = self.ids(pages)
                self.assertEqual(len(found), len(set(found)))
                self.assertEqual(sorted(found), expected)
                joined = '\n'.join(page['report'] for page in pages)
                self.assertEqual(joined.count('inbox · 3 items'), 2)
        every = [first['nudge'], *first['items'], *first['tools'], second['nudge'], *second['items'], *second['tools'], *between, *after]
        self.assertEqual(sum(page['events'] for page in self.pages(budget=450)), len(every))

    def test_a_filter_that_leaves_out_nudges_shows_the_calls_themselves(self):
        made = self.loop()
        found = self.ids(self.pages(self.store.query(kinds=('tool_call',))))
        self.assertEqual(sorted(found), sorted(made['tools']))
        folded = self.ids(self.pages(self.store.query(kinds=read.kinds_of(['inbox']))))
        self.assertEqual(folded, [made['nudge']])

    def test_a_nudge_before_the_period_leaves_its_calls_inside_it_unfolded(self):
        made = self.loop()
        found = self.ids(self.pages(self.store.query(lo=T(10, 0, 3))))
        self.assertEqual(sorted(found), sorted(made['tools']))


class TelegramFoldTests(StoreCase):
    def pair(self, message_id='77', text='Please book the call.'):
        arrived = self.store.add(T(10, 0, 0), 'telegram_in', 'telegram: Please book the call.', agent=None, actor='owner', agents=['a1'],
                                 conversation=None, body=text, refs={'telegram_message_id': message_id})
        reached = self.store.add(T(10, 0, 4), 'owner_message', 'Please book the call.', agent='a1', actor='owner', target='agent:a1',
                                 body=text, refs={'via': 'telegram', 'telegram_message_id': message_id})
        return arrived, reached

    def test_the_message_and_its_in_session_copy_are_one_line_with_both_times(self):
        arrived, reached = self.pair()
        report = self.pages()[0]['report']
        self.assertIn(f'11:00:00 +01:00  owner → Ordubashy  telegram_in  (in the session 11:00:04)  Please book the call.  [{arrived}] [{reached}]', report)
        self.assertEqual(self.ids(self.pages()), [reached])         # the last bracket on the line; the other id is in the line too
        self.assertEqual(report.count('Please book the call.'), 1)
        self.assertEqual(self.pages()[0]['events'], 2)

    def test_a_multi_line_message_keeps_its_text_under_the_line(self):
        arrived, reached = self.pair(text='Line one.\nLine two.')
        report = self.pages()[0]['report']
        self.assertIn(f'(in the session 11:00:04)  [{arrived}] [{reached}]\n    Line one.\n    Line two.', report)

    def test_the_same_on_every_page(self):
        self.pair()
        self.pair('78', 'Another one.')
        for budget in (330, 450, 20000):
            found = self.ids(self.pages(budget=budget))
            self.assertEqual(len(found), 2, budget)

    def test_a_copy_is_known_by_its_telegram_message_id_even_without_a_via(self):
        arrived = self.store.add(T(10, 0, 0), 'telegram_in', 'telegram: hi', agent=None, actor='owner', agents=['a1'], conversation=None,
                                 body='hi there', refs={'telegram_message_id': 91})
        reached = self.store.add(T(10, 0, 2), 'owner_message', 'hi there', agent='a1', actor='owner', target='agent:a1', body='hi there',
                                 refs={'telegram_message_id': 91})
        report = self.pages()[0]['report']
        self.assertIn(f'(in the session 11:00:02)  hi there  [{arrived}] [{reached}]', report)
        self.assertEqual(report.count('hi there'), 1)

    def test_a_chat_message_and_a_telegram_message_with_no_copy_stay_alone(self):
        chat = self.store.add(T(10), 'owner_message', 'typed in chat', agent='a1', actor='owner', body='typed in chat', refs={'via': 'chat'})
        lonely = self.store.add(T(10, 1), 'owner_message', 'sent by telegram', agent='a1', actor='owner', body='sent by telegram',
                                refs={'via': 'telegram', 'telegram_message_id': '5'})
        self.assertEqual(self.ids(self.pages()), [chat, lonely])

    def test_a_filter_on_the_in_session_kind_shows_it_alone(self):
        arrived, reached = self.pair()
        self.assertEqual(self.ids(self.pages(self.store.query(kinds=('owner_message',)))), [reached])
        self.assertNotIn('(in the session', self.pages(self.store.query(kinds=('owner_message',)))[0]['report'])
        self.assertIn('(in the session', self.pages(self.store.query(kinds=('telegram_in',)))[0]['report'])


class SignoffFoldTests(StoreCase):
    def raised(self, hour=9, title='Send the invoice'):
        return self.store.add(T(hour), 'signoff_raised', f'signoff: {title}', agent='a1', refs={'signoff_id': 's1', 'signoff_title': title},
                              body={'input': {'title': title, 'question': 'May I send it?'}})

    def answered(self, hour=10, **more):
        return self.store.add(T(hour), 'signoff_answered', 'approved: Send the invoice → Approve', agent=None, actor='owner', agents=['a1'],
                              conversation=None, body='Approve', refs={'signoff_id': 's1', **more})

    def test_an_answer_names_its_card_and_the_event_that_raised_it(self):
        raised, answered = self.raised(), self.answered()
        report = self.pages()[0]['report']
        self.assertIn(f'Approve · answers card "Send the invoice" raised 10:00:00 [{raised}]  [{answered}]', report)

    def test_the_raise_is_named_only_when_it_is_in_the_period(self):
        raised, answered = self.raised(), self.answered()
        report = self.pages(self.store.query(lo=T(9, 30)))[0]['report']
        self.assertIn('Approve · answers card "Send the invoice" (signoff s1)  [', report)
        self.assertNotIn(raised, report)

    def test_the_title_comes_from_the_summary_when_nothing_else_has_it(self):
        self.store.add(T(10), 'signoff_answered', 'rejected: Pay the supplier → Reject', agent=None, actor='owner', agents=['a1'],
                       conversation=None, body='Too much.', refs={'signoff_id': 's9'})
        self.assertIn('Too much. · answers card "Pay the supplier" (signoff s9)', self.pages()[0]['report'])

    def test_an_answer_with_no_card_id_is_a_plain_line(self):
        self.store.add(T(10), 'signoff_answered', 'answered: x', agent=None, actor='owner', agents=['a1'], conversation=None, body='Yes')
        self.assertNotIn('answers card', self.pages()[0]['report'])


class SearchTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.a = self.store.add(T(8), 'owner_message', 'invoice for Acme', actor='owner', refs={'via': 'chat'},
                                text='Please send the invoice for Acme before Friday')
        self.b = self.store.add(T(9), 'tool_call', 'mail_send → ok', refs={'tool': 'mail_send'}, text='{"to": "acme@example.com", "subject": "Invoice"}')
        self.c = self.store.add(T(10), 'assistant_text', 'Done: the invoice is out', text='Done: the invoice is out, Acme has it.', agent='a2')
        self.d = self.store.add(T(11), 'thinking', 'thinking · 3 s', text='The weather is nice today')

    def search(self, text, query=None, **more):
        return read.search_page(self.reader, query or self.store.query(lo=None, hi=None), text, self.store.ctx(), **more)

    def found(self, result):
        return self.ids([result])

    def test_every_word_must_appear_whole_and_in_any_order(self):
        self.assertEqual(self.found(self.search('invoice acme')), [self.c, self.b, self.a])
        self.assertEqual(self.found(self.search('acme invoice')), [self.c, self.b, self.a])
        self.assertEqual(self.found(self.search('invoice friday')), [self.a])
        self.assertEqual(self.found(self.search('invoic')), [])                  # whole words, no stemming
        self.assertEqual(self.found(self.search('weather')), [self.d])

    def test_a_quoted_text_is_a_phrase(self):
        self.assertEqual(self.found(self.search('"the invoice"')), [self.c, self.a])
        self.assertEqual(self.found(self.search('"invoice the"')), [])

    def test_newest_first_with_an_excerpt_around_the_match(self):
        result = self.search('acme')
        self.assertEqual(self.found(result), [self.c, self.b, self.a])
        self.assertEqual(result['matches'], 3)
        self.assertEqual(result['search'], 'events text (FTS5)')
        self.assertIn('**Acme**', result['report'])
        self.assertIn(f'11:00:00 +01:00  Sentinel  assistant_text  Done: the invoice is out  [{self.c}]\n    Done: the invoice is out, **Acme** has it.',
                      result['report'])

    def test_the_period_agent_and_kinds_narrow_the_search(self):
        self.assertEqual(self.found(self.search('acme', self.store.query(lo=T(8, 30), hi=None))), [self.c, self.b])
        self.assertEqual(self.found(self.search('acme', self.store.query(lo=None, hi=None, agent_id='a2'))), [self.c])
        self.assertEqual(self.found(self.search('acme', self.store.query(lo=None, hi=None, kinds=('tool_call', 'owner_message')))), [self.b, self.a])

    def test_pages_hold_every_match_once_even_when_one_arrives_between_them(self):
        made = [self.store.add(T(12, i // 60, i % 60), 'wake', f'needle number {i:03d} ' + 'n' * 60, text=f'needle {i} haystack') for i in range(50)]
        first = self.search('needle', budget=1500)
        self.assertIn('next_cursor', first)
        newer = self.store.add(T(13), 'wake', 'needle that arrived later', text='needle newest')       # newest-first: before the cursor
        older = self.store.add(T(12, 0, 0, micro=5), 'wake', 'needle older', text='needle older')       # after the cursor in this order
        found, cursor = self.found(first), first['next_cursor']
        while cursor:
            page = self.search('needle', cursor=cursor, budget=1500)
            found += self.found(page)
            cursor = page.get('next_cursor')
        self.assertEqual(len(found), len(set(found)))
        self.assertEqual([identity for identity in found if identity in made], made[::-1])
        self.assertIn(older, found)
        self.assertNotIn(newer, found)

    def test_the_summary_is_searched_when_the_text_index_cannot_be_used(self):
        self.store.connection.execute('DROP TABLE events_text')
        self.store.connection.commit()
        result = self.search('Acme')
        self.assertEqual(result['search'], 'summary lines (LIKE)')
        self.assertEqual(self.found(result), [self.a])           # only a summary mentions it
        self.assertEqual(self.found(self.search('invoice out')), [self.c])

    def test_text_with_no_word_in_it_is_searched_in_the_summaries(self):
        self.store.add(T(14), 'wake', 'cleared → ok', text='unrelated')
        result = self.search('→')
        self.assertEqual(result['search'], 'summary lines (LIKE)')
        self.assertEqual(len(self.found(result)), 2)          # this one and the fixture's mail_send → ok

    def test_a_search_cursor_is_not_a_read_cursor(self):
        result = self.search('acme', budget=300)
        self.assertIn('next_cursor', result)
        with self.assertRaises(DomainError):
            read.read_page(self.reader, self.store.query(), self.store.ctx(), cursor=result['next_cursor'])

    def test_nothing_found_says_so(self):
        self.assertEqual(self.search('zebra')['report'], 'No events match.')


class OpenTests(StoreCase):
    def test_a_tool_call_opens_with_its_input_and_result_and_a_part_picks_one(self):
        identity = self.store.add(T(10), 'tool_call', 'tasks_get → ok', refs={'tool': 'tasks_get', 'status': 'ok'},
                                  body={'input': {'id': 7}, 'result': [{'type': 'text', 'text': '{"title": "Pay"}'}]})
        opened = read.open_event(self.reader, self.store.ctx(), identity)
        self.assertEqual(opened['parts'], ['input', 'result'])
        self.assertTrue(opened['text'].startswith('input:\n{\n  "id": 7\n}\n\nresult:\n{\n  "title": "Pay"\n}'))
        self.assertEqual(opened['event']['kind'], 'tool_call')
        self.assertEqual(opened['event']['time'], '11:00:00 +01:00')
        self.assertEqual(opened['event']['refs'], {'tool': 'tasks_get', 'status': 'ok'})
        self.assertEqual(read.open_event(self.reader, self.store.ctx(), identity, part='input')['text'], '{\n  "id": 7\n}')
        self.assertEqual(read.open_event(self.reader, self.store.ctx(), identity, part='result')['text'], '{\n  "title": "Pay"\n}')

    def test_a_message_opens_as_text_and_a_start_also_as_handoff(self):
        message = self.store.add(T(10), 'agent_message_sent', 'to a2', target='agent:a2', body={'input': {'message': 'Words.'}, 'result': 'sent'})
        start = self.store.add(T(11), 'session_start', 'conversation 3', body='Handoff text.')
        self.assertEqual(read.open_event(self.reader, self.store.ctx(), message)['text'], 'Words.')
        self.assertEqual(read.open_event(self.reader, self.store.ctx(), message, part='result')['text'], 'sent')
        self.assertEqual(read.open_event(self.reader, self.store.ctx(), start, part='handoff')['text'], 'Handoff text.')
        self.assertEqual(read.open_event(self.reader, self.store.ctx(), start, part='text')['text'], 'Handoff text.')

    def test_a_part_the_event_does_not_have_is_refused_with_the_ones_it_has(self):
        identity = self.store.add(T(10), 'thinking', 'thinking · 1 s', body='Reasoning.')
        with self.assertRaises(DomainError) as caught:
            read.open_event(self.reader, self.store.ctx(), identity, part='result')
        self.assertIn('its parts are: text', str(caught.exception))

    def test_an_unknown_id_and_an_unreadable_body(self):
        with self.assertRaises(DomainError) as caught:
            read.open_event(self.reader, self.store.ctx(), '0' * 32)
        self.assertEqual(caught.exception.code, 'not_found')
        identity = self.store.add(T(10), 'tool_call', 'gone', refs={'tool': 'x'})
        opened = read.open_event(self.reader, self.store.ctx(), identity)
        self.assertEqual((opened['text'], opened['parts']), ('', []))
        self.assertIn('cannot be read now', opened['note'])
        with self.assertRaises(DomainError):
            read.open_event(self.reader, self.store.ctx(), identity, part='input')

    def test_a_long_body_is_paged_by_character_offset_and_comes_back_whole(self):
        body = ''.join(f'{i:06d} é "x"\n' for i in range(12000))
        identity = self.store.add(T(10), 'thinking', 'thinking · 40 s', body=body)
        text, cursor, pages = '', None, 0
        while True:
            opened = read.open_event(self.reader, self.store.ctx(), identity, cursor=cursor)
            self.assertLess(len(json.dumps(opened, separators=(',', ':'))), read.PAGE_CHARACTERS)
            self.assertEqual(opened['from_character'], len(text))
            text += opened['text']
            pages += 1
            cursor = opened.get('next_cursor')
            if not cursor:
                break
        self.assertGreater(pages, 3)
        self.assertEqual(text, body)
        self.assertEqual(opened['characters'], len(body))

    def test_a_cursor_past_the_end_is_refused(self):
        identity = self.store.add(T(10), 'thinking', 'thinking · 1 s', body='short')
        with self.assertRaises(DomainError):
            read.open_event(self.reader, self.store.ctx(), identity, cursor='99')


class OverviewTests(StoreCase):
    def test_the_numbers_of_a_period(self):
        for i in range(5):
            self.store.add(T(10, i), 'tool_call', 'x → ok', refs={'tool': 'mcp__qorqut__tasks_list', 'status': 'ok'})
        self.store.add(T(10, 10), 'tool_call', 'x → error', refs={'tool': 'mcp__qorqut__tasks_get', 'is_error': True, 'status': 'error',
                                                                  'error_code': 'not_found'})
        self.store.add(T(10, 11), 'tool_call', 'x → error', refs={'tool': 'mcp__qorqut__tasks_get', 'is_error': True, 'error_code': 'not_found'})
        self.store.add(T(10, 12), 'tool_call', 'x → error', refs={'tool': 'mcp__qorqut__tasks_get', 'status': 'failed'})
        self.store.add(T(10, 13), 'tool_call', 'x → ok', refs={'tool': 'mcp__qorqut__tasks_get', 'status': 'ok'})
        for i in range(3):
            self.store.add(T(11, i), 'thinking', 't', agent='a2', conversation='c2')
        self.store.add(T(11, 10), 'session_start', 'conversation 2', agent='a2', conversation='c2')
        self.store.add(T(11, 11), 'process_start', 'service started', agent='a2', conversation='c2')
        self.store.add(T(11, 12), 'bootstrap_recovery', 'recovered', agent='a2', conversation='c2')
        self.store.add(T(11, 13), 'compaction', 'compacted', agent='a2', conversation='c2')
        self.store.add(T(10, 0), 'owner_message', 'x', agent=None, actor='owner', conversation=None)
        result = read.overview(self.reader, self.store.query(T(0), T(23)), self.store.ctx())
        report = result['report']
        self.assertEqual(result['events'], 17)
        self.assertNotIn('capped', result)
        self.assertIn('Trace overview · 2026-12-03 01:00 +01:00 to 2026-12-04 00:00 +01:00 (Europe/Oslo) · all agents', report)
        self.assertIn('17 events · 3 agents with events · 2 conversations seen', report)
        self.assertIn('  Ordubashy: 9 · tool_call 9', report)
        self.assertIn('  Sentinel: 7 · thinking 3', report)
        self.assertIn('  (owner-only records): 1 · owner_message 1', report)
        self.assertIn('  tool_call: 9', report)
        self.assertIn('  2026-12-03 11:00 +01:00: 10', report)         # events per local hour (10:xx UTC)
        self.assertIn('  2026-12-03 12:00 +01:00: 7', report)
        self.assertIn('Busiest hours\n  2026-12-03 11:00 +01:00: 10', report)
        self.assertIn('  tasks_get · not_found: 2 (of 3 failed, 4 calls of this tool)', report)
        self.assertIn('  tasks_get · failed: 1 (of 3 failed, 4 calls of this tool)', report)
        self.assertNotIn('tasks_list ·', report)
        self.assertIn('  Sentinel: 1 conversations started · 1 process starts · 1 recoveries · 1 compactions', report)

    def test_an_agent_narrows_the_numbers_to_the_events_it_was_part_of(self):
        self.store.add(T(10), 'wake', 'a', agent='a1')
        self.store.add(T(10, 1), 'wake', 'b', agent='a2')
        self.store.add(T(10, 2), 'agent_message_sent', 'c', agent='a1', agents=['a1', 'a2'])
        result = read.overview(self.reader, self.store.query(T(0), T(23), agent_id='a2'), self.store.ctx(), label='Sentinel')
        self.assertEqual(result['events'], 2)
        self.assertTrue(result['report'].startswith('Trace overview · ') and '· Sentinel\n' in result['report'])

    def test_an_empty_period(self):
        self.assertIn('No events in this period.', read.overview(self.reader, self.store.query(T(0), T(23)), self.store.ctx())['report'])

    def test_a_short_period_lists_every_hour_and_a_long_one_lists_days(self):
        self.store.add(T(10), 'wake', 'a')
        self.store.add(T(10, day=9), 'wake', 'b')
        short = read.overview(self.reader, self.store.query(T(0), T(23)), self.store.ctx())['report']
        long = read.overview(self.reader, self.store.query(T(0), T(0, day=20)), self.store.ctx())['report']
        self.assertIn('Events per hour\n', short)
        self.assertNotIn('Events per day', short)
        self.assertIn('Events per day (a period over 48 hours is not listed hour by hour)\n  2026-12-03: 1\n  2026-12-09: 1', long)
        self.assertIn('Events per hour of the day, all days together\n  11:00: 2', long)

    def test_a_month_across_many_agents_is_one_result_under_the_bound_and_says_what_it_cut(self):
        rows, count = [], 0
        for agent in range(70):
            for day in range(1, 32):
                for hour in (8, 14, 21):
                    count += 1
                    ts = f'2026-12-{day:02d}T{hour:02d}:{agent % 60:02d}:00.000000Z'
                    rows.append((f'id{count}', ts, None, f'agent{agent}', f'agent:agent{agent}', None, f'kind_{count % 30}', 's', 0, f'c{agent}',
                                 None, json.dumps({'tool': f'tool_{count % 90}', 'is_error': count % 3 == 0, 'error_code': f'code_{count % 40}'}),
                                 'src', 'transcript'))
        self.store.connection.executemany('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
        self.store.connection.executemany('INSERT INTO events_text(id, text) VALUES (?,?)', [(row[0], 's') for row in rows])
        self.store.connection.commit()
        rows = [(row[0], row[3]) for row in rows]
        self.store.connection.executemany('INSERT INTO event_agents VALUES (?,?)', rows)
        self.store.connection.commit()
        query = read.Query('2026-12-01T00:00:00.000000Z', '2027-01-01T00:00:00.000000Z')
        result = read.overview(self.reader, query, self.store.ctx())
        self.assertEqual(result['events'], 70 * 31 * 3)
        self.assertLess(len(json.dumps(result, separators=(',', ':'))), read.PAGE_CHARACTERS)
        self.assertIn('capped', result)
        self.assertIn('Lists were capped: ', result['report'])
        self.assertTrue(any(item.startswith('agents: ') for item in result['capped']), result['capped'])
        self.assertIn('Events per day', result['report'])


if __name__ == '__main__':
    unittest.main()
