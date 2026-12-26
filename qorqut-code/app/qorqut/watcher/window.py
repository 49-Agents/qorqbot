"""``watcher_window_read``: the running run's window as one timeline, chosen, cut and paged by the server, oldest first.

It holds what was said between the owner, Ordubashy and agents, the cards and answers, interrupts and Ordubashy's calls
that change something; never thinking, reads, nudges, sessions or handoffs. Only the last page has ``window_receipt``.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json

from qorqut_operations.contracts import DomainError

from qorqut.composition.public_ids import names
from qorqut.management.identity import configured_ordubashy
from qorqut.sessions.schema import SESSIONS
from qorqut.sessions.service import Sessions
from qorqut.trace import read, store, transcripts
from qorqut.trace.tools import Trace

# Characters one entry keeps.
OWNER_WORDS, ANSWER, REPLY, MESSAGE, OTHER_AGENT, LINE = 2000, 700, 700, 500, 300, 200

BATCH = 'operations_batch'
# Never listed: bookkeeping, waits, and Signoffs, which the cards' own events show.
UNLISTED_CALLS = ('inbox_', 'signoffs_', 'compaction_', 'sessions_wait')
TRACE_KINDS = ('owner_message', 'telegram_in', 'signoff_answered', 'signoff_note', 'assistant_text', 'signoff_raised',
               'signoff_outcome', 'owner_interrupt', 'tool_call')
VERDICTS = {'respond': 'answered', 'approve': 'approved', 'reject': 'rejected'}
MANAGER_WORDS = Sessions.wording('').strip()       # how a later message of a session's manager begins
START_AGAIN = 'Call watcher_window_read without a cursor to start again'


def window_receipt(run) -> str:
    """Bound to the run, its attempt and its window end."""
    bound = f"qorqut-watcher-window:{run['id']}:{run['attempts']}:{run['window_end']}"
    return hashlib.sha256(bound.encode('utf-8')).hexdigest()[:16]


@dataclass
class Entry:
    ts: str          # stored form of the time: the page order compares it
    key: str         # unique among the entries of one time
    text: str


@dataclass
class Item:
    """One place in the window's order; its entries (none, one or several) are read only when a page reaches it."""
    ts: str
    key: str
    last_key: str                              # not below the key of any entry it can yield
    entries: Callable[[], list[Entry]]


@dataclass
class Mark:
    """What the order needs of a Trace event, under the names the Trace's own helpers read."""
    id: str
    ts: str
    kind: str
    agent_id: str | None
    refs: dict
    at: datetime


def cut(text, limit, how) -> str:
    text = (text or '').strip()
    if len(text) <= limit:
        return text
    return f'{text[:limit].rstrip()}… ({how})'


def entry_text(moment, view, who, kind, identity, text) -> str:
    head = f'{read.stamp(moment.astimezone(view.zone))}  {who}  {kind}  [{identity}]'
    return f'{head}\n{read.indent(text)}' if '\n' in text else f'{head}  {text}'


def people(event, view) -> str:
    return ' → '.join(filter(None, (read.who(party, view) for party in (event.actor, event.target))))


def words_of(event, view) -> str | None:
    """The whole text of a message or reply; a row of the records producer keeps it under its summary line."""
    text = read.read_parts(event, view).get('text')
    if not event.source.startswith('db:'):
        return text
    return text.split('\n', 1)[1] if text and '\n' in text else None


def answer_of(event, view) -> str:
    """A card's title, then the choice and the owner's words, which follow "— answered —" in the record."""
    kind = event.refs.get('decision_kind')
    _, found, answer = (words_of(event, view) or '').rpartition(f'— {VERDICTS.get(kind, kind)} —\n')
    if not found:
        answer = event.summary.partition(' → ')[2]
    return f'"{read.card_title(event, None)}": {answer.strip()}'


def note_of(event, view) -> str:
    words = words_of(event, view) or event.summary
    return f'"{read.card_title(event, None)}": {words.strip()}'


