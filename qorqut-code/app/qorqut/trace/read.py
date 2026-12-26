from __future__ import annotations

import base64
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
import json
import re
import sqlite3
from typing import Callable, NamedTuple
from zoneinfo import ZoneInfo

from qorqut_operations.contracts import DomainError

from qorqut.native_chat.store import sender_of

from . import store, transcripts
from .store import offset_text

PAGE_CHARACTERS = 30_000  # of the JSON text a result becomes; the MCP layer cuts at 40,000
PAGE_RESERVE = 1100       # for what a result holds besides its report
CHUNK = 300
MAX_CHUNKS = 40
SPAN = timedelta(hours=1)    # how long after its nudge an inbox loop may reach
DAY = timedelta(days=1)      # how far apart an inbox item and its nudge, or a Telegram message and its copy, may lie
SLACK = timedelta(seconds=2)
UTC = timezone.utc
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
INDENT = '    '
INLINE_LIMIT = 1000
OVERVIEW_CAPS = (40, 20, 10, 5)
FIELDS = ('id', 'ts', 'ts_end', 'agent_id', 'actor', 'target', 'kind', 'summary', 'full', 'conversation_id', 'turn_id',
          'refs_json', 'source', 'producer')
COLUMNS = ', '.join(f'e.{name}' for name in FIELDS)


# ----- the store

def open_trace(instance_root) -> sqlite3.Connection:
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


def read_event_body(instance_root, event, trace=None) -> str | None:
    """The text of an event, or for a tool call the JSON object ``{"input": ..., "result": ...}``; ``None`` when unreadable."""
    try:
        scheme = store.parse_source(event.source)[0]
    except ValueError:
        return None
    if scheme == 'db':
        row = trace and trace.execute('SELECT text FROM events_text WHERE rowid = ?', (store.fts_rowid(event.id),)).fetchone()
        return row[0] or None if row else None
    parts = transcripts.event_parts(instance_root, {'source': event.source, 'kind': event.kind, 'refs': event.refs},
                                    agent_id=event.agent_id)
    if event.kind not in transcripts.TOOL_KINDS:
        return parts.get('handoff') or parts.get('text')
    if 'input' in parts:
        parts['input'] = json.loads(parts['input'])  # event_parts made it with json.dumps
    return json.dumps(parts, ensure_ascii=False) if parts else None


@dataclass(frozen=True)
class Ctx:
    """``event_body(event, trace)`` reads an event's body; without it ``body(source)`` does. ``sender(event)`` is the agent an
    ``owner_message`` is really from (``message_sender``)."""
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
    def __init__(self, row):
        (self.id, self.ts, self.ts_end, self.agent_id, self.actor, self.target, self.kind, self.summary, self.full,
         self.conversation_id, self.turn_id, refs, self.source, self.producer) = row
        self.refs = store.loads_dict(refs)
        self.at = parse_ts(self.ts) or EPOCH

    @property
    def key(self):
        return self.ts, self.id

    @property
    def group(self):
        return self.agent_id, self.conversation_id


def fetch(connection, sql, params=()):
    return [Event(row) for row in connection.execute(sql, params)]


def select(connection, where, params):
    return fetch(connection, f'SELECT {COLUMNS} FROM events e WHERE {where} ORDER BY e.ts, e.id', params)


# ----- time

def from_iso(text: str) -> datetime:
    """A date with a ``Z`` comes out as that midnight without an offset: ``+00:00`` right after a date reads as its time."""
    return datetime.fromisoformat(text.replace('Z', '+00:00'))


def parse_ts(text):
    try:
        value = from_iso(str(text or '').strip())
    except ValueError:
        try:  # also takes a lower-case z and numbers without their leading zero
            value = datetime.strptime(text, store.TS_FORMAT)
        except (TypeError, ValueError):
            return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def utc_ts(value: datetime) -> str:
    return value.astimezone(UTC).strftime(store.TS_FORMAT)


def parse_when(text, zone, now) -> datetime:
    """Without an offset the time is in ``zone``; a bare time is today there."""
    value = (text or '').strip()
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            return datetime.combine(date.fromisoformat(value), time(0), tzinfo=zone)
        if re.fullmatch(r'\d{1,2}:\d{2}(:\d{2})?', value):
            clock_time = time.fromisoformat(value if value[2] == ':' else '0' + value)
            return datetime.combine(now.astimezone(zone).date(), clock_time, tzinfo=zone)
        found = from_iso(value)
    except ValueError:
        raise DomainError('validation_error', f'"{text}" is not a time: give an ISO date-time (2026-12-03T14:30:00+01:00 or ...Z), '
                                              'a date (2026-12-03) or a time (14:30 or 14:30:15)') from None
    return found.replace(tzinfo=zone) if found.tzinfo is None else found


