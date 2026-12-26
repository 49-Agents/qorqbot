"""The read side of the Trace: pages, folds, search, overview and the opening of one event.

Everything here reads ``operations/.runtime/trace.sqlite3`` (docs/TRACE.md section 1) and writes nothing. The tools in
``tools.py`` call these functions; the functions know nothing about operations, policy or agents' names beyond what they
are handed.

The store
---------
``open_trace(instance_root)`` opens the Trace file read-only through ``trace.store.open_trace(readonly=True)`` and raises
``DomainError('trace_unavailable')`` when there is no file yet or it was written by another schema version. This module reads
the columns of the ``events`` table, ``event_agents`` and ``events_text``, and nothing else.

``read_event_body(instance_root, event, trace)`` is the body of one event in the shape ``parts_of`` expects: for a tool call
(``tool_call``, ``email_read``, ``browser_action``, ``agent_message_sent``, ``signoff_raised``) a JSON object
``{"input": ..., "result": ...}``, for every other kind the text itself (message, thinking text, the start or handoff text of a
conversation). The archived transcript is read through ``transcripts.event_parts`` (a result Claude Code moved to a file comes
from the archived ``tool-results/`` folder). An event of the records producer (``db:`` source) shows its text in
``events_text``. ``None`` when the body cannot be read now.

``read_body(instance_root, source)`` is the older, source-only form: it reads nothing (``None``). A caller that has no event
can inject its own body reader as ``Ctx.body``; ``Ctx.event_body``, when set, is used first.

Paging
------
A page is cut by size, measured the way the MCP layer measures a result: the JSON-serialised length of what is returned
(escapes included), at most ``PAGE_CHARACTERS``. ``next_cursor`` is an opaque token holding the ``(ts, id)`` of the last
event the page accounted for, so a page never repeats or skips an event when events arrive between two calls.

Folds
-----
Folds are computed from the store around the page, never from the page alone, so they come out the same whichever page
an event falls on: an inbox item or an inbox tool call is shown inside the loop of its nudge even when the nudge is on
another page. A nudge's loop reaches at most ``SPAN`` after it.
"""
from __future__ import annotations

import base64
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
from typing import Callable
from zoneinfo import ZoneInfo

from qorqut_operations.contracts import DomainError

from qorqut.native_chat.store import sender_of

from . import store, transcripts

PAGE_CHARACTERS = 30_000        # the result bound of docs/TRACE.md section 5; the MCP layer cuts at 40,000
PAGE_RESERVE = 1100             # what a result carries besides its text: the other fields and the header
CHUNK = 300                     # events read from the store at a time
MAX_CHUNKS = 40                 # one page never reads more than this many chunks
SPAN = timedelta(hours=1)       # an inbox loop reaches at most this long after its nudge
HANDLED_WITHIN = timedelta(days=1)    # an inbox item is handled by a nudge within this of its arrival
TELEGRAM_WITHIN = timedelta(days=1)   # the two records of one Telegram message lie within this of each other
SLACK = timedelta(seconds=2)
TS_FORMAT = '%Y-%m-%dT%H:%M:%S.%fZ'
UTC = timezone.utc
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
INDENT = '    '
INLINE_LIMIT = 1000         # a one-line text longer than this goes under its line, so that a cut can name how to read the rest
KIND_ALIASES = {'inbox': ('nudge', 'inbox_event')}
OVERVIEW_CAPS = (40, 20, 10, 5)     # how many rows a list may have, tried in this order until the overview fits
HOUR_LIST_LIMIT = timedelta(hours=48)

COLUMNS = ('e.id, e.ts, e.ts_end, e.agent_id, e.actor, e.target, e.kind, e.summary, e.full, e.conversation_id, e.turn_id, '
           'e.refs_json, e.source, e.producer')


# ----- the store -------------------------------------------------------------------------------------------------------

def trace_path(instance_root) -> Path:
    return store.trace_path(instance_root)


def open_trace(instance_root) -> sqlite3.Connection:
    """A read-only connection to the Trace file (see the module docstring)."""
    try:
        connection = store.open_trace(instance_root, readonly=True)
        connection.execute('SELECT 1 FROM events LIMIT 1')
    except store.TraceUnavailable:
        raise DomainError('trace_unavailable', 'The Trace has not been built yet on this installation (or is being rebuilt); '
                                               'its indexing step builds it in slices, so try again later') from None
    except sqlite3.Error as error:
        raise DomainError('trace_unavailable', f'The Trace cannot be read now ({error})', retryable=True) from None
    connection.execute('PRAGMA query_only=1')
    return connection


def read_body(instance_root, source) -> str | None:
    """The source-only body reader: it reads nothing. Bodies are read by event (``read_event_body``)."""
    return None


TOOL_LIKE = ('tool_call', 'email_read', 'browser_action', 'agent_message_sent', 'signoff_raised')


def read_event_body(instance_root, event, trace=None) -> str | None:
    """The body of one event in the shape ``parts_of`` expects (see the module docstring)."""
    try:
        parsed = store.parse_source(event.source)
    except ValueError:
        return None
    if parsed[0] == 'db':
        if trace is None:
            return None
        row = trace.execute('SELECT text FROM events_text WHERE rowid = ?', (store.fts_rowid(event.id),)).fetchone()
        return row[0] if row and row[0] else None
    parts = transcripts.event_parts(instance_root, {'source': event.source, 'kind': event.kind, 'refs': event.refs},
                                    agent_id=event.agent_id)
    if event.kind in TOOL_LIKE:
        body = {}
        if 'input' in parts:
            try:
                body['input'] = json.loads(parts['input'])
            except ValueError:
                body['input'] = parts['input']
        if 'result' in parts:
            body['result'] = parts['result']
        return json.dumps(body, ensure_ascii=False) if body else None
    return parts.get('handoff') or parts.get('text')


@dataclass(frozen=True)
class Ctx:
    """What the page builders need besides the store: the owner's zone, a name for an agent id and the body readers.
    ``event_body(event, trace)`` (when set) reads the body of an event; ``body(source)`` is the source-only form. ``trace`` is the
    open read connection that ``event_body`` may read ``events_text`` from (``bound``). ``sender(event)`` (when set) is the agent
    an ``owner_message`` is really from (``message_sender``)."""
    zone: ZoneInfo
    names: Callable[[str], str]
    body: Callable[[str], 'str | None']
    event_body: 'Callable | None' = None
    trace: 'sqlite3.Connection | None' = None
    sender: Callable = lambda event: None

    def name(self, agent_id):
        return self.names(agent_id) or agent_id

    def bound(self, trace):
        return replace(self, trace=trace)


