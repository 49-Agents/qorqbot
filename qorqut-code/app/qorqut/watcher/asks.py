"""``watcher_ask_check``: what the records show about one request of the owner, or one message of an agent to Ordubashy,
from that message until now.

The Watcher calls it before it says a request was dropped or an agent is waiting. The server looks up, the model judges:

* ``cards``: the Signoffs Ordubashy proposed in the 30 minutes after the message, in time order, then later ones that
  share a word with it, best match first; 20 in all. Each has its state and, for a send, whether it went out and ``about``:
  to whom, and what, since every send of one kind has the same title;
* ``done``: what Ordubashy did in those 30 minutes: the tool calls that changed something, chosen as the Watcher's
  timeline chooses them (``window``) and, here only, those that drop a card, and the messages sent to agents, since a
  request handed on counts as acted on. Its browser work is one line: how many actions, from when to when;
* ``held_by``: the Tasks and the reminders not yet due that share a word with it, first the Tasks Ordubashy created or
  changed in those 30 minutes, then those whose title holds one (a reminder's text is its title); an open Task gives its
  next step and, while snoozed, when it wakes; a closed Task says under ``results`` whether its results are settled;
* ``mentions``: what Ordubashy later said to the owner that shares a word with it. A statement, never proof.

``Shares a word``: a word of the message with four letters or more, or three when it is written with a capital, that is
not a common English word and not too common in the open Task titles (more than 5% of them and at least 5). Case and
accents do not count in the comparison, and a word of six letters or more is compared without its last letter, so two
spellings of a name meet. A capitalised word inside a sentence counts double when matches are ordered. A card is matched
by its title and the values of the fields it shows. An answer or a comment on a card that leaves no such word of the
owner's own is matched by the card's title.

A record the Watcher may not read is left out. Nothing is stored; ``check_receipt`` says that this run made the check. It
is bound to the internal id of the message checked, so an agent's message gives one receipt by either of its ids.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import unicodedata

from qorqut_operations.contracts import DomainError
from qorqut_operations.records import public_ids
from qorqut_operations.records.public_ids import is_public
from qorqut_operations.tasks.outcomes import SETTLED, read_items
from qorqut_operations.tasks.schema import CLOSED_STATES

from qorqut.composition.public_ids import names
from qorqut.management.identity import configured_ordubashy
from qorqut.native_chat.fresh_runs import moment, stamp
from qorqut.reminders.service import ROWS as REMINDERS
from qorqut.trace import read, store

from .promises import Promises
from .window import BATCH, LINE, Window, batch_outcomes, cut, refused_whole

LATER = timedelta(minutes=30)       # what follows a request at once
CARDS = 20
DONE = 30
HELD = 10
MENTIONS = 8
WORDS_MAX = 600
HELD_TEXT = 200
MENTION_TEXT = 300
MIN_WORD = 3
ANY_CASE = 4           # a shorter word of a request counts only when written with a capital
STEM_FROM = 6
COMMON_SHARE = 0.05
COMMON_TITLES = 5      # a word in fewer open Task titles than this is never too common
CARD_TEXT = 4000       # how much of one card's text is compared
PROPER_WEIGHT = 2
ALL_SETTLED = 'all settled'
ABOUT_TEXT = 200
ADDRESSES = ('to', 'cc', 'bcc')                                                     # an email's recipients
CHATS = (('chat_name', 'chat_id'), ('conversation_name', 'conversation_id'))        # a chat by name, else by its id
NO_NAME = '(not available)'                                                         # what a send preview shows for no name
ON_A_CARD = ('signoff_answered', 'signoff_note')
OWNER_REQUESTS = ('owner_message', 'telegram_in', 'signoff_answered', 'signoff_note')
DROPS = ('signoffs_reject', 'signoffs_input_cancel')      # what drops a card on request
FAILED = ('error', 'failed', 'not_run')                   # a call in one of these states changed no Task
# Words of three letters or more that say nothing about which record a request is about.
COMMON = frozenset('''
    all and any are ask but can day did for get got had has her him his how its let may new not now off one our out put
    say see the too two use was way who why yes you
    jan feb mar apr jun jul aug sep oct nov dec mon tue wed thu fri sat sun
    able about above after again against agreed already also although always among another anything around away back
    been before behind being below best better between both bring call called came cannot check come coming could
    does doing done down during each early either else enough even ever every everything find fine first five follow
    four from full gave get gets getting give given goes going gone good great hello help here hers high hold home
    hope hour hours however into itself just keep kind know knows last late later least leave left less lets life like
    little long look looking looks lost made make makes making many maybe mean means might mine more morning most
    move much must myself name near need needed needs never next nice night nine none nothing once only onto open
    other others ours over own part past please pretty probably quite rather ready real really right said same says
    seem seems seen send sending sends sent shall should show side since some someone something soon sorry start still
    stop such sure take taken takes tell tells than thank thanks that their theirs them then there these they thing
    things think third this those though thought three through till time times today together told tomorrow tonight
    took tried true trying turn under until upon used uses using very wait want wanted wants week weeks well went
    were what whatever when where whether which while whole whose will wish with within without won work working would
    write wrong year years yesterday your yours yourself
    '''.split())
_WORD = re.compile(r'[^\W\d_]+')
_ANSWER = re.compile(r'^— \w+ —\n', re.M)     # the Trace's line between a card as shown and the owner's answer to it
_ACCENTS = re.compile('[\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe20-\ufe2f]+')


def check_receipt(run, identity: str) -> str:
    """What shows that ``run`` checked ``identity``: the owner's request by its Trace event, or an agent's message by its
    internal id."""
    return hashlib.sha256(f'watcher-ask-check:{run["id"]}:{identity}'.encode('utf-8')).hexdigest()[:16]


def to_coordinator(message, coordinator, watcher_id) -> bool:
    """Whether a message of ``Asks.message_of`` is one to Ordubashy from an agent that is not the Watcher."""
    return message['recipient'] == coordinator and message['sender_kind'] == 'agent' and message['sender'] != watcher_id


# ----- words -----------------------------------------------------------------------------------------------------------

def _letters(text) -> str:
    """``text`` without its accents; capitals stay."""
    text = text or ''
    return text if text.isascii() else _ACCENTS.sub('', unicodedata.normalize('NFKD', text))


def _stem(word: str) -> str:
    folded = word.casefold()
    return folded[:-1] if len(folded) >= STEM_FROM else folded


def words_of(text) -> set[str]:
    """The comparable words of a record's text."""
    return {_stem(word) for word in _WORD.findall(_letters(text)) if len(word) >= MIN_WORD}