def stamp(moment: datetime) -> str:
    return f'{moment:%H:%M:%S} {offset_text(moment)}'


def clock(ts, zone) -> str:
    moment = parse_ts(ts)
    return stamp(moment.astimezone(zone)) if moment else str(ts)


def date_and_time(moment: datetime, zone) -> str:
    local = moment.astimezone(zone)
    return f'{local:%Y-%m-%d %H:%M} {offset_text(local)}'


def duration(seconds) -> str:
    """``0.6 s``, ``23 s``, ``2 min 5 s``, ``1 h 1 min``, ``2 d 3 h``"""
    seconds = max(seconds, 0)
    if seconds < 10:
        return f'{seconds:.1f} s'
    value, rest, unit, smaller = int(round(seconds)), 0, 's', ''
    for size, larger in ((60, 'min'), (60, 'h'), (24, 'd')):
        if value < size:
            break
        (value, rest), unit, smaller = divmod(value, size), larger, unit
    return f'{value} {unit}' + (f' {rest} {smaller}' if rest else '')


# ----- size

def cost(text: str) -> int:
    """The length of ``text`` inside JSON, which is how the MCP layer measures a result."""
    return len(json.dumps(text)) - 2


def fit(text: str, room: int, shape: Callable[[str], str] = lambda part: part) -> int:
    """How many first characters of ``text`` cost at most ``room`` once shaped."""
    if room <= 0:
        return 0
    if cost(shape(text)) <= room:
        return len(text)
    lengths = range(1, min(len(text), room) + 1)
    return bisect_right(lengths, room, key=lambda length: cost(shape(text[:length])))


def indent(text: str) -> str:
    return '\n'.join(INDENT + line if line else line for line in text.split('\n'))


class Page:
    """Blocks of a report within ``budget``, with a heading where the day changes."""

    def __init__(self, ctx, budget):
        self.ctx, self.budget, self.used, self.day, self.blocks = ctx, budget, 0, None, []

    def add(self, at, text, cut) -> bool:
        """``False`` when ``text`` has no room; as the first block it is cut instead, by ``cut(block, heading, room)``."""
        day, gap = at.astimezone(self.ctx.zone).date(), 2 if self.blocks else 0
        heading = day_heading(at, self.ctx) if day != self.day else None
        block, room = f'{heading}\n{text}' if heading else text, self.budget - self.used - gap
        if cost(block) > room:
            if self.blocks:
                return False
            block = cut(block, heading, room)
        self.blocks.append(block)
        self.used += cost(block) + gap
        self.day = day
        return True

    def report(self, empty) -> str:
        return '\n'.join(self.blocks) or empty


# ----- cursors and selections

def encode_cursor(tag, ts, identity) -> str:
    return base64.urlsafe_b64encode(json.dumps([tag, ts, identity], separators=(',', ':')).encode()).decode().rstrip('=')


def decode_cursor(token, tag):
    """``(ts, id)``; ``tag`` is ``r`` for a read and ``s`` for a search."""
    try:
        match json.loads(base64.urlsafe_b64decode(token + '=' * (-len(token) % 4))):
            case [found, str(ts), str(identity)] if found == tag and parse_ts(ts):
                return ts, identity
    except (ValueError, TypeError):
        pass
    raise DomainError('validation_error', 'The cursor is not one this tool returned: use next_cursor of the same tool, unchanged')


def kinds_of(values):
    found = (kind for value in values or () for kind in (('nudge', 'inbox_event') if value == 'inbox' else (value,)))
    return tuple(dict.fromkeys(found)) or None


@dataclass(frozen=True)
class Query:
    """``lo`` is inside the period and ``hi`` is not; an event belongs to every agent in ``event_agents``."""
    lo: str | None = None
    hi: str | None = None
    agent_id: str | None = None
    kinds: tuple | None = None

    def clause(self):
        found = [('e.ts >= ?', self.lo), ('e.ts < ?', self.hi),
                 ('EXISTS (SELECT 1 FROM event_agents a WHERE a.event_id = e.id AND a.agent_id = ?)', self.agent_id)]
        where, params = [sql for sql, value in found if value is not None], [value for _, value in found if value is not None]
        if self.kinds:
            where.append(f'e.kind IN ({marks(self.kinds)})')
            params.extend(self.kinds)
        return ' AND '.join(where) or '1', params

    def inside(self, ts) -> bool:
        return (self.lo is None or ts >= self.lo) and (self.hi is None or ts < self.hi)