class Event:
    __slots__ = ('id', 'ts', 'ts_end', 'agent_id', 'actor', 'target', 'kind', 'summary', 'full', 'conversation_id', 'turn_id',
                 'refs', 'source', 'producer', 'at')

    def __init__(self, row):
        (self.id, self.ts, self.ts_end, self.agent_id, self.actor, self.target, self.kind, self.summary, self.full,
         self.conversation_id, self.turn_id, refs, self.source, self.producer) = row
        try:
            found = json.loads(refs) if refs else {}
        except ValueError:
            found = {}
        self.refs = found if isinstance(found, dict) else {}
        self.at = parse_ts(self.ts) or EPOCH       # a stored timestamp is always the one format; this only keeps a bad row from stopping a page

    @property
    def key(self):
        return (self.ts, self.id)

    @property
    def group(self):
        """Which stream of one agent's conversation the event belongs to."""
        return (self.agent_id, self.conversation_id)


def fetch(connection, sql, params=()):
    return [Event(row) for row in connection.execute(sql, params)]


# ----- time ------------------------------------------------------------------------------------------------------------

def parse_ts(text):
    """A stored timestamp (or any ISO form) as an aware UTC datetime; ``None`` when it is not one."""
    if not text:
        return None
    try:
        return datetime.strptime(text, TS_FORMAT).replace(tzinfo=UTC)
    except (TypeError, ValueError):
        pass
    try:
        value = datetime.fromisoformat(str(text).strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def utc_ts(value: datetime) -> str:
    return value.astimezone(UTC).strftime(TS_FORMAT)


WHEN_FORMS = 'an ISO date-time (2026-12-03T14:30:00+01:00 or ...Z), a date (2026-12-03) or a time (14:30 or 14:30:15)'


def parse_when(text, zone, now) -> datetime:
    """An argument time as an aware datetime. A form with no offset is read in ``zone``: a date is that day's start there,
    a bare time is that time today there (``now`` is an aware instant)."""
    value = (text or '').strip()
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            return datetime.combine(date.fromisoformat(value), time(0), tzinfo=zone)
        if re.fullmatch(r'\d{1,2}:\d{2}(:\d{2})?', value):
            return datetime.combine(now.astimezone(zone).date(), time.fromisoformat(value.zfill(8 if value.count(':') == 2 else 5)),
                                    tzinfo=zone)
        found = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise DomainError('validation_error', f'"{text}" is not a time: give {WHEN_FORMS}') from None
    return found.replace(tzinfo=zone) if found.tzinfo is None else found


def offset_text(moment: datetime) -> str:
    stamp = moment.strftime('%z')
    return f'{stamp[:3]}:{stamp[3:5]}' if stamp else '+00:00'


def stamp(moment: datetime) -> str:
    """``HH:MM:SS ±hh:mm``"""
    return f'{moment:%H:%M:%S} {offset_text(moment)}'


def clock(ts, zone) -> str:
    moment = parse_ts(ts)
    return stamp(moment.astimezone(zone)) if moment else str(ts)


def date_and_time(moment: datetime, zone) -> str:
    """``2026-12-03 14:30 +01:00``, for a period's ends."""
    local = moment.astimezone(zone)
    return f'{local:%Y-%m-%d %H:%M} {offset_text(local)}'


def duration(seconds) -> str:
    """0.6 -> '0.6 s', 23 -> '23 s', 125 -> '2 min 5 s', 3700 -> '1 h 1 min'."""
    seconds = max(seconds, 0)
    if seconds < 10:
        return f'{seconds:.1f} s'
    whole = int(round(seconds))
    if whole < 60:
        return f'{whole} s'
    minutes, whole = divmod(whole, 60)
    if minutes < 60:
        return f'{minutes} min {whole} s' if whole else f'{minutes} min'
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f'{hours} h {minutes} min' if minutes else f'{hours} h'
    days, hours = divmod(hours, 24)
    return f'{days} d {hours} h' if hours else f'{days} d'


# ----- size ------------------------------------------------------------------------------------------------------------

def cost(text: str) -> int:
    """The length of ``text`` as the MCP layer measures it: serialised as JSON, which spends two characters on a newline or
    a quotation mark and six on a character outside ASCII."""
    return len(json.dumps(text)) - 2


def fit(text: str, room: int, shape: Callable[[str], str] = lambda part: part) -> int:
    """How many leading characters of ``text`` cost at most ``room`` once shaped (indented, for example)."""
    if room <= 0:
        return 0
    if cost(shape(text)) <= room:
        return len(text)
    low, high = 0, min(len(text), room)
    while low < high:
        middle = (low + high + 1) // 2
        if cost(shape(text[:middle])) <= room:
            low = middle
        else:
            high = middle - 1
    return low


def indent(text: str, by=INDENT) -> str:
    return '\n'.join(by + line if line else line for line in text.split('\n'))


# ----- cursors ---------------------------------------------------------------------------------------------------------

def encode_cursor(tag, ts, identity) -> str:
    return base64.urlsafe_b64encode(json.dumps([tag, ts, identity], separators=(',', ':')).encode()).decode().rstrip('=')


def decode_cursor(token, tag):
    """``(ts, id)`` of a cursor this tool family made for ``tag`` (``r`` for a read, ``s`` for a search)."""
    try:
        found = json.loads(base64.urlsafe_b64decode(token + '=' * (-len(token) % 4)))
        if (isinstance(found, list) and len(found) == 3 and found[0] == tag and isinstance(found[1], str)
                and isinstance(found[2], str) and parse_ts(found[1]) is not None):
            return found[1], found[2]
    except (ValueError, TypeError):
        pass
    raise DomainError('validation_error', 'The cursor is not one this tool returned: use next_cursor of the same tool, unchanged')


# ----- what a request selects ------------------------------------------------------------------------------------------

def kinds_of(values):
    """The stored kinds a ``kinds`` argument names: ``inbox`` stands for ``nudge`` and ``inbox_event``."""
    found = []
    for value in values or ():
        for kind in KIND_ALIASES.get(value, (value,)):
            if kind not in found:
                found.append(kind)
    return tuple(found) or None


@dataclass(frozen=True)
class Query:
    """A period (``lo`` inclusive, ``hi`` exclusive, UTC timestamps; either may be ``None``), an optional agent id (an event
    belongs to every agent in ``event_agents``) and optional kinds."""
    lo: str | None = None
    hi: str | None = None
    agent_id: str | None = None
    kinds: tuple | None = None

    def clause(self, alias='e'):
        where, params = [], []
        if self.lo is not None:
            where.append(f'{alias}.ts >= ?')
            params.append(self.lo)
        if self.hi is not None:
            where.append(f'{alias}.ts < ?')
            params.append(self.hi)
        if self.agent_id is not None:
            where.append(f'EXISTS (SELECT 1 FROM event_agents a WHERE a.event_id = {alias}.id AND a.agent_id = ?)')
            params.append(self.agent_id)
        if self.kinds:
            where.append(f'{alias}.kind IN ({",".join("?" * len(self.kinds))})')
            params.extend(self.kinds)
        return (' AND '.join(where) or '1'), params

    def inside(self, ts) -> bool:
        return (self.lo is None or ts >= self.lo) and (self.hi is None or ts < self.hi)


def marks(values) -> str:
    return ','.join('?' * len(values))


# ----- small readers of an event ---------------------------------------------------------------------------------------

def tool_name(event) -> str:
    """The tool of a tool call without its ``mcp__<server>__`` prefix."""
    name = str(event.refs.get('tool') or event.refs.get('tool_name') or event.refs.get('name') or '')
    return re.sub(r'^mcp__.+?__', '', name)


def inbox_tool(event) -> bool:
    return event.kind == 'tool_call' and tool_name(event).startswith('inbox_')


def telegram_id(event):
    found = event.refs.get('telegram_message_id')
    return None if found in (None, '') else str(found)


def who(value, ctx) -> str:
    """``agent:<id>`` as the agent's name; the other forms as they are."""
    if value and value.startswith('agent:'):
        return ctx.name(value[6:])
    return value or ''


def message_sender(connection, event) -> 'str | None':
    """The agent an ``owner_message`` is really from; ``None`` for the owner. A session's transcript records what its manager
    sends it as its user's words, and so does the event. ``connection`` is the service's store."""
    if event.kind != 'owner_message' or not event.agent_id:
        return None
    return sender_of(connection, event.agent_id, event.refs.get('native_input_id'),
                     event.refs.get('client_id') or event.refs.get('record_uuid'))


def actor(event, ctx) -> str:
    """The name of who an event is from."""
    sender = ctx.sender(event)
    return ctx.name(sender) if sender else who(event.actor, ctx)


def failed(event) -> bool:
    status = event.refs.get('status')
    return bool(event.refs.get('is_error')) or (isinstance(status, str) and status.lower() in ('error', 'failed'))


def parse_body(body):
    """A body that is a JSON object with an input or a result, else ``None``."""
    if body and body[:1] == '{':
        try:
            found = json.loads(body)
        except ValueError:
            return None
        if isinstance(found, dict) and ('input' in found or 'result' in found):
            return found
    return None


def input_text(value) -> str:
    if value is None:
        return ''
    return value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)


