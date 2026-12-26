"""``watcher_window_read``: the running run's whole window as one compact timeline, served by the host page by page.

The server chooses what belongs, cuts each entry to its length and pages in time order, oldest first, so the Watcher
neither filters nor decides when it has read enough: only the last page carries ``window_receipt``, which
``watcher_report_send`` asks for.

What the timeline holds, and nothing else (no thinking, reads, nudges, inbox events, sessions or handoffs):

- the owner to Ordubashy: ``owner_message`` and ``telegram_in``, 2,000 characters; a Telegram message and its copy in the
  session are one entry;
- ``signoff_answered`` on a card of Ordubashy's: the card's title, the choice and the owner's words, 700;
- ``signoff_note`` on a card of Ordubashy's, what the owner wrote on it without deciding: the card's title and the owner's
  words, 2,000; a Telegram reply saved as a note is this one entry;
- Ordubashy's ``assistant_text``, 700;
- ``signoff_raised`` by Ordubashy, the title, 200; ``signoff_outcome`` on his cards, one line, 200;
- messages between Ordubashy and another agent, 500. They come from the store's ``agent_messages``, not from the Trace;
  the Watcher's own and a human sender's are left out (the owner's words come from the Trace);
- ``owner_interrupt`` to him, one line;
- Ordubashy's tool calls that change something, one line each, 200. A call inside ``operations_batch`` is opened from the
  batch's body and counts by its own name;
- the owner to any other agent: ``owner_message``, 300. What a session is handed is recorded as the owner's whoever wrote
  it, so the messages its manager sent it are left out (``read.message_sender``; for Codex ``codex_manager_words``).

An entry reads "time  names  kind  [id]  text". A cut one ends with "… (trace_open <id>)", a cut message with
"… (agents_messages_list)", whose id is the message's public id.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
from typing import Callable

from qorqut_operations.contracts import DomainError

from qorqut.composition.public_ids import names
from qorqut.management.identity import configured_ordubashy
from qorqut.sessions.schema import SESSIONS
from qorqut.sessions.service import Sessions
from qorqut.trace import read, store, transcripts
from qorqut.trace.tools import Trace

OWNER_WORDS, ANSWER, REPLY, MESSAGE, OTHER_AGENT, LINE = 2000, 700, 700, 500, 300, 200

BATCH = 'operations_batch'
# Tool calls the timeline never lists: each is bookkeeping or a wait, or (Signoffs) is shown by the card's own events.
UNLISTED_CALLS = ('inbox_', 'signoffs_', 'compaction_', 'sessions_wait')
TRACE_KINDS = ('owner_message', 'telegram_in', 'signoff_answered', 'signoff_note', 'assistant_text', 'signoff_raised',
               'signoff_outcome', 'owner_interrupt', 'tool_call')
VERDICTS = {'respond': 'answered', 'approve': 'approved', 'reject': 'rejected'}
MANAGER_WORDS = Sessions.wording('').strip()       # how a later message of a session's manager begins
RECEIPT_PREFIX = 'qorqut-watcher-window'
START_AGAIN = 'Call watcher_window_read without a cursor to start again'


def window_receipt(run) -> str:
    """What the last page of a run's window returns and its report gives back. It is bound to the run, its attempt and its
    window end, so another run's receipt, or an earlier attempt's, is not this one's."""
    text = f"{RECEIPT_PREFIX}:{run['id']}:{run['attempts']}:{run['window_end']}"
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


@dataclass
class Entry:
    ts: str          # the stored form of its time, what the page order compares
    key: str         # unique among the entries of one time
    text: str


@dataclass
class Item:
    """One place in the window's order. Its entries are read only when a page reaches it: none for a batch that changed
    nothing, several for one that did."""
    ts: str
    key: str
    last_key: str                              # not below the key of any entry it can yield
    entries: Callable[[], 'list[Entry]']