def marks(values) -> str:
    return ','.join('?' * len(values))


# ----- one event

def bare_tool(name) -> str:
    return re.sub(r'^mcp__.+?__', '', str(name))


def tool_name(event) -> str:
    return bare_tool(event.refs.get('tool') or event.refs.get('tool_name') or event.refs.get('name') or '')


def inbox_tool(event) -> bool:
    return event.kind == 'tool_call' and tool_name(event).startswith('inbox_')


def telegram_id(event):
    found = event.refs.get('telegram_message_id')
    return None if found in (None, '') else str(found)


def who(value, ctx) -> str:
    return ctx.name(value[6:]) if value and value.startswith('agent:') else value or ''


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


def laid_out(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)


def result_text(value) -> str:
    if isinstance(value, str) and value[:1] in ('{', '['):
        try:
            return laid_out(json.loads(value))
        except ValueError:
            return value
    if isinstance(value, list) and value and all(isinstance(block, dict) and 'text' in block for block in value):
        return '\n'.join(result_text(block['text']) for block in value)
    return '' if value is None else laid_out(value)


def parts_of(event, body) -> dict:
    """``text`` is also the words of a sent message."""
    if body is None:
        return {}
    found, parts = store.loads_dict(body) if body[:1] == '{' else {}, {}
    if 'input' in found or 'result' in found:
        asked, answer = found.get('input'), found.get('result')
        if event.kind == 'agent_message_sent' and isinstance(asked, dict):
            words = [asked.get(key) for key in ('message', 'text', 'body', 'content')]
            parts = {'text': word for word in reversed(words) if isinstance(word, str) and word.strip()}
        if asked is not None:
            parts['input'] = laid_out(asked)
        if answer is not None:
            parts['result'] = result_text(answer)
    else:
        parts['text'] = body
    if event.kind in ('session_start', 'handoff_request') and 'text' in parts:
        parts['handoff'] = parts['text']
    return parts


def assembled(parts) -> str:
    if 'text' in parts:
        return parts['text']
    return '\n\n'.join(f'{name}:\n{parts[name]}' for name in ('input', 'result') if name in parts)


def read_parts(event, ctx):
    try:
        return parts_of(event, ctx.event_body(event, ctx.trace) if ctx.event_body is not None else ctx.body(event.source))
    except (OSError, ValueError, DomainError, sqlite3.Error):
        return {}


# ----- folds

class Row(NamedTuple):
    kind: str    # 'event', 'loop' (a nudge with its inbox calls and items) or 'telegram' (a message with its copy)
    lead: Event
    members: list
    extra: dict


class Folds:
    def __init__(self):
        self.rows = {}         # id of the lead event -> Row
        self.consumed = set()  # ids of the events shown inside another row
        self.cards = {}        # signoff id -> its signoff_raised event

    def row(self, event):
        if event.id in self.consumed:
            return None
        return self.rows.get(event.id) or Row('event', event, [], {})


def build_folds(connection, query, chunk) -> Folds:
    """Read from the store around the chunk, not from the chunk alone, so a fold is the same on whichever page it falls."""
    folds = Folds()
    if chunk:
        first, last = chunk[0].at, chunk[-1].at
        inbox_folds(connection, query, chunk, first, last, folds)
        telegram_folds(connection, query, chunk, first, last, folds)
        card_links(connection, chunk, folds)
    return folds