def result_text(value) -> str:
    """A tool result as text: a string stays (JSON in it is laid out), content blocks are joined, other JSON is laid out."""
    if value is None:
        return ''
    if isinstance(value, str):
        if value[:1] in ('{', '['):
            try:
                return json.dumps(json.loads(value), indent=2, ensure_ascii=False)
            except ValueError:
                return value
        return value
    if isinstance(value, list) and value and all(isinstance(block, dict) and 'text' in block for block in value):
        return '\n'.join(result_text(block.get('text')) for block in value)
    return json.dumps(value, indent=2, ensure_ascii=False)


def message_words(value):
    """The words inside the input of a sent message, or ``None``."""
    if isinstance(value, dict):
        for key in ('message', 'text', 'body', 'content'):
            found = value.get(key)
            if isinstance(found, str) and found.strip():
                return found
    return None


def parts_of(event, body) -> dict:
    """The named parts of an event's body, in the order they are shown: ``input`` and ``result`` for a tool call, ``text`` for
    the rest (and for the words of a sent message); ``handoff`` also names the text of a conversation's start."""
    if body is None:
        return {}
    found = parse_body(body)
    parts = {}
    if found is None:
        parts['text'] = body
    else:
        words = message_words(found.get('input')) if event.kind == 'agent_message_sent' else None
        if words is not None:
            parts['text'] = words
        if found.get('input') is not None:
            parts['input'] = input_text(found['input'])
        if found.get('result') is not None:
            parts['result'] = result_text(found['result'])
    if event.kind in ('session_start', 'handoff_request') and 'text' in parts:
        parts['handoff'] = parts['text']
    return parts


def assembled(parts) -> str:
    """What ``trace_open`` shows without a ``part`` and what an expanded line carries: the words when there are some, else the
    input and the result, each under its name."""
    if 'text' in parts:
        return parts['text']
    shown = [(name, parts[name]) for name in ('input', 'result') if name in parts]
    return '\n\n'.join(f'{name}:\n{text}' for name, text in shown)


def read_parts(event, ctx):
    try:
        body = ctx.event_body(event, ctx.trace) if ctx.event_body is not None else ctx.body(event.source)
        return parts_of(event, body)
    except (OSError, ValueError, DomainError, sqlite3.Error):
        return {}


# ----- folds -----------------------------------------------------------------------------------------------------------

@dataclass
class Row:
    """What one line of a page stands for: an event, an inbox loop or a Telegram message with its in-session copy."""
    kind: str                  # 'event' | 'loop' | 'telegram'
    lead: Event
    members: list
    extra: dict


class Folds:
    def __init__(self):
        self.rows = {}         # lead event id -> Row
        self.consumed = set()  # ids of events that appear inside another row
        self.cards = {}        # signoff id -> its signoff_raised event

    def row(self, event):
        """``None`` when the event appears inside another row, else its row."""
        if event.id in self.consumed:
            return None
        return self.rows.get(event.id) or Row('event', event, [], {})


def build_folds(connection, query, chunk) -> Folds:
    folds = Folds()
    if chunk:
        first, last = chunk[0].at, chunk[-1].at
        inbox_folds(connection, query, chunk, first, last, folds)
        telegram_folds(connection, query, chunk, first, last, folds)
        card_links(connection, chunk, folds)
    return folds