def batch_outcomes(result: str) -> dict:
    """``{entry id: status}`` from the lead of a batch's result, which a cut result still has."""
    found = transcripts.OUTCOME_PREFIX_RE.match(result)
    if not found or found[1] != 'operation_statuses':
        return {}
    try:
        rows = json.JSONDecoder().raw_decode(result, found.end())[0]
    except ValueError:
        return {}
    if not isinstance(rows, list):
        return {}
    return {row.get('id'): row.get('status') for row in rows if isinstance(row, dict)}


def refused_whole(result: str) -> bool:
    try:
        found = json.loads(result)
    except ValueError:
        return False
    return isinstance(found, dict) and found.get('status') == 'error' and not found.get('operation_statuses')


def batch_status(result: str, overall):
    """A function from a call's id to its status, or None when the whole batch was refused."""
    statuses = batch_outcomes(result)
    if not statuses and overall != 'ok' and refused_whole(result):
        return None
    unlisted = 'succeeded' if overall == 'ok' else overall      # for a call the result says nothing of
    return lambda identity: statuses.get(identity, unlisted)


def batch_calls(given: str | None) -> list | None:
    """``[(id, operation, arguments)]`` from a batch's input, or None when it cannot be read."""
    try:
        return [(call.get('id'), str(call['operation']), call.get('arguments') or {})
                for call in json.loads(given)['operations']]
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