def inbox_folds(connection, query, chunk, first, last, folds):
    """A loop holds the ``inbox_*`` calls after its nudge in the same conversation and turn, and the items it handled. An item
    belongs to the last nudge before its acknowledgement, else to the nudge with its attempt id, else to the last that lists it."""
    agents = sorted({event.agent_id for event in chunk
                     if event.agent_id and (event.kind in ('nudge', 'inbox_event') or inbox_tool(event))})
    if not agents:
        return
    around = f'e.agent_id IN ({marks(agents)}) AND e.ts >= ? AND e.ts <= ?'
    where, params = query.clause()
    window = [*agents, utc_ts(first - DAY - SPAN), utc_ts(last + DAY + SPAN)]
    nudges = select(connection, f"e.kind='nudge' AND {around} AND {where}", [*window, *params])
    if not nudges:
        return
    streams, named = defaultdict(list), defaultdict(list)  # nudges by agent and by conversation; by what they name
    for nudge in nudges:
        streams[nudge.agent_id].append(nudge)
        streams[nudge.group].append(nudge)
        if nudge.refs.get('nudge_attempt_id'):
            named[nudge.agent_id, 'attempt', str(nudge.refs['nudge_attempt_id'])].append(nudge)
        for ident in nudge.refs.get('inbox_event_ids') or ():
            named[nudge.agent_id, 'item', str(ident)].append(nudge)

    def before(stream, moment, key):
        """The index of the stream's last nudge up to ``moment``, -1 for none."""
        return bisect_right(streams[stream], moment, key=key) - 1

    def handles(nudge, item):
        return -SPAN <= nudge.at - item.at <= DAY

    def nudge_of_item(item):
        agent, refs = item.agent_id, item.refs
        acknowledged = parse_ts(refs.get('acknowledged_at'))
        index = before(agent, acknowledged, lambda nudge: nudge.at) if acknowledged else -1
        if index >= 0:
            nudge = streams[agent][index]
            if acknowledged - nudge.at <= SPAN + SLACK and handles(nudge, item):
                return nudge
        for name in (('attempt', str(refs.get('nudge_attempt_id') or '')), ('item', item.id),
                     ('item', str(refs.get('inbox_event_id') or '')), ('item', item.source.rsplit('#', 1)[-1])):
            found = [nudge for nudge in named.get((agent, *name), ()) if handles(nudge, item)]
            if found:
                return found[-1]
        return None

    def nudge_of_tool(tool):
        index = before(tool.group, tool.key, lambda nudge: nudge.key)
        nudge = streams[tool.group][index] if index >= 0 else None
        if nudge is None or tool.at - nudge.at > SPAN or nudge.turn_id not in (None, tool.turn_id):
            return None
        return nudge

    handled, items = set(), defaultdict(list)
    for item in select(connection, f"e.kind='inbox_event' AND {around}", window):
        nudge = nudge_of_item(item)
        if nudge:
            handled.add(item.id)
            items[nudge.id].append(item)
    for event in chunk:
        if event.id in handled or inbox_tool(event) and nudge_of_tool(event):
            folds.consumed.add(event.id)
        if event.kind != 'nudge' or event.agent_id is None:
            continue
        following = streams[event.group][before(event.group, event.key, lambda nudge: nudge.key) + 1:][:1]
        until = min([event.at + SPAN, *(nudge.at for nudge in following)])
        tools = [tool for tool in select(
            connection, "e.kind = 'tool_call' AND e.agent_id = ? AND e.conversation_id IS ? AND e.ts >= ? AND e.ts <= ?",
            (*event.group, event.ts, utc_ts(until))) if inbox_tool(tool) and (nudge := nudge_of_tool(tool)) and nudge.id == event.id]
        members = sorted(tools + items[event.id], key=lambda member: member.key)
        if members:
            folds.rows[event.id] = Row('loop', event, members, {'tools': tools, 'items': items[event.id]})
            folds.consumed.update(member.id for member in members)


def telegram_folds(connection, query, chunk, first, last, folds):
    ids = sorted({telegram_id(event) for event in chunk if event.kind in ('telegram_in', 'owner_message')} - {None})
    if not ids:
        return
    same = f"CAST(json_extract(e.refs_json,'$.telegram_message_id') AS TEXT) IN ({marks(ids)}) AND e.ts >= ? AND e.ts <= ?"
    window, (where, params) = [*ids, utc_ts(first - DAY), utc_ts(last + DAY)], query.clause()
    copies = {}
    for copy in select(connection, f"e.kind='owner_message' AND {same}", window):
        copies.setdefault(telegram_id(copy), copy)
    for lead in select(connection, f"e.kind='telegram_in' AND {same} AND {where}", [*window, *params]):
        copy = copies.get(telegram_id(lead))
        if copy and lead.id not in folds.rows:
            folds.rows[lead.id] = Row('telegram', lead, [copy], {'copy': copy})
            folds.consumed.add(copy.id)


def card_links(connection, chunk, folds):
    ids = sorted({str(event.refs['signoff_id']) for event in chunk if event.kind == 'signoff_answered' and event.refs.get('signoff_id')})
    if ids:
        for raised in select(connection, "e.kind='signoff_raised' AND CAST(json_extract(e.refs_json,'$.signoff_id') AS TEXT) "
                                         f'IN ({marks(ids)})', ids):
            folds.cards.setdefault(str(raised.refs.get('signoff_id')), raised)