def inbox_folds(connection, query, chunk, first, last, folds):
    """An inbox loop is a nudge, the agent's ``inbox_*`` calls after it in the same turn (and the same conversation) and the
    inbox events it handled. An item belongs to the latest nudge of its agent that came before it was acknowledged (within
    ``SPAN``), else to the nudge that has its attempt id, else to the latest nudge that lists it."""
    relevant = [event for event in chunk if event.kind in ('nudge', 'inbox_event') or inbox_tool(event)]
    agents = sorted({event.agent_id for event in relevant if event.agent_id})
    if not agents:
        return
    lo, hi = utc_ts(first - HANDLED_WITHIN - SPAN), utc_ts(last + HANDLED_WITHIN + SPAN)
    where, params = query.clause()
    nudges = fetch(connection, f"SELECT {COLUMNS} FROM events e WHERE e.kind='nudge' AND e.agent_id IN ({marks(agents)}) "
                               f'AND e.ts >= ? AND e.ts <= ? AND {where} ORDER BY e.ts, e.id', [*agents, lo, hi, *params])
    if not nudges:
        return
    items = fetch(connection, f"SELECT {COLUMNS} FROM events e WHERE e.kind='inbox_event' AND e.agent_id IN ({marks(agents)}) "
                              'AND e.ts >= ? AND e.ts <= ? ORDER BY e.ts, e.id', [*agents, lo, hi])
    by_agent, by_group, attempts, listed = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for nudge in nudges:
        by_agent[nudge.agent_id].append(nudge)
        by_group[nudge.group].append(nudge)
        if nudge.refs.get('nudge_attempt_id'):
            attempts[(nudge.agent_id, str(nudge.refs['nudge_attempt_id']))].append(nudge)
        for item_id in nudge.refs.get('inbox_event_ids') or ():
            listed[(nudge.agent_id, str(item_id))].append(nudge)
    starts = {agent: [nudge.at for nudge in found] for agent, found in by_agent.items()}

    def candidate(nudge, item):
        # the same window whichever chunk the item is read in: a nudge handles an item that arrived at most HANDLED_WITHIN
        # before it, or during its own loop
        return -SPAN <= nudge.at - item.at <= HANDLED_WITHIN

    def owner_of_item(item):
        acknowledged = parse_ts(item.refs.get('acknowledged_at'))
        if acknowledged is not None:
            index = bisect_right(starts.get(item.agent_id, []), acknowledged) - 1
            if index >= 0:
                nudge = by_agent[item.agent_id][index]
                if acknowledged - nudge.at <= SPAN + SLACK and candidate(nudge, item):
                    return nudge
        for pool in (attempts.get((item.agent_id, str(item.refs.get('nudge_attempt_id') or ''))),
                     listed.get((item.agent_id, item.id)), listed.get((item.agent_id, str(item.refs.get('inbox_event_id') or ''))),
                     listed.get((item.agent_id, item.source.rsplit('#', 1)[-1]))):
            found = [nudge for nudge in pool or () if candidate(nudge, item)]
            if found:
                return found[-1]
        return None

    def owner_of_tool(tool):
        found = by_group.get(tool.group, [])
        index = bisect_right([nudge.key for nudge in found], tool.key) - 1
        if index < 0:
            return None
        nudge = found[index]
        if tool.at - nudge.at > SPAN or (nudge.turn_id is not None and tool.turn_id != nudge.turn_id):
            return None
        return nudge

    members = defaultdict(lambda: {'tools': [], 'items': []})
    for item in items:
        owner = owner_of_item(item)
        if owner is not None:
            members[owner.id]['items'].append(item)
    for event in chunk:
        if event.kind == 'inbox_event':
            owner = owner_of_item(event)
            if owner is not None:
                folds.consumed.add(event.id)
        elif inbox_tool(event):
            owner = owner_of_tool(event)
            if owner is not None:
                folds.consumed.add(event.id)
    for event in chunk:
        if event.kind != 'nudge' or event.agent_id is None:
            continue
        found = by_group.get(event.group, [])
        index = next((i for i, nudge in enumerate(found) if nudge.id == event.id), None)
        if index is None:
            continue
        after = found[index + 1] if index + 1 < len(found) else None      # the next nudge of the conversation ends this loop
        until = min(event.at + SPAN, after.at) if after else event.at + SPAN
        sql = (f'SELECT {COLUMNS} FROM events e WHERE e.kind = \'tool_call\' AND e.agent_id = ? AND e.conversation_id IS ? '
               'AND e.ts >= ? AND e.ts <= ? ORDER BY e.ts, e.id')
        tools = [tool for tool in fetch(connection, sql, (event.agent_id, event.conversation_id, event.ts, utc_ts(until)))
                 if inbox_tool(tool) and tool.key >= event.key and (after is None or tool.key < after.key)
                 and tool.at - event.at <= SPAN and (event.turn_id is None or tool.turn_id == event.turn_id)]
        mine = members[event.id]['items']
        if tools or mine:
            folds.rows[event.id] = Row('loop', event, sorted([*tools, *mine], key=lambda e: e.key),
                                       {'tools': tools, 'items': mine})
            folds.consumed.update(e.id for e in tools)
            folds.consumed.update(e.id for e in mine)


def telegram_folds(connection, query, chunk, first, last, folds):
    """An owner Telegram message and the copy in the agent's session (an ``owner_message`` with the same
    ``refs.telegram_message_id``) are one row, at the time the message arrived."""
    wanted = {telegram_id(event) for event in chunk if event.kind in ('telegram_in', 'owner_message')} - {None}
    if not wanted:
        return
    lo, hi = utc_ts(first - TELEGRAM_WITHIN), utc_ts(last + TELEGRAM_WITHIN)
    ids = sorted(wanted)
    where, params = query.clause()
    key = "CAST(json_extract(e.refs_json,'$.telegram_message_id') AS TEXT)"
    leads = fetch(connection, f"SELECT {COLUMNS} FROM events e WHERE e.kind='telegram_in' AND {key} IN ({marks(ids)}) "
                              f'AND e.ts >= ? AND e.ts <= ? AND {where} ORDER BY e.ts, e.id', [*ids, lo, hi, *params])
    copies = fetch(connection, f"SELECT {COLUMNS} FROM events e WHERE e.kind='owner_message' AND {key} IN ({marks(ids)}) "
                               'AND e.ts >= ? AND e.ts <= ? ORDER BY e.ts, e.id', [*ids, lo, hi])
    copy_of = {}
    for copy in copies:
        copy_of.setdefault(telegram_id(copy), copy)
    for lead in leads:
        copy = copy_of.get(telegram_id(lead))
        if copy is not None and lead.id not in folds.rows:
            folds.rows[lead.id] = Row('telegram', lead, [copy], {'copy': copy})
            folds.consumed.add(copy.id)