@dataclass
class Mark:
    """What the window's order needs of a Trace event; its summary and body are read only for the page that shows it."""
    id: str
    ts: str
    kind: str
    agent_id: 'str | None'
    refs: dict
    at: datetime


def cut(text, limit, how) -> str:
    """``text`` within ``limit`` characters; a cut one says how to read the rest."""
    text = (text or '').strip()
    return text if len(text) <= limit else f'{text[:limit].rstrip()}… ({how})'


def entry_text(moment, view, who, kind, identity, text) -> str:
    """One entry as it is shown. A text of several lines goes under its head."""
    head = f'{read.stamp(moment.astimezone(view.zone))}  {who}  {kind}  [{identity}]'
    return f'{head}\n{read.indent(text)}' if '\n' in text else f'{head}  {text}'


def people(event, view) -> str:
    return ' → '.join(name for name in (read.who(event.actor, view), read.who(event.target, view)) if name)


def words_of(event, view) -> str | None:
    """The whole text of a message or reply. A row of the records producer keeps it under its summary line."""
    text = read.read_parts(event, view).get('text')
    if event.source.startswith('db:'):
        return text.split('\n', 1)[1] if text and '\n' in text else None
    return text


def answer_of(event, view) -> str:
    """A decision on a card: its title, then what follows "— answered —" in the record: the choice and the owner's words."""
    kind = event.refs.get('decision_kind')
    _, found, answer = (words_of(event, view) or '').rpartition(f'— {VERDICTS.get(kind, kind)} —\n')
    if not found:
        answer = event.summary.partition(' → ')[2]
    return f'"{read.card_title(event, None)}": {answer.strip()}'


def note_of(event, view) -> str:
    """An owner's note on a card: its title, then the words."""
    words = words_of(event, view) or event.summary
    return f'"{read.card_title(event, None)}": {words.strip()}'


def batch_outcomes(result: str) -> dict:
    """``{entry id: status}`` from the lead of a batch's result (``operation_statuses``), which a cut result still has."""
    found = transcripts.OUTCOME_PREFIX_RE.match(result)
    if not found or found[1] != 'operation_statuses':
        return {}
    try:
        rows, _ = json.JSONDecoder().raw_decode(result, found.end())
    except ValueError:
        return {}
    return {row.get('id'): row.get('status') for row in rows if isinstance(row, dict)} if isinstance(rows, list) else {}


def refused_whole(result: str) -> bool:
    """Whether a batch's result is a refusal of the batch itself, so that no call inside it ran."""
    try:
        found = json.loads(result)
    except ValueError:
        return False
    return isinstance(found, dict) and found.get('status') == 'error' and not found.get('operation_statuses')