# ----- one row as text

def card_title(event, raised):
    for source in (event, raised):
        title = source.refs.get('signoff_title') if source else None
        if isinstance(title, str) and title.strip():
            return title.strip()
    found = re.match(r'(?:answered|approved|rejected|respond|approve|reject)[a-z]*: (.*?)(?: → .*)?$', event.summary or '', re.S)
    return found and found[1].strip() or (raised.summary or '' if raised else '').strip()


class Rendered(NamedTuple):
    head: str
    body: str | None      # shown indented under the head
    event_id: str | None  # the event that trace_open reads the rest of a cut body from
    count: int            # the events the row stands for
    at: datetime


def head_line(event, ctx, kind=None):
    names = [actor(event, ctx)] + ([who(event.target, ctx)] if event.target else [])
    return f'{clock(event.ts, ctx.zone)}  {" → ".join(names)}  {kind or event.kind}'


def card_suffix(event, ctx, folds, query) -> str:
    ident = event.refs.get('signoff_id')
    if folds is None or event.kind != 'signoff_answered' or not ident:
        return ''
    raised = folds.cards.get(str(ident))
    title = card_title(event, raised)
    named = f'card "{title}"' if title else ''
    if raised and query is not None and query.inside(raised.ts):
        return f' · answers {named or "the card"} raised {clock(raised.ts, ctx.zone)[:8]} [{raised.id}]'
    return f' · answers {named} (signoff {ident})' if named else f' · answers card {ident}'


def render_event(event, ctx, expand, folds=None, query=None) -> Rendered:
    line, note, body = f'  {event.summary}', '', None
    if event.full or 'all' in expand or event.kind in expand:
        parts = read_parts(event, ctx)
        body = assembled(parts) or None
        if not body:
            note = '  (no text kept)' if parts else '  (body not available)'
        elif event.full:
            line = ''
            if '\n' not in body and len(body) <= INLINE_LIMIT:
                line, body = f'  {body}', None
    head = f'{head_line(event, ctx)}{line}{card_suffix(event, ctx, folds, query)}{note}  [{event.id}]'
    return Rendered(head, body, event.id if body else None, 1, event.at)


def plural(number, word) -> str:
    if number != 1:
        word = f'{word[:-1]}ies' if word.endswith('y') and word[-2:-1] not in 'aeiou' else f'{word}s'
    return f'{number} {word}'


def loop_summary(row) -> str:
    """``inbox · 6 items (3 task updates, 3 answers) · cleared in 23 s``"""
    nudge, items = row.lead, row.extra['items']
    kinds = ranked(Counter(map(inbox_type, items)))
    text = f'inbox · {plural(len(items) or len(nudge.refs.get("inbox_event_ids") or ()), "item")}'
    if kinds:
        text += f' ({", ".join(plural(number, label) for label, number in kinds)})'
    cleared = [parse_ts(tool.ts_end) or tool.at for tool in row.extra['tools'] if tool_name(tool) == 'inbox_acknowledge']
    cleared += filter(None, (parse_ts(item.refs.get('acknowledged_at')) for item in items))
    return text + (f' · cleared in {duration((max(cleared) - nudge.at).total_seconds())}' if cleared else ' · not acknowledged')


def inbox_type(item) -> str:
    refs = item.refs
    kind = str(refs.get('event_type') or refs.get('inbox_kind') or refs.get('kind') or '').lower()
    source = str(refs.get('source_type') or '').lower()
    for label, words, sources in (
            ('answer', ('response_submitted', 'answer'), ()), ('message', ('message',), ('agent_messages', 'threads')),
            ('task update', ('task', 'plan_step'), ('tasks',)),
            ('signoff update', ('signoff', 'action_outcome'), ('signoffs',))):
        if source in sources or any(word in kind for word in words):
            return label
    if 'reminder' in kind or 'reminder' in source or 'attention' in source:
        return 'reminder'
    return kind.replace('_', ' ') or source.replace('_', ' ') or 'event'