def card_links(connection, chunk, folds):
    """The ``signoff_raised`` event of each card a ``signoff_answered`` in the chunk answers, wherever it lies in time."""
    ids = sorted({str(event.refs['signoff_id']) for event in chunk if event.kind == 'signoff_answered' and event.refs.get('signoff_id')})
    if not ids:
        return
    key = "CAST(json_extract(e.refs_json,'$.signoff_id') AS TEXT)"
    for raised in fetch(connection, f"SELECT {COLUMNS} FROM events e WHERE e.kind='signoff_raised' AND {key} IN ({marks(ids)}) "
                                    'ORDER BY e.ts, e.id', ids):
        folds.cards.setdefault(str(raised.refs.get('signoff_id')), raised)


# ----- one row as text -------------------------------------------------------------------------------------------------

_TITLE_FROM_SUMMARY = (re.compile(r'^(?:answered|approved|rejected)[a-z]*: (.*?)(?: → .*)?$', re.S),
                       re.compile(r'^(?:respond|approve|reject)[a-z]*: (.*?)(?: → .*)?$', re.S))


def card_title(event, raised):
    for source in (event.refs.get('signoff_title'), raised.refs.get('signoff_title') if raised else None):
        if isinstance(source, str) and source.strip():
            return source.strip()
    for pattern in _TITLE_FROM_SUMMARY:
        found = pattern.match(event.summary or '')
        if found and found.group(1).strip():
            return found.group(1).strip()
    return (raised.summary or '').strip() if raised else ''


@dataclass
class Rendered:
    """One row ready to be placed: the line(s) that start it, and the body that follows them indented (cut if it must be)."""
    head: str
    body: str | None
    event_id: str | None      # the event a cut body is opened with (``None`` when the body is not one event's)
    count: int                # events the row accounts for
    at: datetime


def head_line(event, ctx, kind=None):
    names = [actor(event, ctx)]
    if event.target:
        names.append(who(event.target, ctx))
    return f'{clock(event.ts, ctx.zone)}  {" → ".join(names)}  {kind or event.kind}'


def wants_body(event, expand) -> bool:
    return bool(event.full) or 'all' in expand or event.kind in expand


def card_suffix(event, ctx, folds, query) -> str:
    """For a ``signoff_answered``: which card it answers (its title), and the event that raised it when that lies in the period."""
    if folds is None or event.kind != 'signoff_answered' or not event.refs.get('signoff_id'):
        return ''
    raised = folds.cards.get(str(event.refs['signoff_id']))
    title = card_title(event, raised)
    if raised is not None and query is not None and query.inside(raised.ts):
        return f' · answers card "{title}" raised {clock(raised.ts, ctx.zone)[:8]} [{raised.id}]' if title else \
            f' · answers the card raised {clock(raised.ts, ctx.zone)[:8]} [{raised.id}]'
    if title:
        return f' · answers card "{title}" (signoff {event.refs["signoff_id"]})'
    return f' · answers card {event.refs["signoff_id"]}'


def render_event(event, ctx, expand, folds=None, query=None) -> Rendered:
    """The line of one event: its summary, or its whole text when it is shown in full, with the body of an expanded kind
    under it."""
    suffix = card_suffix(event, ctx, folds, query)
    head = head_line(event, ctx)
    if not wants_body(event, expand):
        return Rendered(f'{head}  {event.summary}{suffix}  [{event.id}]', None, None, 1, event.at)
    parts = read_parts(event, ctx)
    text = assembled(parts)
    if not text:
        note = '(no text kept)' if parts else '(body not available)'
        return Rendered(f'{head}  {event.summary}{suffix}  {note}  [{event.id}]', None, None, 1, event.at)
    if event.full:
        if '\n' not in text and len(text) <= INLINE_LIMIT:
            return Rendered(f'{head}  {text}{suffix}  [{event.id}]', None, None, 1, event.at)
        return Rendered(f'{head}{suffix}  [{event.id}]', text, event.id, 1, event.at)
    return Rendered(f'{head}  {event.summary}{suffix}  [{event.id}]', text, event.id, 1, event.at)


def loop_summary(row) -> str:
    """``inbox · 6 items (3 task updates, 2 answers, 1 message) · cleared in 23 s``"""
    nudge, tools, items = row.lead, row.extra['tools'], row.extra['items']
    kinds = defaultdict(int)
    for item in items:
        kinds[inbox_type(item)] += 1
    count = len(items) or len(nudge.refs.get('inbox_event_ids') or ())
    text = f'inbox · {plural(count, "item")}'
    if kinds:
        text += ' (' + ', '.join(plural(number, label) for label, number in sorted(kinds.items(), key=lambda pair: (-pair[1], pair[0]))) + ')'
    cleared = None
    for tool in tools:
        if tool_name(tool) == 'inbox_acknowledge':
            end = parse_ts(tool.ts_end) or tool.at
            cleared = end if cleared is None or end > cleared else cleared
    for item in items:
        acknowledged = parse_ts(item.refs.get('acknowledged_at'))
        if acknowledged and (cleared is None or acknowledged > cleared):
            cleared = acknowledged
    if cleared is not None:
        return text + f' · cleared in {duration((cleared - nudge.at).total_seconds())}'
    return text + ' · not acknowledged'


def plural(number, word) -> str:
    if number == 1:
        return f'{number} {word}'
    if word.endswith('y') and word[-2:-1] not in 'aeiou':
        return f'{number} {word[:-1]}ies'
    return f'{number} {word}s'