def score(words: dict[str, int], text) -> int:
    """The weight of the ``words`` that ``text`` holds; 0 when it holds none."""
    folded = _letters(text).casefold()
    # A word that is nowhere in the text is in none of its words: most texts are settled without being split.
    if not any(word in folded for word in words):
        return 0
    return sum(words[word] for word in words_of(text) & words.keys())


def message_words(text) -> dict[str, int]:
    """``{word: weight}`` for the words of a request that can tell which record it is about."""
    plain_text, found = _letters(text), {}
    for match in _WORD.finditer(plain_text):
        word = match.group()
        if len(word) < MIN_WORD or word.casefold() in COMMON or len(word) < ANY_CASE and not word[0].isupper():
            continue
        before = plain_text[:match.start()].rstrip(' \t"\'([{*_-“‘')
        inside = bool(before) and before[-1] not in '.!?\n'
        weight = PROPER_WEIGHT if inside and word[0].isupper() else 1
        key = _stem(word)
        found[key] = max(weight, found.get(key, 0))
    return found


def telling_words(words: dict[str, int], titles) -> dict[str, int]:
    """``words`` without those too common in the open Task ``titles``: in more than 5% of them and in at least 5."""
    counts = Counter(word for title in titles for word in words_of(title) & words.keys())
    return {word: weight for word, weight in words.items()
            if counts[word] < COMMON_TITLES or counts[word] <= COMMON_SHARE * len(titles)}


def card_text(preview: dict) -> str:
    """The text a card is matched by: its title and the values of its fields (recipient, subject, text)."""
    parts = [card_title(preview, '')]
    for change in preview.get('changes') or []:
        for field in (change.get('fields') or []) if isinstance(change, dict) else []:
            parts.extend(_strings(field.get('after')))
    return ' '.join(parts)[:CARD_TEXT]


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple, dict)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