def render_row(row, ctx, expand, folds, query) -> Rendered:
    lead = row.lead
    if row.kind == 'loop':
        body = None
        if 'inbox' in expand or 'all' in expand:
            body = '\n'.join([compose(render_event(lead, ctx, ())), *(compose(render_event(e, ctx, expand)) for e in row.members)])
        return Rendered(f'{head_line(lead, ctx, "inbox")}  {loop_summary(row)}  [{lead.id}]', body, None, 1 + len(row.members), lead.at)
    if row.kind == 'telegram':
        copy = row.extra['copy']
        text = assembled(read_parts(lead, ctx) or read_parts(copy, ctx)) or lead.summary
        target = lead.target or copy.target or (f'agent:{copy.agent_id}' if copy.agent_id else None)
        names = ' → '.join(filter(None, (who(lead.actor, ctx), who(target, ctx))))
        head = f'{clock(lead.ts, ctx.zone)}  {names}  telegram_in  (in the session {clock(copy.ts, ctx.zone)[:8]})  '
        ids = f'[{lead.id}] [{copy.id}]'
        if '\n' not in text and len(text) <= INLINE_LIMIT:
            return Rendered(f'{head}{text}  {ids}', None, None, 2, lead.at)
        return Rendered(head + ids, text, lead.id, 2, lead.at)
    return render_event(lead, ctx, expand, folds, query)


def compose(rendered: Rendered, body=None) -> str:
    body = rendered.body if body is None else body
    return f'{rendered.head}\n{indent(body)}' if body else rendered.head


def day_heading(moment, ctx) -> str:
    return f'## {moment.astimezone(ctx.zone):%A %Y-%m-%d} ({ctx.zone.key})'


def cut_row(rendered, heading, room) -> str:
    """A row larger than a page: its head, as much of its body as fits and how to read the rest."""
    head, body = rendered.head, rendered.body
    if not body:
        return head[:fit(head, room - 120)] + ' [cut]'
    kept = fit(body, room - cost(head) - (cost(heading) + 2 if heading else 0) - 200, indent)
    how = (f'Read the rest with trace_open event_id {rendered.event_id} cursor {kept}' if rendered.event_id
           else 'Narrow the period or the kinds to read the rest')
    return f'{head}\n{indent(body[:kept])}\n{INDENT}[cut here: {len(body) - kept} more characters. {how}]'


# ----- the four reads

def read_page(connection, query, ctx, *, cursor=None, expand=(), budget=PAGE_CHARACTERS - PAGE_RESERVE) -> dict:
    expand = frozenset(str(item).lower() for item in expand)
    last = decode_cursor(cursor, 'r') if cursor else None  # the key of the last event the pages account for
    page, events, more = Page(ctx, budget), 0, True
    for _ in range(MAX_CHUNKS):
        where, params = query.clause()
        if last:
            where, params = f'{where} AND (e.ts, e.id) > (?, ?)', [*params, *last]
        chunk = fetch(connection, f'SELECT {COLUMNS} FROM events e WHERE {where} ORDER BY e.ts, e.id LIMIT ?', [*params, CHUNK + 1])
        more = len(chunk) > CHUNK
        chunk = chunk[:CHUNK]
        folds = build_folds(connection, query, chunk)
        for event in chunk:
            row = folds.row(event)
            if row:
                rendered = render_row(row, ctx, expand, folds, query)
                if not page.add(rendered.at, compose(rendered),
                                lambda block, heading, room: f'{heading}\n{cut_row(rendered, heading, room)}'):
                    more = True
                    break
                events += rendered.count
            last = event.key
        else:
            if more:
                continue
        break
    result = {'events': events, 'report': page.report('No events in this period for these filters.')}
    if more and last:
        result['next_cursor'] = encode_cursor('r', *last)
    return result


def open_event(connection, ctx, event_id, *, part=None, cursor=None, budget=PAGE_CHARACTERS - PAGE_RESERVE) -> dict:
    """One event; ``cursor`` is the character of its body to start at."""
    found = fetch(connection, f'SELECT {COLUMNS} FROM events e WHERE e.id = ?', (event_id,))
    if not found:
        raise DomainError('not_found', 'No Trace event has this id: use an id from the [brackets] of trace_read or trace_search')
    event, zone = found[0], ctx.zone
    view = {'id': event.id, 'time': clock(event.ts, zone), 'actor': actor(event, ctx), 'target': who(event.target, ctx) or None,
            'kind': event.kind, 'summary': event.summary, 'shown_in_full_by_default': bool(event.full),
            'ended': clock(event.ts_end, zone) if event.ts_end else None, 'conversation': event.conversation_id,
            'turn': event.turn_id, 'refs': event.refs, 'source': event.source}
    parts = read_parts(event, ctx)
    names = [name for name in ('input', 'result', 'text', 'handoff') if name in parts]
    if part is not None and part not in parts:
        raise DomainError('validation_error', f'This {event.kind} event has no part "{part}"; its parts are: '
                                              + (', '.join(names) or 'none: the body cannot be read now'))
    text, start = parts[part] if part else assembled(parts), int(cursor or 0)
    if start > len(text):
        raise DomainError('validation_error', 'The cursor is beyond the end of this body')
    result = {'event': {key: value for key, value in view.items() if value is not None}, 'parts': names, 'characters': len(text)}
    if not parts:
        return {**result, 'text': '', 'note': 'The body of this event cannot be read now; the summary is all that is kept in the index.'}
    end = start + fit(text[start:], budget - len(json.dumps(result, separators=(',', ':'))) - 250)
    result.update(from_character=start, to_character=end, text=text[start:end])
    if part:
        result['part'] = part
    if end < len(text):
        result['next_cursor'] = str(end)
    return result