def inbox_type(item) -> str:
    refs = item.refs
    kind = str(refs.get('event_type') or refs.get('inbox_kind') or refs.get('kind') or '').lower()
    source = str(refs.get('source_type') or '').lower()
    if 'response_submitted' in kind or 'answer' in kind:
        return 'answer'
    if 'message' in kind or source in ('agent_messages', 'threads'):
        return 'message'
    if source == 'tasks' or 'task' in kind or 'plan_step' in kind:
        return 'task update'
    if source == 'signoffs' or 'signoff' in kind or 'action_outcome' in kind:
        return 'signoff update'
    if 'reminder' in kind or 'reminder' in source or 'attention' in source:
        return 'reminder'
    return kind.replace('_', ' ') or source.replace('_', ' ') or 'event'


def render_row(row, ctx, expand, folds, query) -> Rendered:
    if row.kind == 'loop':
        nudge = row.lead
        head = f'{head_line(nudge, ctx, "inbox")}  {loop_summary(row)}  [{nudge.id}]'
        body = None
        if 'inbox' in expand or 'all' in expand:
            lines = [render_event(member, ctx, expand if member.kind != 'nudge' else frozenset()) for member in [nudge, *row.members]]
            body = '\n'.join(line.head if line.body is None else f'{line.head}\n{indent(line.body)}' for line in lines)
        return Rendered(head, body, None, 1 + len(row.members), nudge.at)
    if row.kind == 'telegram':
        lead, copy = row.lead, row.extra['copy']
        parts = read_parts(lead, ctx) or read_parts(copy, ctx)
        text = assembled(parts) or lead.summary
        stamp_copy = clock(copy.ts, ctx.zone)[:8]
        target = lead.target or copy.target or (f'agent:{copy.agent_id}' if copy.agent_id else None)
        names = ' → '.join(name for name in (who(lead.actor, ctx), who(target, ctx)) if name)
        head = f'{clock(lead.ts, ctx.zone)}  {names}  telegram_in  (in the session {stamp_copy})'
        ids = f'[{lead.id}] [{copy.id}]'
        if '\n' not in text and len(text) <= INLINE_LIMIT:
            return Rendered(f'{head}  {text}  {ids}', None, None, 2, lead.at)
        return Rendered(f'{head}  {ids}', text, lead.id, 2, lead.at)
    return render_event(row.lead, ctx, expand, folds, query)


def compose(rendered: Rendered, body=None) -> str:
    body = rendered.body if body is None else body
    return rendered.head if not body else f'{rendered.head}\n{indent(body)}'


def cut_notice(rendered, kept, total) -> str:
    more = total - kept
    if rendered.event_id:
        return f'[cut here: {more} more characters. Read the rest with trace_open event_id {rendered.event_id} cursor {kept}]'
    return f'[cut here: {more} more characters. Narrow the period or the kinds to read the rest]'


def day_heading(moment, ctx) -> str:
    local = moment.astimezone(ctx.zone)
    return f'## {local:%A %Y-%m-%d} ({ctx.zone.key})'


# ----- trace_read ------------------------------------------------------------------------------------------------------

def read_page(connection, query, ctx, *, cursor=None, expand=(), budget=PAGE_CHARACTERS - PAGE_RESERVE) -> dict:
    """One page of events in time order, folded, with ``next_cursor`` while more remain."""
    expand = frozenset(str(item).lower() for item in expand)
    position = decode_cursor(cursor, 'r') if cursor else None
    blocks, used, events, last_day, accounted = [], 0, 0, None, position
    more = False
    for _ in range(MAX_CHUNKS):
        where, params = query.clause()
        after = ''
        if accounted is not None:
            after = ' AND (e.ts > ? OR (e.ts = ? AND e.id > ?))'
            params = [*params, accounted[0], accounted[0], accounted[1]]
        chunk = fetch(connection, f'SELECT {COLUMNS} FROM events e WHERE {where}{after} ORDER BY e.ts, e.id LIMIT ?',
                      [*params, CHUNK + 1])
        more = len(chunk) > CHUNK
        chunk = chunk[:CHUNK]
        if not chunk:
            more = False
            break
        folds = build_folds(connection, query, chunk)
        full = False
        for event in chunk:
            row = folds.row(event)
            if row is None:
                accounted = event.key
                continue
            rendered = render_row(row, ctx, expand, folds, query)
            day = rendered.at.astimezone(ctx.zone).date()
            heading = day_heading(rendered.at, ctx) if day != last_day else None
            text = compose(rendered)
            block = f'{heading}\n{text}' if heading else text
            room = budget - used - (2 if blocks else 0)
            if cost(block) > room:
                if blocks:
                    full = True
                    break
                # The first row alone is larger than a page: its start, and how to read the rest.
                text = cut_row(rendered, heading, room)
                block = f'{heading}\n{text}' if heading else text
            blocks.append(block)
            used += cost(block) + (2 if len(blocks) > 1 else 0)
            events += rendered.count
            last_day = day
            accounted = event.key
        if full:
            more = True
            break
        if not more:
            break
        accounted = chunk[-1].key
    else:
        more = True
    result = {'events': events, 'report': '\n'.join(blocks) if blocks else 'No events in this period for these filters.'}
    if more and accounted is not None:
        result['next_cursor'] = encode_cursor('r', *accounted)
    return result


def cut_row(rendered, heading, room) -> str:
    """The first row of a page when it is larger than the page: its head, and as much of the body as fits, then the notice."""
    reserve = cost(rendered.head) + (cost(heading) + 2 if heading else 0) + 200
    body = rendered.body or ''
    if not body:
        return rendered.head[:max(fit(rendered.head, room - 120), 0)] + ' [cut]'
    kept = fit(body, room - reserve, indent)
    notice = cut_notice(rendered, kept, len(body))
    return f'{rendered.head}\n{indent(body[:kept])}\n{INDENT}{notice}'


# ----- trace_open ------------------------------------------------------------------------------------------------------

def event_view(event, ctx) -> dict:
    return {'id': event.id, 'time': clock(event.ts, ctx.zone), 'actor': actor(event, ctx), 'target': who(event.target, ctx) or None,
            'kind': event.kind, 'summary': event.summary, 'shown_in_full_by_default': bool(event.full),
            'ended': clock(event.ts_end, ctx.zone) if event.ts_end else None, 'conversation': event.conversation_id,
            'turn': event.turn_id, 'refs': event.refs, 'source': event.source}