def about(preview: dict) -> str | None:
    """For a card that sends something, from the fields it shows: who it goes to, the subject or file name, then the start
    of the text; None for any other card. A chat's id shows only when it has no name, and no other id or hash shows."""
    fields = {field.get('path'): field.get('after') for change in preview.get('changes') or [] if isinstance(change, dict)
              for field in change.get('fields') or []}
    recipients = [address for key in ADDRESSES for address in _strings(fields.get(key))]
    for name, identity in CHATS:
        if name in fields:
            recipients.append(str((fields[name] if fields[name] != NO_NAME else None) or fields.get(identity) or ''))
    to = ', '.join(filter(None, recipients))
    if not to:
        return None
    parts = (to, fields.get('subject') or fields.get('file_name'),
             fields.get('text') or fields.get('body') or fields.get('caption'))
    return store.one_line(' · '.join(str(part) for part in parts if part), ABOUT_TEXT)


def card_title(preview: dict, fallback: str) -> str:
    inp = preview.get('input') if isinstance(preview.get('input'), dict) else {}
    return preview.get('title') or inp.get('title') or fallback


def delivery(row) -> str | None:
    """For a card whose approval started a send: ``delivered``, ``failed`` or ``not_confirmed``; else None."""
    execution = json.loads(row['execution_json'] or '{}')
    state = execution.get('state')
    if state == 'completed':
        return 'delivered'
    if state in ('failed', 'canceled'):
        return 'failed'
    applied = json.loads(row['apply_result_json'] or 'null')
    data = applied.get('data') if isinstance(applied, dict) else None
    return 'not_confirmed' if state or isinstance(data, dict) and data.get('job_id') else None


def results(uow, task_id) -> str:
    """How the results of a Task stand: ``all settled``, ``N of M not settled`` or ``none recorded``."""
    states = [outcome['state'] for outcome in read_items(uow, task_id)]
    if not states:
        return 'none recorded'
    unsettled = sum(state not in SETTLED for state in states)
    return f'{unsettled} of {len(states)} not settled' if unsettled else ALL_SETTLED


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def task_names(tool: str, arguments) -> set[str]:
    """The Tasks that the arguments of one call name, each by the id they give."""
    if not isinstance(arguments, dict):
        return set()
    named = [arguments.get('task_id'), arguments.get('task')]
    if tool.startswith('tasks_'):
        named.append(arguments.get('id'))
    for key in ('item', 'source', 'report_task'):
        value = arguments.get(key)
        if isinstance(value, dict) and (key == 'report_task' or value.get('type') == 'task'):
            named.append(value.get('id'))
    if isinstance(arguments.get('task_ids'), list):
        named += arguments['task_ids']
    return {name for name in named if isinstance(name, str) and name}


class Acted(Window):
    """The calls ``done`` lists: those of the timeline, and those that drop a card. Such a card was raised before the
    request, so ``cards`` does not show it."""

    def changes(self, name: str) -> bool:
        return name in DROPS or super().changes(name)