def excerpt_of(text, words, width=60):
    low = text.lower()
    at = min((index for index in map(low.find, words) if index >= 0), default=0)
    start, end = max(at - width, 0), at + width * 2
    return ('...' if start else '') + text[start:end].strip().replace('\n', ' ') + ('...' if end < len(text) else '')


def search_page(connection, query, text, ctx, *, cursor=None, budget=PAGE_CHARACTERS - PAGE_RESERVE) -> dict:
    words = re.findall(r'\w+', text.lower())
    phrase = len(words) > 1 and re.fullmatch(r'\s*".+"\s*', text, re.S)
    last = decode_cursor(cursor, 's') if cursor else None
    where, params = query.clause()
    if last:
        where, params = f'{where} AND (e.ts, e.id) < (?, ?)', [*params, *last]
    tail = f'AND {where} ORDER BY e.ts DESC, e.id DESC LIMIT 400'
    rows, needles = None, words or [text.strip().lower()]
    if words:
        try:
            rows = connection.execute(
                f"SELECT {COLUMNS}, snippet(events_text, 1, '**', '**', '...', 24) FROM events_text JOIN events e "
                f'ON e.id = events_text.id WHERE events_text MATCH ? {tail}',
                [f'"{" ".join(words)}"' if phrase else ' '.join(f'"{word}"' for word in words), *params]).fetchall()
        except sqlite3.OperationalError:
            pass
    indexed = rows is not None
    if not indexed:
        likes = ['%' + re.sub(r'([\\%_])', r'\\\1', needle) + '%' for needle in ([' '.join(words)] if phrase else needles)]
        rows = connection.execute(f'SELECT {COLUMNS}, e.summary FROM events e WHERE '
                                  + ' AND '.join(["lower(e.summary) LIKE ? ESCAPE '\\'"] * len(likes)) + f' {tail}',
                                  [*likes, *params]).fetchall()
    page, more = Page(ctx, budget), len(rows) == 400
    for *columns, excerpt in rows:
        event = Event(columns)
        excerpt = ' '.join((excerpt or '' if indexed else excerpt_of(event.summary, needles)).split())
        line = f'{head_line(event, ctx)}  {event.summary}  [{event.id}]'
        if excerpt and excerpt.replace('**', '') != event.summary:
            line += f'\n{INDENT}{excerpt}'
        if not page.add(event.at, line, lambda block, heading, room: block[:fit(block, budget - 100)] + ' [cut]'):
            more = True
            break
        last = event.key
    result = {'matches': len(page.blocks), 'search': 'events text (FTS5)' if indexed else 'summary lines (LIKE)',
              'report': page.report('No events match.')}
    if more and last:
        result['next_cursor'] = encode_cursor('s', *last)
    return result


def ranked(counts):
    """The pairs of a mapping to numbers or to Counters, largest first."""
    return sorted(counts.items(), key=lambda pair: (-(pair[1].total() if isinstance(pair[1], Counter) else pair[1]), pair[0]))