def open_event(connection, ctx, event_id, *, part=None, cursor=None, budget=PAGE_CHARACTERS - PAGE_RESERVE) -> dict:
    """One event with its body, paged by character offset (``cursor`` is the offset to start at)."""
    found = fetch(connection, f'SELECT {COLUMNS} FROM events e WHERE e.id = ?', (event_id,))
    if not found:
        raise DomainError('not_found', 'No Trace event has this id: use an id from the [brackets] of trace_read or trace_search')
    event = found[0]
    view = event_view(event, ctx)
    parts = read_parts(event, ctx)
    names = [name for name in ('input', 'result', 'text', 'handoff') if name in parts]
    if part is not None and part not in parts:
        available = ', '.join(names) or 'none: the body cannot be read now'
        raise DomainError('validation_error', f'This {event.kind} event has no part "{part}"; its parts are: {available}')
    text = parts[part] if part else assembled(parts)
    view = {k: v for k, v in view.items() if v is not None}
    start = int(cursor or 0)
    if start > len(text):
        raise DomainError('validation_error', 'The cursor is beyond the end of this body')
    result = {'event': view, 'parts': names, 'characters': len(text)}
    if not parts:
        result['text'] = ''
        result['note'] = 'The body of this event cannot be read now; the summary is all that is kept in the index.'
        return result
    room = budget - len(json.dumps(result, separators=(',', ':'))) - 250
    kept = fit(text[start:], room)
    result['from_character'], result['to_character'] = start, start + kept
    result['text'] = text[start:start + kept]
    if part:
        result['part'] = part
    if start + kept < len(text):
        result['next_cursor'] = str(start + kept)
    return result


# ----- trace_search ----------------------------------------------------------------------------------------------------

def search_words(text):
    """``(words, phrase)``: the words an event must all contain; ``phrase`` when the text was quoted as one."""
    quoted = re.fullmatch(r'\s*"(.+)"\s*', text, re.S)
    words = re.findall(r'\w+', text.lower())
    return words, bool(quoted and len(words) > 1)


def fts_expression(words, phrase):
    quoted = [f'"{word}"' for word in words]
    return '"' + ' '.join(words) + '"' if phrase else ' '.join(quoted)


def like_pattern(word):
    return '%' + word.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


def excerpt_of(text, words, width=60):
    low = text.lower()
    at = min((i for i in (low.find(word) for word in words) if i >= 0), default=0)
    start = max(at - width, 0)
    return ('...' if start else '') + text[start:at + width * 2].strip().replace('\n', ' ') + ('...' if at + width * 2 < len(text) else '')


def search_page(connection, query, text, ctx, *, cursor=None, budget=PAGE_CHARACTERS - PAGE_RESERVE) -> dict:
    """Events matching ``text`` (every word, whole words; a phrase when the text is in double quotes), newest first, paged.
    ``events_text`` is searched with FTS5; where it cannot be (no FTS5, no words in the text) the summary is searched with LIKE."""
    words, phrase = search_words(text)
    position = decode_cursor(cursor, 's') if cursor else None
    where, params = query.clause()
    after, after_params = '', []
    if position is not None:
        after = ' AND (e.ts < ? OR (e.ts = ? AND e.id < ?))'
        after_params = [position[0], position[0], position[1]]
    rows, method = None, 'summary'
    if words:
        try:
            rows = connection.execute(
                f"SELECT {COLUMNS}, snippet(events_text, 1, '**', '**', '...', 24) FROM events_text JOIN events e ON e.id = events_text.id "
                f'WHERE events_text MATCH ? AND {where}{after} ORDER BY e.ts DESC, e.id DESC LIMIT 400',
                [fts_expression(words, phrase), *params, *after_params]).fetchall()
            method = 'text'
        except sqlite3.OperationalError:
            rows = None
    if rows is None:
        needles = [' '.join(words)] if phrase else (words or [text.strip().lower()])
        like = ' AND '.join("lower(e.summary) LIKE ? ESCAPE '\\'" for _ in needles)
        rows = connection.execute(f'SELECT {COLUMNS}, e.summary FROM events e WHERE {like} AND {where}{after} '
                                  'ORDER BY e.ts DESC, e.id DESC LIMIT 400',
                                  [*(like_pattern(needle) for needle in needles), *params, *after_params]).fetchall()
    blocks, used, last_day, accounted, matches = [], 0, None, position, 0
    more = len(rows) == 400
    for row in rows:
        event = Event(row[:-1])
        excerpt = row[-1] if method == 'text' else excerpt_of(event.summary, words or [text.strip().lower()])
        excerpt = re.sub(r'\s+', ' ', excerpt or '').strip()
        line = f'{head_line(event, ctx)}  {event.summary}  [{event.id}]'
        if excerpt and excerpt.replace('**', '') != event.summary:
            line += f'\n{INDENT}{excerpt}'
        day = event.at.astimezone(ctx.zone).date()
        block = f'{day_heading(event.at, ctx)}\n{line}' if day != last_day else line
        if cost(block) > budget - used - (2 if blocks else 0):
            if blocks:
                more = True
                break
            block = block[:fit(block, budget - 100)] + ' [cut]'
        blocks.append(block)
        used += cost(block) + (2 if len(blocks) > 1 else 0)
        last_day, accounted = day, event.key
        matches += 1
    result = {'matches': matches,
              'search': 'events text (FTS5)' if method == 'text' else 'summary lines (LIKE)',
              'report': '\n'.join(blocks) if blocks else 'No events match.'}
    if more and accounted is not None:
        result['next_cursor'] = encode_cursor('s', *accounted)
    return result


# ----- trace_overview --------------------------------------------------------------------------------------------------

def failed_sql(alias='e'):
    return (f"({alias}.kind = 'tool_call' AND (json_extract({alias}.refs_json,'$.is_error') IN (1,'true') OR "
            f"json_extract({alias}.refs_json,'$.status') IN ('error','failed')))")