class Window:
    """``Window(runtime).page(run, watcher_id, cursor, uow)``. ``trace`` is the Trace reader (its store, zone and bodies);
    by default the runtime's own, opened as the Trace tools open it."""

    def __init__(self, runtime, *, trace=None):
        self.runtime = runtime
        self.trace = trace or Trace(runtime)

    def changes(self, name: str) -> bool:
        """Whether a call of this operation is listed: the catalog knows it, it is not a read, and it is not bookkeeping."""
        registry = self.runtime.application.registry
        return (name != BATCH and not name.startswith(UNLISTED_CALLS) and registry.known(name)
                and registry.metadata(name).effect_kind != 'read')

    def listed(self, refs: dict) -> bool:
        """Whether a ``tool_call`` event is a call of ours that is listed, or a batch, which may hold such calls."""
        name = str(refs.get('tool') or '')
        return refs.get('server') in transcripts.LOCAL_SERVERS and (name == BATCH or self.changes(name))

    # ----- one page ---------------------------------------------------------------------------------------------------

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
            for item in sorted(items, key=lambda found: (found.ts, found.key)):
                if after is not None and (item.ts, item.last_key) <= after:
                    continue
                for entry in item.entries():
                    if after is not None and (entry.ts, entry.key) <= after:
                        continue
                    moment = read.parse_ts(entry.ts)
                    day = moment.astimezone(view.zone).date()
                    block = entry.text if day == last_day else f'{read.day_heading(moment, view)}\n{entry.text}'
                    if blocks and used + read.cost(block) + 2 > budget:
                        more = True
                        break
                    blocks.append(block)
                    used += read.cost(block) + 2
                    last_day, position = day, (entry.ts, entry.key)
                if more:
                    break
        result = {**Trace.shown(view, read.parse_ts(lo), read.parse_ts(hi), None, agents), 'entries': len(blocks),
                  'report': '\n'.join(blocks) or 'No entries in this window.'}
        if more:
            result['next_cursor'] = read.encode_cursor(tag, *position)
        else:
            result['window_receipt'] = window_receipt(run)
        return result

    # ----- the Trace --------------------------------------------------------------------------------------------------

    def codex_manager_words(self, uow, trace, found) -> set:
        """The ids among ``found`` of the ``owner_message`` events that hand a Codex session its manager's words. Codex keeps no
        uuid of ours on a message, so its place and text tell: the first of a conversation, or one that says so."""
        sessions = {row['id'] for row in uow.connection.execute(f"SELECT id FROM {SESSIONS} WHERE client='codex'")}
        ids = [mark.id for mark in found if mark.kind == 'owner_message' and mark.agent_id in sessions]
        if not ids:
            return set()
        opening = ("json_extract(e.refs_json, '$.native_input_id') IS NULL AND NOT EXISTS (SELECT 1 FROM events f WHERE "
                   "f.kind = 'owner_message' AND f.agent_id = e.agent_id AND f.conversation_id IS e.conversation_id "
                   'AND (f.ts, f.id) < (e.ts, e.id))')
        return {row[0] for row in trace.execute(
            f'SELECT e.id FROM events e WHERE e.id IN ({read.marks(ids)}) AND (e.summary LIKE ? OR ({opening}))',
            (*ids, MANAGER_WORDS + '%'))}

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
        # A Telegram reply on a card carries no Telegram message id in the session: its saved note pairs the two. Where
        # the note is in the window, its entry, which names the card, stands for the reply and the copy.
        notes = {mark.refs.get('note_id') for mark in found if mark.kind == 'signoff_note'} - {None}
        replies = {mark.refs.get('signoff_note_id') for mark in found if mark.kind == 'telegram_in'} - {None}
        folds.consumed.update(
            mark.id for mark in found
            if (mark.kind == 'telegram_in' and mark.refs.get('signoff_note_id') in notes)
            or (mark.kind == 'owner_message' and mark.agent_id == lead and mark.refs.get('signoff_note_id') in notes | replies))
        others = self.codex_manager_words(uow, trace, found)
        items = []
        for mark in found:
            if mark.id in folds.consumed or mark.id in others or view.sender(mark):
                continue
            batch = False
            if mark.kind == 'tool_call':
                if not self.listed(mark.refs):
                    continue
                batch = mark.refs.get('tool') == BATCH
            items.append(Item(mark.ts, mark.id, f'{mark.id}#~' if batch else mark.id,
                              self.reader(trace, view, lead, mark, folds, batch)))
        return items

    def reader(self, trace, view, lead, mark, folds, batch):
        def entries():
            event, = read.fetch(trace, f'SELECT {read.COLUMNS} FROM events e WHERE e.id = ?', (mark.id,))
            if batch:
                return self.batch(event, view)
            row = folds.rows.get(event.id)
            if row is not None:
                return [self.telegram(event, row.extra['copy'], view)]
            return [self.event(event, view, lead)]
        return entries

    def event(self, event, view, lead) -> Entry:
        how = f'trace_open {event.id}'
        if event.kind == 'owner_message':
            text = cut(words_of(event, view) or event.summary,
                       OWNER_WORDS if event.agent_id == lead else OTHER_AGENT, how)
        elif event.kind == 'telegram_in':
            text = cut(words_of(event, view) or event.summary, OWNER_WORDS, how)
        elif event.kind == 'assistant_text':
            text = cut(words_of(event, view) or event.summary, REPLY, how)
        elif event.kind == 'signoff_answered':
            text = cut(answer_of(event, view), ANSWER, how)
        elif event.kind == 'signoff_note':
            text = cut(note_of(event, view), OWNER_WORDS, how)
        elif event.kind == 'signoff_raised':
            status = event.refs.get('status')
            text = cut(event.refs.get('signoff_title') or event.summary, LINE, how)
            if status not in (None, 'ok'):
                text = f'→ {status}: {text}'
        else:
            text = cut(event.summary, LINE, how)
        return Entry(event.ts, event.id, entry_text(event.at, view, people(event, view), event.kind, event.id, text))

    def telegram(self, event, copy, view) -> Entry:
        """An owner Telegram message and its copy in the session, at the time it arrived."""
        source, words = event, words_of(event, view)
        if not words:
            source, words = copy, words_of(copy, view)
        card = copy.refs.get('signoff_title')
        if card:
            words = f'On card "{card}": {words or event.summary}'
        text = cut(words or event.summary, OWNER_WORDS, f'trace_open {source.id}')
        return Entry(event.ts, event.id, entry_text(event.at, view, people(event, view), event.kind, event.id, text))

    def batch(self, event, view) -> list[Entry]:
        """The entries of one batch call (``batch_lines``)."""
        return [Entry(event.ts, f'{event.id}#{index:03d}',
                      entry_text(event.at, view, people(event, view), kind, event.id, text))
                for index, kind, text in self.batch_lines(event, view)]

    def batch_lines(self, event, view) -> list[tuple[int, str, str]]:
        """``(place in the batch, kind, text)`` for the calls inside one batch that changed something, each by its own name;
        the batch's own line when its body cannot be read. A call that did not run is left out, and one that did not
        succeed is marked."""
        parts, how = read.read_parts(event, view), f'trace_open {event.id}'
        try:
            calls = [(call.get('id'), str(call['operation']), call.get('arguments') or {})
                     for call in json.loads(parts['input'])['operations']]
        except (KeyError, TypeError, ValueError, AttributeError):
            return [(0, event.kind, cut(event.summary, LINE, how))]
        result = parts.get('result') or ''
        statuses, overall = batch_outcomes(result), event.refs.get('status')
        if not statuses and overall != 'ok' and refused_whole(result):
            return []
        unlisted = 'succeeded' if overall == 'ok' else overall      # what stands for a call the result says nothing of
        found = []
        for index, (identity, name, arguments) in enumerate(calls):
            status = statuses.get(identity, unlisted)
            kind = transcripts.special_kind('qorqut', name)
            if status == 'not_run':
                continue
            if kind == 'signoff_raised':
                if status == 'succeeded':
                    form = arguments.get('form') if isinstance(arguments.get('form'), dict) else {}
                    title = form.get('title') or arguments.get('title') or name
                    found.append((index, kind, cut(str(title), LINE, how)))
            elif kind == 'tool_call' and self.changes(name):
                # A message one agent sends another is read from the message store, so it is not a call here.
                mark = '' if status == 'succeeded' else f' → {status}'
                line = f'{name}{mark} {transcripts.key_args(arguments)}'.strip()
                found.append((index, event.kind, cut(store.one_line(line, len(line)), LINE, how)))
        return found

    # ----- the messages between agents --------------------------------------------------------------------------------

    def messages(self, uow, view, agents, lead, watcher_id, lo, hi) -> list[Item]:
        """Every message between Ordubashy and another agent, the Watcher aside, created inside the window."""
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


__all__ = ['START_AGAIN', 'Window', 'window_receipt']