class Asks:
    def __init__(self, runtime, *, window=None):
        self.runtime = runtime
        self.window = window or Window(runtime)     # the Trace reader
        self.acted = Acted(runtime, trace=self.window.trace)        # which calls count as something done
        self.promises = Promises(runtime)           # how the Watcher's own read access to a record is asked

    def when(self, text) -> str | None:
        """``2026-12-03 14:30:05 +01:00``"""
        if not text:
            return None
        local = moment(text).astimezone(self.window.trace.zone())
        return f'{local:%Y-%m-%d} {read.stamp(local)}'

    def check(self, ctx, run, record, uow) -> dict:
        """The answer for one request or one agent's message. ``ctx`` is the Watcher at Global and ``run`` its running
        run."""
        identity = configured_ordubashy(uow)
        message = self.message_of(ctx, record, uow)
        with self.window.trace.store() as trace:
            if message is None:
                event, said = self.request(trace, run, identity, record)
                checked, since, ts, shown = event.id, event.at, event.ts, {'event_id': event.id}
                answer = event.kind == 'signoff_answered'
                own = self.answered(uow, event.refs.get('signoff_id')) if answer else said
                title = str(event.refs.get('signoff_title') or '') if event.kind in ON_A_CARD else ''
            else:
                said = own = self.agents_words(run, identity, ctx.principal_id, message)
                checked, since = message['id'], moment(message['created_at'])
                ts, shown, title = store.norm_ts(message['created_at']), {}, ''
            open_titles = [row['title'] for row in uow.connection.execute(
                f"SELECT title FROM tasks WHERE status NOT IN ({','.join('?' * len(CLOSED_STATES))})", CLOSED_STATES)]
            words = telling_words(message_words(own), open_titles) or telling_words(message_words(title), open_titles)
            mentions = self.mentions(trace, identity, ts, words)
            done = self.done(ctx, trace, identity, since, uow)
            changed = self.tasks_changed(trace, identity, since, uow)
        cards = self.cards(ctx, identity, since, words, uow)
        held = self.held_by(ctx, identity, since, words, changed, uow)
        public = names(uow, [('record', card['id']) for card in cards]
                       + [('task' if 'title' in item else 'record', item['id']) for item in held])
        for item in (*cards, *held):
            name = public.get(item['id'])
            if name and is_public(name):
                item['id'] = name
        return {'message': {**shown, 'time': self.when(ts), 'text': _cut(said, WORDS_MAX)},
                'cards': cards, 'done': done, 'held_by': held, 'mentions': mentions,
                'check_receipt': check_receipt(run, checked)}

    # ----- the request ----------------------------------------------------------------------------------------------------

    def request(self, trace, run, coordinator, event_id):
        """The Trace event of the owner's request and the owner's own words in it."""
        found = read.fetch(trace, f'SELECT {read.COLUMNS} FROM events e WHERE e.id=?', (event_id,))
        if not found:
            raise DomainError('not_found', 'Nothing was checked. No message has this id: use the id in [brackets] of the '
                                           'owner\'s message to Ordubashy, or of the agent\'s message.')
        event = found[0]
        if event.kind not in OWNER_REQUESTS or event.actor != 'owner' or event.target != f'agent:{coordinator}':
            raise DomainError('validation_error', 'Nothing was checked. This event is not a message of the owner to '
                                                  'Ordubashy, nor the owner\'s answer or comment on a card of '
                                                  'Ordubashy\'s.')
        self.in_window(run, event.at)
        text = self.body(trace, event)
        if event.kind == 'signoff_answered':
            text = _ANSWER.split(text)[-1]
        return event, text.strip()

    def in_window(self, run, at) -> None:
        if at < moment(run['window_start']):
            raise DomainError('validation_error', 'Nothing was checked. This message is older than your window, which '
                                                  f'starts at {self.when(run["window_start"])}.')

    def message_of(self, ctx, record, uow):
        """The agent message that ``record`` names, by its public or internal id, when the Watcher may read it, else
        None."""
        found = public_ids.resolve(uow.connection, record)
        message = uow.connection.execute(
            'SELECT m.id,m.event_id,m.project_id,m.body,m.created_at,m.current_sender_id AS sender,'
            'm.current_recipient_id AS recipient,p.kind AS sender_kind FROM agent_messages m '
            'LEFT JOIN principals p ON p.id=m.current_sender_id WHERE m.id=?',
            (found[1] if found else record,)).fetchone()
        if message is None or self.promises.allowed(ctx, message['project_id'], 'agents_messages_list', uow) is None:
            return None
        return message

    def agents_words(self, run, coordinator, watcher_id, message) -> str:
        """The text of an agent's message to Ordubashy that the run may check."""
        if not to_coordinator(message, coordinator, watcher_id):
            raise DomainError('validation_error', 'Nothing was checked. This message is not one to Ordubashy from '
                                                  'another agent.')
        self.in_window(run, moment(message['created_at']))
        return message['body'].strip()

    @staticmethod
    def answered(uow, signoff_id) -> str:
        """The owner's own words in an answer on a card: the labels of the choices taken, the other text and the notes. The
        questions, and the words the Trace puts around an answer, are not the owner's."""
        row = uow.connection.execute('SELECT preview_json,decision_json FROM signoffs WHERE id=?', (signoff_id,)).fetchone()
        if row is None:
            return ''
        asked = json.loads(row['preview_json'] or '{}').get('input') or {}
        decision = json.loads(row['decision_json'] or '{}')
        answers = decision.get('answers') or []
        questions = {question.get('id'): question for question in asked.get('questions') or []}
        taken = [(asked, decision), *((questions.get(one.get('question_id')) or {}, one) for one in answers)]
        parts = [str(value) for value in (decision.get('draft_values') or {}).values()]
        for question, answer in taken:
            labels = {choice.get('id'): choice.get('label') or choice.get('id') for choice in question.get('choices') or []}
            parts += [str(labels.get(chosen, chosen)) for chosen in answer.get('selected_choices') or []]
            parts.append(str(answer.get('notes') or ''))
        # A questionnaire's saved note repeats its questions; its free text is in the answers above.
        if not answers and decision.get('message_id'):
            note = uow.connection.execute('SELECT body FROM signoff_notes WHERE id=?', (decision['message_id'],)).fetchone()
            parts.append(note['body'] if note else '')
        return ' '.join(part for part in parts if part)

    @staticmethod
    def body(trace, event) -> str:
        """The whole text of a message, by its own row of the text index. A row of the records producer keeps it under its
        summary line."""
        row = trace.execute('SELECT text FROM events_text WHERE rowid=?', (store.fts_rowid(event.id),)).fetchone()
        text = (row and row[0]) or ''
        if event.source.startswith('db:'):
            text = text.partition('\n')[2]
        return text or event.summary

    # ----- the records ----------------------------------------------------------------------------------------------------

    def cards(self, ctx, coordinator, since, words, uow) -> list[dict]:
        rows = uow.connection.execute(
            'SELECT id,review_project_id,operation_name,preview_json,state,decision_json,execution_json,apply_result_json,'
            'created_at FROM signoffs WHERE proposer_principal_id=? AND created_at>=? ORDER BY created_at,id',
            (coordinator, stamp(since))).fetchall()
        visible = self.readable(ctx, rows, uow)
        first, later = [], []           # (row, preview) of the first 30 minutes; (score, time, row, preview) of the others
        for row in rows:
            if row['id'] not in visible:
                continue
            preview = json.loads(row['preview_json'] or '{}')
            if moment(row['created_at']) <= since + LATER:
                first.append((row, preview))
                continue
            value = score(words, card_text(preview))
            if value:
                later.append((value, row['created_at'], row, preview))
        later.sort(key=lambda entry: entry[:2], reverse=True)
        return [self.card(row, preview) for row, preview in (first + [entry[2:] for entry in later])[:CARDS]]

    def card(self, row, preview) -> dict:
        decided = json.loads(row['decision_json'] or 'null')
        card = {'id': row['id'], 'title': _cut(card_title(preview, row['operation_name']), HELD_TEXT),
                'operation': row['operation_name'], 'state': row['state'],
                'decided': self.when(decided.get('at')) if isinstance(decided, dict) else None}
        sends = about(preview)
        if sends:
            card['about'] = sends
        sent = delivery(row)
        if sent:
            card['delivery'] = sent
        return card

    def readable(self, ctx, rows, uow) -> set[str]:
        """The ids of the cards among ``rows`` that the Watcher may read: what ``Promises.readable_signoff`` asks of one
        card, asked once for each review project, since a request may have thousands of cards after it."""
        projects = defaultdict(list)
        for row in rows:
            projects[row['review_project_id']].append(row['id'])
        signoffs, found = self.runtime.signoffs, set()
        for project_id, identities in projects.items():
            scoped = self.promises.allowed(ctx, project_id, 'signoffs_get', uow)
            if scoped is None:
                continue
            try:
                clause, params = signoffs._visibility(signoffs._context(scoped, uow), uow)
            except DomainError:
                continue
            for start in range(0, len(identities), 500):
                chunk = identities[start:start + 500]
                found.update(row[0] for row in uow.connection.execute(
                    f"SELECT s.id FROM signoffs s WHERE {clause} AND s.id IN ({','.join('?' * len(chunk))})",
                    [*params, *chunk]))
        return found

    def done(self, ctx, trace, coordinator, since, uow) -> list[str]:
        """What Ordubashy did in the 30 minutes after the request, one line each, oldest first."""
        def by_time(entry):
            return moment(entry[0])

        found = self.calls(trace, coordinator, since, uow) + self.messages_sent(ctx, coordinator, since, uow)
        browser = self.browser_work(trace, coordinator, since)
        found.sort(key=by_time)            # stable: the calls of one batch keep their order
        found = sorted(found[:DONE - len(browser)] + browser, key=by_time)
        return [f'{self.when(at)}  {line}' for at, line in found]

    def browser_work(self, trace, coordinator, since) -> list[tuple[str, str]]:
        """One ``(time, line)`` for Ordubashy's browser actions in those 30 minutes, at the first one's time, or none."""
        count, first, last = trace.execute(
            "SELECT count(*), min(ts), max(ts) FROM events WHERE kind='browser_action' AND ts>=? AND ts<=? AND agent_id=?",
            (read.utc_ts(since), read.utc_ts(since + LATER), coordinator)).fetchone()
        if not count:
            return []
        return [(first, f'browser work: {count} action{"" if count == 1 else "s"} until {self.when(last)}')]

    def later_calls(self, trace, coordinator, since):
        """The events of Ordubashy's tool calls in those 30 minutes that ``done`` reads, oldest first: each that changed
        something, and each batch."""
        for row in trace.execute(
                f"SELECT {read.COLUMNS} FROM events e WHERE e.kind='tool_call' AND e.ts>=? AND e.ts<=? AND e.agent_id=? "
                'ORDER BY e.ts, e.id', (read.utc_ts(since), read.utc_ts(since + LATER), coordinator)):
            event = read.Event(row)
            if self.acted.listed(event.refs):
                yield event

    def calls(self, trace, coordinator, since, uow) -> list[tuple[str, str]]:
        """``(time, line)`` for each tool call of Ordubashy that changed something. A card raised inside a batch is under
        ``cards``, not here."""
        view = self.window.trace.context(uow).bound(trace)
        found = []
        for event in self.later_calls(trace, coordinator, since):
            if event.refs.get('tool') == BATCH:
                lines = [text for _, kind, text in self.acted.batch_lines(event, view) if kind == event.kind]
            else:
                lines = [cut(event.summary, LINE, f'trace_open {event.id}')]
            found += [(event.ts, line) for line in lines]
            if len(found) >= DONE:
                break
        return found

    def tasks_changed(self, trace, coordinator, since, uow) -> set[str]:
        """The internal ids of the Tasks that Ordubashy's calls of those 30 minutes name, also the calls past the lines
        ``done`` shows."""
        view = self.window.trace.context(uow).bound(trace)
        found = set()
        for event in self.later_calls(trace, coordinator, since):
            for name in self.named_by(event, view):
                record = public_ids.resolve(uow.connection, name)
                found.add(record[1] if record and record[0] == 'task' else name)
        return found

    def named_by(self, event, view) -> set[str]:
        """The Tasks that one event of ``later_calls`` changed, by the ids given: the call's own, or those of the calls
        inside a batch. A call that failed or did not run names none."""
        parts = read.read_parts(event, view)
        try:
            given = json.loads(parts['input'])
        except (KeyError, TypeError, ValueError):
            given = None
        status, tool = event.refs.get('status'), event.refs.get('tool')
        if tool != BATCH:
            if status in FAILED:
                return set()
            # The Trace keeps the id it read from the call or its result, also when the body cannot be read.
            return task_names(tool, given) | task_names(tool, {'task_id': event.refs.get('task_id')})
        result = parts.get('result') or ''
        statuses = batch_outcomes(result)
        if not statuses and status != 'ok' and refused_whole(result):
            return set()
        unlisted = 'succeeded' if status == 'ok' else status       # as ``Window.batch_lines`` reads it
        try:
            calls = [(call.get('id'), str(call['operation']), call.get('arguments')) for call in given['operations']]
        except (KeyError, TypeError, AttributeError):
            return set()
        return {name for identity, operation, arguments in calls
                if statuses.get(identity, unlisted) not in FAILED and self.acted.changes(operation)
                for name in task_names(operation, arguments)}

    def messages_sent(self, ctx, coordinator, since, uow) -> list[tuple[str, str]]:
        """``(time, line)`` for each message Ordubashy sent to an agent: a request handed on counts as acted on."""
        found = []
        for row in uow.connection.execute(
                'SELECT m.project_id,m.body,m.created_at,p.display_name FROM agent_messages m '
                "JOIN principals p ON p.id=m.recipient_id AND p.kind='agent' "
                'WHERE m.sender_id=? AND m.created_at>=? ORDER BY m.event_id', (coordinator, stamp(since)[:19])):
            at = moment(row['created_at'])
            if since <= at <= since + LATER and self.promises.allowed(ctx, row['project_id'], 'agents_messages_list', uow):
                found.append((stamp(at), f'message to {row["display_name"]}: {store.one_line(row["body"], LINE)}'))
        return found

    def held_by(self, ctx, coordinator, since, words, changed, uow) -> list[dict]:
        """The open (or since closed) Tasks and the reminders not yet due that share a word: first the Tasks that
        Ordubashy created, or ``changed``, in the 30 minutes after the request; then those whose title holds a word, then
        by the score of the whole text, then by the latest change."""
        if not words:
            return []
        ranked = []             # ((acted on at once, score of the title, whole score, last change), row, is a Task)

        def rank(row, title, text, task, acted=False):
            value = score(words, text)
            if value:
                ranked.append(((acted, score(words, title), value, row['updated_at']), row, task))

        for row in uow.connection.execute(
                'SELECT id,title,status,due,updated_at,fields_json,snoozed_until,created_by,created_at FROM tasks '
                f"WHERE status NOT IN ({','.join('?' * len(CLOSED_STATES))}) OR updated_at>=?",
                (*CLOSED_STATES, stamp(since))):
            held = json.loads(row['fields_json'] or '{}').get('$task') or {}
            text = ' '.join([row['title'], *(str(held.get(key) or '')
                                             for key in ('overview', 'status_line', 'next_step'))])
            made = row['created_by'] == coordinator and since <= moment(row['created_at']) <= since + LATER
            rank(row, row['title'], text, True, made or row['id'] in changed)
        if self.promises.allowed(ctx, None, 'schedules_get', uow):      # the Watcher reads reminders at Global
            for row in uow.connection.execute(f"SELECT * FROM ({REMINDERS}) WHERE state='scheduled'"):
                rank(row, row['text'], row['text'], False)

        found = []
        for _, row, task in sorted(ranked, key=lambda entry: entry[0], reverse=True):
            if task:
                seen = self.promises.task(ctx, row['id'], uow)
                if seen is None or seen[1] and moment(seen[1]) < since:     # unreadable, or closed before the request
                    continue
                item = {'id': row['id'], 'title': _cut(row['title'], HELD_TEXT), 'status': row['status'], 'due': row['due']}
                if row['status'] in CLOSED_STATES:
                    item['results'] = results(uow, row['id'])
                else:
                    item.update(self.ahead(row))
            else:
                item = {'id': row['id'], 'text': _cut(row['text'], HELD_TEXT), 'status': row['state'],
                        'due': self.when(row['next_at'])}
            item['last_change'] = self.when(row['updated_at'])
            found.append(item)
            if len(found) == HELD:
                break
        return found

    def ahead(self, row) -> dict:
        """What an open Task will do next: its next step and, while it is snoozed, when it wakes."""
        found = {}
        step = str((json.loads(row['fields_json'] or '{}').get('$task') or {}).get('next_step') or '').strip()
        if step:
            found['next_step'] = _cut(step, HELD_TEXT)
        if row['snoozed_until'] and moment(row['snoozed_until']) > datetime.now(timezone.utc):
            found['snoozed_until'] = self.when(row['snoozed_until'])
        return found

    def mentions(self, trace, coordinator, since, words) -> list[dict]:
        """The newest messages of Ordubashy to the owner after the request that share a word with it."""
        found = []
        if not words:
            return found
        # Driven by the time index; each text is one lookup in the text index, so the whole index is never read.
        for row in trace.execute(
                f"SELECT {read.COLUMNS} FROM events e WHERE e.kind='assistant_text' AND e.ts>? AND e.agent_id=? "
                'ORDER BY e.ts DESC, e.id DESC', (since, coordinator)):
            event = read.Event(row)
            text = self.body(trace, event)
            if score(words, text):
                found.append({'event_id': event.id, 'time': self.when(event.ts), 'text': _cut(text, MENTION_TEXT)})
                if len(found) == MENTIONS:
                    break
        return found


__all__ = ['ALL_SETTLED', 'Asks', 'about', 'card_text', 'check_receipt', 'message_words', 'results', 'score',
           'telling_words', 'to_coordinator', 'words_of']