def overview(connection, query, ctx, *, label='all agents', budget=PAGE_CHARACTERS - PAGE_RESERVE) -> dict:
    """The period in numbers. Lists are capped (and the report says so) until the whole report fits one page, whatever the
    period and the number of agents."""
    where, params = query.clause()
    rows = connection.execute(f"SELECT COALESCE(e.agent_id, ''), e.kind, COUNT(*) FROM events e WHERE {where} GROUP BY 1, 2", params).fetchall()
    per_agent, per_kind, total = defaultdict(lambda: defaultdict(int)), defaultdict(int), 0
    for agent, kind, number in rows:
        per_agent[agent][kind] += number
        per_kind[kind] += number
        total += number
    minutes = connection.execute(f'SELECT substr(e.ts, 1, 16), COUNT(*) FROM events e WHERE {where} GROUP BY 1', params).fetchall()
    per_hour, per_day, hour_of_day = defaultdict(int), defaultdict(int), defaultdict(int)
    for minute, number in minutes:
        moment = parse_ts(minute + ':00.000000Z')
        if moment is None:
            continue
        local = moment.astimezone(ctx.zone)
        per_hour[local.replace(minute=0, second=0, microsecond=0)] += number
        per_day[local.date()] += number
        hour_of_day[local.hour] += number
    broken = failed_sql()
    tool_totals = {tool: (calls, errors) for tool, calls, errors in connection.execute(
        f"SELECT json_extract(e.refs_json,'$.tool'), COUNT(*), SUM({broken}) FROM events e WHERE e.kind = 'tool_call' AND {where} "
        f'GROUP BY 1 HAVING SUM({broken}) > 0', params).fetchall()}
    failures = connection.execute(
        "SELECT json_extract(e.refs_json,'$.tool'), COALESCE(json_extract(e.refs_json,'$.error_code'), json_extract(e.refs_json,'$.status'), ''), "
        f'COUNT(*) FROM events e WHERE {broken} AND {where} GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2', params).fetchall()
    starts = defaultdict(lambda: defaultdict(int))
    for agent, kind, number in connection.execute(
            f"SELECT COALESCE(e.agent_id, ''), e.kind, COUNT(*) FROM events e WHERE e.kind IN ('session_start', 'process_start', "
            f"'bootstrap_recovery', 'compaction') AND {where} GROUP BY 1, 2", params):
        starts[agent][kind] += number
    conversations = connection.execute(f'SELECT COUNT(DISTINCT e.conversation_id) FROM events e WHERE {where}', params).fetchone()[0]
    data = {'total': total, 'per_agent': per_agent, 'per_kind': per_kind, 'per_hour': per_hour, 'per_day': per_day,
            'hour_of_day': hour_of_day, 'tool_totals': tool_totals, 'failures': failures, 'starts': starts,
            'conversations': conversations}
    span = parse_ts(query.hi) - parse_ts(query.lo) if query.lo and query.hi else None
    for cap in OVERVIEW_CAPS:
        capped = []
        text = overview_text(query, ctx, label, data, cap, span, capped)
        if cost(text) <= budget:
            break
    else:
        text = text[:fit(text, budget - 120)] + '\n[cut: narrow the period or name an agent]'
        capped.append('the report itself')
    return {'events': total, 'report': text, 'capped': capped} if capped else {'events': total, 'report': text}


def agent_label(agent, ctx):
    return ctx.name(agent) if agent else '(owner-only records)'


def listed(items, cap, noun, capped):
    """The first ``cap`` of ``items``; says so in ``capped`` when there were more."""
    if len(items) > cap:
        capped.append(f'{noun}: {cap} of {len(items)}')
    return items[:cap]


def overview_text(query, ctx, label, data, cap, span, capped) -> str:
    out = [f'Trace overview · {date_and_time(parse_ts(query.lo), ctx.zone)} to {date_and_time(parse_ts(query.hi), ctx.zone)} '
           f'({ctx.zone.key}) · {label}',
           f'{data["total"]:,} events · {len(data["per_agent"])} agents with events · {data["conversations"]} conversations seen']
    if not data['total']:
        return '\n'.join(out + ['No events in this period.'])
    out += ['', 'Events per agent']
    agents = sorted(data['per_agent'].items(), key=lambda pair: (-sum(pair[1].values()), pair[0]))
    for agent, kinds in listed(agents, cap, 'agents', capped):
        top = ', '.join(f'{kind} {number:,}' for kind, number in sorted(kinds.items(), key=lambda pair: (-pair[1], pair[0]))[:5])
        out.append(f'  {agent_label(agent, ctx)}: {sum(kinds.values()):,} · {top}')
    out += ['', 'Events per kind']
    for kind, number in listed(sorted(data['per_kind'].items(), key=lambda pair: (-pair[1], pair[0])), cap + 20, 'kinds', capped):
        out.append(f'  {kind}: {number:,}')
    if span is not None and span <= HOUR_LIST_LIMIT:
        out += ['', 'Events per hour']
        for hour, number in listed(sorted(data['per_hour'].items()), 49, 'hours', capped):
            out.append(f'  {hour:%Y-%m-%d %H:%M} {offset_text(hour)}: {number:,}')
    else:
        out += ['', 'Events per day (a period over 48 hours is not listed hour by hour)']
        for day, number in listed(sorted(data['per_day'].items()), cap + 20, 'days', capped):
            out.append(f'  {day:%Y-%m-%d}: {number:,}')
        out += ['', 'Events per hour of the day, all days together']
        for hour in sorted(data['hour_of_day']):
            out.append(f'  {hour:02d}:00: {data["hour_of_day"][hour]:,}')
    out += ['', 'Busiest hours']
    for hour, number in sorted(data['per_hour'].items(), key=lambda pair: (-pair[1], pair[0]))[:min(cap, 10)]:
        out.append(f'  {hour:%Y-%m-%d %H:%M} {offset_text(hour)}: {number:,}')
    out += ['', 'Failed tool calls (per tool and error code)']
    if not data['failures']:
        out.append('  none')
    for tool, code, number in listed(data['failures'], cap, 'failed tool and code groups', capped):
        calls, errors = data['tool_totals'].get(tool, (0, 0))
        name = re.sub(r'^mcp__.+?__', '', str(tool or '?'))
        out.append(f'  {name} · {code or "no code"}: {number:,} (of {errors:,} failed, {calls:,} calls of this tool)')
    out += ['', 'Conversations started and restarts (per agent)']
    shown = sorted(data['starts'].items(), key=lambda pair: (-sum(pair[1].values()), pair[0]))
    if not shown:
        out.append('  none')
    for agent, kinds in listed(shown, cap, 'agents with starts', capped):
        out.append(f'  {agent_label(agent, ctx)}: {kinds.get("session_start", 0)} conversations started · '
                   f'{kinds.get("process_start", 0)} process starts · {kinds.get("bootstrap_recovery", 0)} recoveries · '
                   f'{kinds.get("compaction", 0)} compactions')
    if capped:
        out += ['', 'Lists were capped: ' + '; '.join(capped) + '. Name an agent or narrow the period to see more.']
    return '\n'.join(out)