def overview(connection, query, ctx, *, label='all agents', budget=PAGE_CHARACTERS - PAGE_RESERVE) -> dict:
    where, params = query.clause()

    def rows(columns, more='', group=' GROUP BY 1, 2'):
        return connection.execute(f'SELECT {columns} FROM events e WHERE {where}{more}{group}', params).fetchall()

    agents, kinds, hours, days, hours_of_day = defaultdict(Counter), Counter(), Counter(), Counter(), Counter()
    for agent, kind, number in rows("COALESCE(e.agent_id, ''), e.kind, COUNT(*)"):
        agents[agent][kind] += number
        kinds[kind] += number
    for minute, number in rows('substr(e.ts, 1, 16), COUNT(*)', group=' GROUP BY 1'):
        moment = parse_ts(minute + 'Z')
        if moment:
            local = moment.astimezone(ctx.zone)
            hours[local.replace(minute=0)] += number
            days[local.date()] += number
            hours_of_day[local.hour] += number
    failed = ("(e.kind = 'tool_call' AND (json_extract(e.refs_json,'$.is_error') IN (1,'true') OR "
              "json_extract(e.refs_json,'$.status') IN ('error','failed')))")
    tool = "json_extract(e.refs_json,'$.tool')"
    calls = {name: numbers for name, *numbers in rows(f'{tool}, COUNT(*), SUM({failed})', " AND e.kind = 'tool_call'",
                                                      f' GROUP BY 1 HAVING SUM({failed}) > 0')}
    failures = rows(f"{tool}, COALESCE(json_extract(e.refs_json,'$.error_code'), json_extract(e.refs_json,'$.status'), ''), COUNT(*)",
                    f' AND {failed}', ' GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2')
    starts = {agent: found for agent, counts in agents.items() if (found := Counter({kind: counts[kind] for kind in (
        'session_start', 'process_start', 'bootstrap_recovery', 'compaction') if counts[kind]}))}
    conversations, total = rows('COUNT(DISTINCT e.conversation_id)', group='')[0][0], kinds.total()
    lo, hi = parse_ts(query.lo), parse_ts(query.hi)

    def name(agent):
        return ctx.name(agent) if agent else '(owner-only records)'

    def hour_line(hour, number):
        return f'  {hour:%Y-%m-%d %H:%M} {offset_text(hour)}: {number:,}'

    def text(cap, capped) -> str:
        def first(items, noun, limit=cap):
            if len(items) > limit:
                capped.append(f'{noun}: {limit} of {len(items)}')
            return items[:limit]

        out = [f'Trace overview · {date_and_time(lo, ctx.zone)} to {date_and_time(hi, ctx.zone)} ({ctx.zone.key}) · {label}',
               f'{total:,} events · {len(agents)} agents with events · {conversations} conversations seen']
        if not total:
            return '\n'.join([*out, 'No events in this period.'])
        out += ['', 'Events per agent']
        for agent, found in first(ranked(agents), 'agents'):
            out.append(f'  {name(agent)}: {found.total():,} · ' + ', '.join(f'{kind} {number:,}' for kind, number in ranked(found)[:5]))
        out += ['', 'Events per kind', *(f'  {kind}: {number:,}' for kind, number in first(ranked(kinds), 'kinds', cap + 20))]
        if hi - lo <= timedelta(hours=48):
            out += ['', 'Events per hour', *(hour_line(*pair) for pair in first(sorted(hours.items()), 'hours', 49))]
        else:
            out += ['', 'Events per day (a period over 48 hours is not listed hour by hour)',
                    *(f'  {day:%Y-%m-%d}: {number:,}' for day, number in first(sorted(days.items()), 'days', cap + 20)),
                    '', 'Events per hour of the day, all days together',
                    *(f'  {hour:02d}:00: {number:,}' for hour, number in sorted(hours_of_day.items()))]
        out += ['', 'Busiest hours', *(hour_line(*pair) for pair in ranked(hours)[:min(cap, 10)]),
                '', 'Failed tool calls (per tool and error code)']
        for tool, code, number in first(failures, 'failed tool and code groups'):
            count, errors = calls.get(tool, (0, 0))
            out.append(f'  {bare_tool(tool or "?")} · {code or "no code"}: {number:,} (of {errors:,} failed, {count:,} calls of this tool)')
        out += ['  none'] * (not failures) + ['', 'Conversations started and restarts (per agent)']
        for agent, found in first(ranked(starts), 'agents with starts'):
            out.append(f'  {name(agent)}: {found["session_start"]} conversations started · {found["process_start"]} process starts · '
                       f'{found["bootstrap_recovery"]} recoveries · {found["compaction"]} compactions')
        out += ['  none'] * (not starts)
        if capped:
            out += ['', 'Lists were capped: ' + '; '.join(capped) + '. Name an agent or narrow the period to see more.']
        return '\n'.join(out)

    for cap in OVERVIEW_CAPS:
        capped = []
        report = text(cap, capped)
        if cost(report) <= budget:
            break
    else:
        report = report[:fit(report, budget - 120)] + '\n[cut: narrow the period or name an agent]'
        capped.append('the report itself')
    return {'events': total, 'report': report, **({'capped': capped} if capped else {})}