class Window:
    """``trace`` is the Trace reader (store, zone, bodies); by default the runtime's own."""

    def __init__(self, runtime, *, trace=None):
        self.runtime = runtime
        self.trace = trace or Trace(runtime)

    def changes(self, name: str) -> bool:
        if name == BATCH or name.startswith(UNLISTED_CALLS):
            return False
        registry = self.runtime.application.registry
        return registry.known(name) and registry.metadata(name).effect_kind != 'read'

    def listed(self, refs: dict) -> bool:
        name = str(refs.get('tool') or '')
        return refs.get('server') in transcripts.LOCAL_SERVERS and (name == BATCH or self.changes(name))

    def page(self, run, watcher_id, cursor, uow) -> dict:
        tag = f"w:{run['id']}:{run['window_end']}"
        after = None
        if cursor is not None:
            try:
                after = read.decode_cursor(cursor, tag)
            except DomainError:
                raise DomainError('validation_error', START_AGAIN) from None
        lo, hi = store.norm_ts(run['window_start']), store.norm_ts(run['window_end'])
        agents = self.trace.agents(uow)
        view = self.trace.context(uow, agents)
        lead = configured_ordubashy(uow)
        budget = read.PAGE_CHARACTERS - read.PAGE_RESERVE
        blocks, used, last_day, position, more = [], 0, None, after, False
        with self.trace.store() as trace:
            view = view.bound(trace)
            items = (self.events(uow, trace, view, lead, lo, hi)
                     + self.messages(uow, view, agents, lead, watcher_id, lo, hi))
            for entry in self._after(items, after):
                moment = read.parse_ts(entry.ts)
                day = moment.astimezone(view.zone).date()
                block = entry.text if day == last_day else f'{read.day_heading(moment, view)}\n{entry.text}'
                size = read.cost(block) + 2
                if blocks and used + size > budget:
                    more = True
                    break
                blocks.append(block)
                used, last_day, position = used + size, day, (entry.ts, entry.key)
        result = {**Trace.shown(view, read.parse_ts(lo), read.parse_ts(hi), None, agents), 'entries': len(blocks),
                  'report': '\n'.join(blocks) or 'No entries in this window.'}
        if more:
            result['next_cursor'] = read.encode_cursor(tag, *position)
        else:
            result['window_receipt'] = window_receipt(run)
        return result

    @staticmethod
    def _after(items, after):
        for item in sorted(items, key=lambda found: (found.ts, found.key)):
            if after is None or (item.ts, item.last_key) > after:
                for entry in item.entries():
                    if after is None or (entry.ts, entry.key) > after:
                        yield entry

    def codex_manager_words(self, uow, trace, found) -> set:
        """``owner_message`` events that hand a Codex session its manager's words. Codex keeps no uuid of ours, so place
        and text tell: the first of a conversation, or one that says so."""
        codex = {row['id'] for row in uow.connection.execute(f"SELECT id FROM {SESSIONS} WHERE client='codex'")}
        ids = [mark.id for mark in found if mark.kind == 'owner_message' and mark.agent_id in codex]
        if not ids:
            return set()
        opening = ("json_extract(e.refs_json, '$.native_input_id') IS NULL AND NOT EXISTS (SELECT 1 FROM events f WHERE "
                   "f.kind = 'owner_message' AND f.agent_id = e.agent_id AND f.conversation_id IS e.conversation_id "
                   'AND (f.ts, f.id) < (e.ts, e.id))')
        rows = trace.execute(
            f'SELECT e.id FROM events e WHERE e.id IN ({read.marks(ids)}) AND (e.summary LIKE ? OR ({opening}))',
            (*ids, MANAGER_WORDS + '%'))
        return {row[0] for row in rows}

    def events(self, uow, trace, view, lead, lo, hi) -> list[Item]:
        rows = trace.execute(
            f'SELECT e.id, e.ts, e.kind, e.agent_id, e.refs_json FROM events e WHERE e.ts >= ? AND e.ts < ? '
            f"AND e.kind IN ({read.marks(TRACE_KINDS)}) AND (e.kind = 'owner_message' OR e.agent_id = ?) "
            'ORDER BY e.ts, e.id', (lo, hi, *TRACE_KINDS, lead)).fetchall()
        found = [Mark(row['id'], row['ts'], row['kind'], row['agent_id'], json.loads(row['refs_json'] or '{}'),
                      read.parse_ts(row['ts'])) for row in rows]
        folds = read.Folds()
        if found:
            read.telegram_folds(trace, read.Query(lo, hi, lead), found, found[0].at, found[-1].at, folds)
        # A Telegram reply on a card is paired with its saved note: where the note is in the window, its entry, which
        # names the card, stands for the reply and the copy.
        notes = {mark.refs.get('note_id') for mark in found if mark.kind == 'signoff_note'} - {None}
        replies = {mark.refs.get('signoff_note_id') for mark in found if mark.kind == 'telegram_in'} - {None}
        for mark in found:
            paired = mark.refs.get('signoff_note_id')
            if (mark.kind == 'telegram_in' and paired in notes
                    or mark.kind == 'owner_message' and mark.agent_id == lead and paired in notes | replies):
                folds.consumed.add(mark.id)
        dropped = self.codex_manager_words(uow, trace, found)
        items = []
        for mark in found:
            if mark.id in folds.consumed or mark.id in dropped or view.sender(mark):
                continue
            if mark.kind == 'tool_call' and not self.listed(mark.refs):
                continue
            batch = mark.kind == 'tool_call' and mark.refs.get('tool') == BATCH
            items.append(Item(mark.ts, mark.id, f'{mark.id}#~' if batch else mark.id,
                              self.reader(trace, view, lead, mark, folds, batch)))
        return items

    def reader(self, trace, view, lead, mark, folds, batch):
        def entries():
            event, = read.fetch(trace, f'SELECT {read.COLUMNS} FROM events e WHERE e.id = ?', (mark.id,))
            if batch:
                return self.batch(event, view)
            fold = folds.rows.get(event.id)
            if fold is None:
                return [self.event(event, view, lead)]
            return [self.telegram(event, fold.extra['copy'], view)]
        return entries

    def event(self, event, view, lead) -> Entry:
        kind, how = event.kind, f'trace_open {event.id}'
        if kind in ('owner_message', 'telegram_in', 'assistant_text'):
            limit = REPLY if kind == 'assistant_text' else OWNER_WORDS
            if kind == 'owner_message' and event.agent_id != lead:
                limit = OTHER_AGENT
            text = cut(words_of(event, view) or event.summary, limit, how)
        elif kind == 'signoff_answered':
            text = cut(answer_of(event, view), ANSWER, how)
        elif kind == 'signoff_note':
            text = cut(note_of(event, view), OWNER_WORDS, how)
        elif kind == 'signoff_raised':
            status = event.refs.get('status')
            text = cut(event.refs.get('signoff_title') or event.summary, LINE, how)
            if status not in (None, 'ok'):
                text = f'→ {status}: {text}'
        else:
            text = cut(event.summary, LINE, how)
        return self._entry(event, view, text)

    @staticmethod
    def _entry(event, view, text, kind=None, key=None) -> Entry:
        line = entry_text(event.at, view, people(event, view), kind or event.kind, event.id, text)
        return Entry(event.ts, key or event.id, line)

    def telegram(self, event, copy, view) -> Entry:
        source, words = event, words_of(event, view)
        if not words:
            source, words = copy, words_of(copy, view)
        card = copy.refs.get('signoff_title')
        if card:
            words = f'On card "{card}": {words or event.summary}'
        return self._entry(event, view, cut(words or event.summary, OWNER_WORDS, f'trace_open {source.id}'))

    def batch(self, event, view) -> list[Entry]:
        return [self._entry(event, view, text, kind, f'{event.id}#{index:03d}')
                for index, kind, text in self.batch_lines(event, view)]

    def batch_lines(self, event, view) -> list[tuple[int, str, str]]:
        """``(place, kind, text)`` for the calls of a batch that changed something, each by its own name; the batch's own
        line when its body cannot be read."""
        parts, how = read.read_parts(event, view), f'trace_open {event.id}'
        calls = batch_calls(parts.get('input'))
        if calls is None:
            return [(0, event.kind, cut(event.summary, LINE, how))]
        status_of = batch_status(parts.get('result') or '', event.refs.get('status'))
        if status_of is None:
            return []
        found = []
        for index, (identity, name, arguments) in enumerate(calls):
            status = status_of(identity)
            if status == 'not_run':
                continue
            kind = transcripts.special_kind('qorqut', name)
            if kind == 'signoff_raised':
                if status == 'succeeded':
                    form = arguments.get('form') if isinstance(arguments.get('form'), dict) else {}
                    title = form.get('title') or arguments.get('title') or name
                    found.append((index, kind, cut(str(title), LINE, how)))
            # A message between agents is read from the message store, so it is no call here.
            elif kind == 'tool_call' and self.changes(name):
                mark = '' if status == 'succeeded' else f' → {status}'
                line = f'{name}{mark} {transcripts.key_args(arguments)}'.strip()
                found.append((index, event.kind, cut(store.one_line(line, len(line)), LINE, how)))
        return found

    def messages(self, uow, view, agents, lead, watcher_id, lo, hi) -> list[Item]:
        if lead is None:
            return []
        # A coarse bound by date, whatever form a stored time has; the exact one follows.
        first = (read.parse_ts(lo) - timedelta(days=1)).date().isoformat()
        last = (read.parse_ts(hi) + timedelta(days=2)).date().isoformat()
        rows = uow.connection.execute(
            'SELECT id, current_sender_id, current_recipient_id, created_at FROM agent_messages '
            'WHERE (current_sender_id=? OR current_recipient_id=?) AND created_at>=? AND created_at<?',
            (lead, lead, first, last)).fetchall()
        items = []
        for row in rows:
            identity, sender, recipient = row['id'], row['current_sender_id'], row['current_recipient_id']
            other = recipient if sender == lead else sender
            ts = store.norm_ts(row['created_at'])
            if other in agents and other != watcher_id and lo <= ts < hi:
                items.append(Item(ts, identity, identity, self.message(uow, view, identity, sender, recipient, ts)))
        return items

    def message(self, uow, view, identity, sender, recipient, ts):
        def entries():
            body = uow.connection.execute('SELECT body FROM agent_messages WHERE id=?', (identity,)).fetchone()['body']
            public = names(uow, [('record', identity)]).get(identity, identity)
            who = f'{view.name(sender)} → {view.name(recipient)}'
            text = cut(body, MESSAGE, 'agents_messages_list')
            return [Entry(ts, identity, entry_text(read.parse_ts(ts), view, who, 'agent_message', public, text))]
        return entries
