"""``watcher_ask_check``: what the records show about one request of the owner, or one agent's message to Ordubashy, from
that message on. The server looks up and the model judges; nothing is stored, and records the Watcher may not read are
left out.

Records are matched by shared words: not common English, not too frequent in open Task titles, without case or accents,
long ones without their last letter so two spellings of a name meet.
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
from qorqut_operations.tasks.outcomes import SETTLED, read_items
from qorqut_operations.tasks.schema import CLOSED_STATES

from qorqut.composition.public_ids import names
from qorqut.management.identity import configured_ordubashy
from qorqut.native_chat.fresh_runs import moment, stamp
from qorqut.reminders.service import ROWS as REMINDERS
from qorqut.trace import read, store

from .promises import Promises
from .window import BATCH, LINE, Window, batch_calls, batch_status, cut

LATER = timedelta(minutes=30)       # what follows a request at once
CARDS, DONE, HELD, MENTIONS = 20, 30, 10, 8
WORDS_MAX, HELD_TEXT, MENTION_TEXT, ABOUT_TEXT = 600, 200, 300, 200
MIN_WORD = 3
ANY_CASE = 4           # a shorter word of a request counts only when written with a capital
STEM_FROM = 6
COMMON_SHARE = 0.05
COMMON_TITLES = 5      # a word in fewer open Task titles than this is never too common
CARD_TEXT = 4000       # how much of one card's text is compared
PROPER_WEIGHT = 2
ALL_SETTLED = 'all settled'
ADDRESSES = ('to', 'cc', 'bcc')
CHATS = (('chat_name', 'chat_id'), ('conversation_name', 'conversation_id'))        # by name, else by id
NO_NAME = '(not available)'                                                         # a send preview's "no name"
ON_A_CARD = ('signoff_answered', 'signoff_note')
OWNER_REQUESTS = ('owner_message', 'telegram_in', *ON_A_CARD)
DROPS = ('signoffs_reject', 'signoffs_input_cancel')      # what drops a card on request
FAILED = ('error', 'failed', 'not_run')                   # a call in one of these states changed no Task
NOTHING = 'Nothing was checked. '
COMMON = frozenset('''
    able about above after again against agreed all already also although always among and another any anything apr are
    around ask aug away back been before behind being below best better between both bring but call called came can
    cannot check come coming could day dec did does doing done down during each early either else enough even ever every
    everything feb find fine first five follow for four fri from full gave get gets getting give given goes going gone good
    got great had has hello help her here hers high him his hold home hope hour hours how however into its itself jan
    jul jun just keep kind know knows last late later least leave left less let lets life like little long look looking
    looks lost made make makes making many mar may maybe mean means might mine mon more morning most move much must
    myself name near need needed needs never new next nice night nine none not nothing nov now oct off once one only
    onto open other others our ours out over own part past please pretty probably put quite rather ready real really
    right said same sat say says see seem seems seen send sending sends sent sep shall should show side since some
    someone something soon sorry start still stop such sun sure take taken takes tell tells than thank thanks that the
    their theirs them then there these they thing things think third this those though thought three through thu till
    time times today together told tomorrow tonight too took tried true trying tue turn two under until upon use used
    uses using very wait want wanted wants was way wed week weeks well went were what whatever when where whether which
    while who whole whose why will wish with within without won work working would write wrong year years yes yesterday
    you your yours yourself
    '''.split())
_WORD = re.compile(r'[^\W\d_]+')
_ANSWER = re.compile(r'^— \w+ —\n', re.M)     # the Trace's line between a card as shown and the owner's answer
_ACCENTS = re.compile('[\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe20-\ufe2f]+')


def check_receipt(run, identity: str) -> str:
    """Shows that ``run`` checked ``identity``: a Trace event, or an agent message by its internal id."""
    return hashlib.sha256(f'watcher-ask-check:{run["id"]}:{identity}'.encode('utf-8')).hexdigest()[:16]


def to_coordinator(message, coordinator, watcher_id) -> bool:
    return (message['recipient'] == coordinator and message['sender_kind'] == 'agent'
            and message['sender'] != watcher_id)


def _letters(text) -> str:
    """Without accents; capitals stay."""
    text = text or ''
    return text if text.isascii() else _ACCENTS.sub('', unicodedata.normalize('NFKD', text))


def _stem(word: str) -> str:
    folded = word.casefold()
    return folded[:-1] if len(folded) >= STEM_FROM else folded


def words_of(text) -> set[str]:
    return {_stem(word) for word in _WORD.findall(_letters(text)) if len(word) >= MIN_WORD}


def score(words: dict[str, int], text) -> int:
    folded = _letters(text).casefold()
    # A word nowhere in the text is in none of its words: most texts are settled without being split.
    if all(word not in folded for word in words):
        return 0
    return sum(words[word] for word in words_of(text) & words.keys())


def message_words(text) -> dict[str, int]:
    """``{word: weight}``; a capitalised word inside a sentence weighs double."""
    letters, found = _letters(text), {}
    for match in _WORD.finditer(letters):
        word = match[0]
        capital = word[0].isupper()
        if len(word) < MIN_WORD or word.casefold() in COMMON or len(word) < ANY_CASE and not capital:
            continue
        before = letters[:match.start()].rstrip(' \t"\'([{*_-“‘')
        inside = capital and before and before[-1] not in '.!?\n'
        key = _stem(word)
        found[key] = max(PROPER_WEIGHT if inside else 1, found.get(key, 0))
    return found


def telling_words(words: dict[str, int], titles) -> dict[str, int]:
    counts = Counter(word for title in titles for word in words_of(title) & words.keys())
    limit = COMMON_SHARE * len(titles)
    return {word: weight for word, weight in words.items() if counts[word] < COMMON_TITLES or counts[word] <= limit}


def _changed_fields(preview):
    for change in preview.get('changes') or []:
        if isinstance(change, dict):
            yield from change.get('fields') or []


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple, dict)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


def card_title(preview: dict, fallback: str) -> str:
    form = preview.get('input') if isinstance(preview.get('input'), dict) else {}
    return preview.get('title') or form.get('title') or fallback


def card_text(preview: dict) -> str:
    parts = [card_title(preview, '')]
    for field in _changed_fields(preview):
        parts.extend(_strings(field.get('after')))
    return ' '.join(parts)[:CARD_TEXT]


def about(preview: dict) -> str | None:
    """For a card that sends something: to whom, the subject or file name, the start of the text; else None."""
    fields = {field.get('path'): field.get('after') for field in _changed_fields(preview)}
    recipients = [address for key in ADDRESSES for address in _strings(fields.get(key))]
    for name, identity in CHATS:
        if name in fields:
            known = fields[name] if fields[name] != NO_NAME else None
            recipients.append(str(known or fields.get(identity) or ''))
    to = ', '.join(filter(None, recipients))
    if not to:
        return None
    parts = (to, fields.get('subject') or fields.get('file_name'),
             fields.get('text') or fields.get('body') or fields.get('caption'))
    return store.one_line(' · '.join(str(part) for part in parts if part), ABOUT_TEXT)


def delivery(row) -> str | None:
    state = json.loads(row['execution_json'] or '{}').get('state')
    if state == 'completed':
        return 'delivered'
    if state in ('failed', 'canceled'):
        return 'failed'
    applied = json.loads(row['apply_result_json'] or 'null')
    data = applied.get('data') if isinstance(applied, dict) else None
    return 'not_confirmed' if state or isinstance(data, dict) and data.get('job_id') else None


def results(uow, task_id) -> str:
    states = [outcome['state'] for outcome in read_items(uow, task_id)]
    if not states:
        return 'none recorded'
    open_count = sum(state not in SETTLED for state in states)
    return f'{open_count} of {len(states)} not settled' if open_count else ALL_SETTLED


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _held_fields(row) -> dict:
    return json.loads(row['fields_json'] or '{}').get('$task') or {}


def task_names(tool: str, arguments) -> set[str]:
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
    """The calls ``done`` lists: the timeline's, and those that drop a card (such a card was raised before the request,
    so ``cards`` does not show it)."""

    def changes(self, name: str) -> bool:
        return name in DROPS or super().changes(name)


class Asks:
    def __init__(self, runtime, *, window=None):
        self.runtime = runtime
        self.window = window or Window(runtime)
        self.acted = Acted(runtime, trace=self.window.trace)
        self.promises = Promises(runtime)           # how the Watcher's own read access to a record is asked

    def when(self, text) -> str | None:
        """``2026-12-03 14:30:05 +01:00``"""
        if not text:
            return None
        local = moment(text).astimezone(self.window.trace.zone())
        return f'{local:%Y-%m-%d} {read.stamp(local)}'

    def check(self, ctx, run, record, uow) -> dict:
        """``ctx`` is the Watcher at Global and ``run`` its running run."""
        lead = configured_ordubashy(uow)
        message = self.message_of(ctx, record, uow)
        with self.window.trace.store() as trace:
            if message is None:
                event, said = self.request(trace, run, lead, record)
                checked, since, ts, head = event.id, event.at, event.ts, {'event_id': event.id}
                own = self.answered(uow, event.refs.get('signoff_id')) if event.kind == 'signoff_answered' else said
                title = str(event.refs.get('signoff_title') or '') if event.kind in ON_A_CARD else ''
            else:
                said = own = self.agents_words(run, lead, ctx.principal_id, message)
                checked, since = message['id'], moment(message['created_at'])
                ts, head, title = store.norm_ts(message['created_at']), {}, ''
            open_titles = [row['title'] for row in uow.connection.execute(
                f"SELECT title FROM tasks WHERE status NOT IN ({','.join('?' * len(CLOSED_STATES))})", CLOSED_STATES)]
            # An answer that leaves no word of the owner's own is matched by the card's title.
            words = telling_words(message_words(own), open_titles) or telling_words(message_words(title), open_titles)
            mentions = self.mentions(trace, lead, ts, words)
            done = self.done(ctx, trace, lead, since, uow)
            changed = self.tasks_changed(trace, lead, since, uow)
        cards = self.cards(ctx, lead, since, words, uow)
        held = self.held_by(ctx, lead, since, words, changed, uow)
        public = names(uow, [('record', card['id']) for card in cards]
                       + [('task' if 'title' in item else 'record', item['id']) for item in held])
        for item in (*cards, *held):
            name = public.get(item['id'])
            if name and public_ids.is_public(name):
                item['id'] = name
        return {'message': {**head, 'time': self.when(ts), 'text': _cut(said, WORDS_MAX)},
                'cards': cards, 'done': done, 'held_by': held, 'mentions': mentions,
                'check_receipt': check_receipt(run, checked)}

    def request(self, trace, run, coordinator, event_id):
        """``(Trace event of the owner's request, the owner's own words in it)``."""
        found = read.fetch(trace, f'SELECT {read.COLUMNS} FROM events e WHERE e.id=?', (event_id,))
        if not found:
            raise DomainError('not_found', NOTHING + "No message has this id: use the id in [brackets] of the owner's "
                                           "message to Ordubashy, or of the agent's message.")
        event = found[0]
        if event.kind not in OWNER_REQUESTS or event.actor != 'owner' or event.target != f'agent:{coordinator}':
            raise DomainError('validation_error', NOTHING + 'This event is not a message of the owner to Ordubashy, nor '
                                                  "the owner's answer or comment on a card of Ordubashy's.")
        self.in_window(run, event.at)
        text = self.body(trace, event)
        if event.kind == 'signoff_answered':
            text = _ANSWER.split(text)[-1]
        return event, text.strip()

    def in_window(self, run, at) -> None:
        if at < moment(run['window_start']):
            raise DomainError('validation_error', NOTHING + 'This message is older than your window, which starts at '
                                                  f'{self.when(run["window_start"])}.')

    def message_of(self, ctx, record, uow):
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
        if not to_coordinator(message, coordinator, watcher_id):
            raise DomainError('validation_error', NOTHING + 'This message is not one to Ordubashy from another agent.')
        self.in_window(run, moment(message['created_at']))
        return message['body'].strip()

    @staticmethod
    def answered(uow, signoff_id) -> str:
        """Only the owner's own words in an answer on a card: chosen labels, other text and notes."""
        row = uow.connection.execute('SELECT preview_json,decision_json FROM signoffs WHERE id=?',
                                     (signoff_id,)).fetchone()
        if row is None:
            return ''
        form = json.loads(row['preview_json'] or '{}').get('input') or {}
        decision = json.loads(row['decision_json'] or '{}')
        answers = decision.get('answers') or []
        questions = {question.get('id'): question for question in form.get('questions') or []}
        parts = [str(value) for value in (decision.get('draft_values') or {}).values()]
        pairs = [(form, decision), *((questions.get(one.get('question_id')) or {}, one) for one in answers)]
        for question, answer in pairs:
            labels = {choice.get('id'): choice.get('label') or choice.get('id')
                      for choice in question.get('choices') or []}
            parts += [str(labels.get(chosen, chosen)) for chosen in answer.get('selected_choices') or []]
            parts.append(str(answer.get('notes') or ''))
        # A questionnaire's saved note repeats its questions; its free text is in the answers above.
        if not answers and decision.get('message_id'):
            note = uow.connection.execute('SELECT body FROM signoff_notes WHERE id=?',
                                          (decision['message_id'],)).fetchone()
            if note:
                parts.append(note['body'])
        return ' '.join(filter(None, parts))

    @staticmethod
    def body(trace, event) -> str:
        row = trace.execute('SELECT text FROM events_text WHERE rowid=?', (store.fts_rowid(event.id),)).fetchone()
        text = (row and row[0]) or ''
        if event.source.startswith('db:'):
            text = text.partition('\n')[2]
        return text or event.summary

    def cards(self, ctx, coordinator, since, words, uow) -> list[dict]:
        """Those of the first 30 minutes in time order, then later ones that share a word, best first."""
        rows = uow.connection.execute(
            'SELECT id,review_project_id,operation_name,preview_json,state,decision_json,execution_json,apply_result_json,'
            'created_at FROM signoffs WHERE proposer_principal_id=? AND created_at>=? ORDER BY created_at,id',
            (coordinator, stamp(since))).fetchall()
        visible = self.readable(ctx, rows, uow)
        soon, later = [], []
        for row in rows:
            if row['id'] not in visible:
                continue
            preview = json.loads(row['preview_json'] or '{}')
            if moment(row['created_at']) <= since + LATER:
                soon.append((row, preview))
            elif value := score(words, card_text(preview)):
                later.append((value, row['created_at'], row, preview))
        later.sort(key=lambda found: found[:2], reverse=True)
        chosen = soon + [found[2:] for found in later]
        return [self.card(row, preview) for row, preview in chosen[:CARDS]]

    def card(self, row, preview) -> dict:
        decided = json.loads(row['decision_json'] or 'null')
        card = {'id': row['id'], 'title': _cut(card_title(preview, row['operation_name']), HELD_TEXT),
                'operation': row['operation_name'], 'state': row['state'],
                'decided': self.when(decided.get('at')) if isinstance(decided, dict) else None}
        for key, value in (('about', about(preview)), ('delivery', delivery(row))):
            if value:
                card[key] = value
        return card

    def readable(self, ctx, rows, uow) -> set[str]:
        """``Promises.readable_signoff`` for many cards, asked once per review project."""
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
        def at(entry):
            return moment(entry[0])

        found = self.calls(trace, coordinator, since, uow) + self.messages_sent(ctx, coordinator, since, uow)
        browser = self.browser_work(trace, coordinator, since)
        found.sort(key=at)            # stable: the calls of one batch keep their order
        kept = sorted(found[:DONE - len(browser)] + browser, key=at)
        return [f'{self.when(time)}  {line}' for time, line in kept]

    def browser_work(self, trace, coordinator, since) -> list[tuple[str, str]]:
        count, first, last = trace.execute(
            "SELECT count(*), min(ts), max(ts) FROM events WHERE kind='browser_action' AND ts>=? AND ts<=? AND agent_id=?",
            (read.utc_ts(since), read.utc_ts(since + LATER), coordinator)).fetchone()
        if not count:
            return []
        return [(first, f'browser work: {count} action{"" if count == 1 else "s"} until {self.when(last)}')]

    def later_calls(self, trace, coordinator, since):
        """Ordubashy's calls of those 30 minutes that changed something, and each batch, oldest first."""
        rows = trace.execute(
            f"SELECT {read.COLUMNS} FROM events e WHERE e.kind='tool_call' AND e.ts>=? AND e.ts<=? AND e.agent_id=? "
            'ORDER BY e.ts, e.id', (read.utc_ts(since), read.utc_ts(since + LATER), coordinator))
        for row in rows:
            event = read.Event(row)
            if self.acted.listed(event.refs):
                yield event

    def calls(self, trace, coordinator, since, uow) -> list[tuple[str, str]]:
        """``(time, line)``; a card raised inside a batch is under ``cards``, not here."""
        view = self.window.trace.context(uow).bound(trace)
        found = []
        for event in self.later_calls(trace, coordinator, since):
            if event.refs.get('tool') == BATCH:
                lines = [text for _, kind, text in self.acted.batch_lines(event, view) if kind == event.kind]
            else:
                lines = [cut(event.summary, LINE, f'trace_open {event.id}')]
            found.extend((event.ts, line) for line in lines)
            if len(found) >= DONE:
                break
        return found

    def tasks_changed(self, trace, coordinator, since, uow) -> set[str]:
        """Internal ids of the Tasks those calls name, also the calls past the lines ``done`` shows."""
        view = self.window.trace.context(uow).bound(trace)
        found = set()
        for event in self.later_calls(trace, coordinator, since):
            for name in self.named_by(event, view):
                record = public_ids.resolve(uow.connection, name)
                found.add(record[1] if record and record[0] == 'task' else name)
        return found

    def named_by(self, event, view) -> set[str]:
        """The Tasks one event of ``later_calls`` changed; a call that failed or did not run names none."""
        parts = read.read_parts(event, view)
        status, tool = event.refs.get('status'), event.refs.get('tool')
        if tool != BATCH:
            if status in FAILED:
                return set()
            try:
                given = json.loads(parts['input'])
            except (KeyError, TypeError, ValueError):
                given = None
            # The Trace keeps the id it read from the call or its result, also when the body cannot be read.
            return task_names(tool, given) | task_names(tool, {'task_id': event.refs.get('task_id')})
        status_of = batch_status(parts.get('result') or '', status)
        if status_of is None:
            return set()
        return {name for identity, operation, arguments in batch_calls(parts.get('input')) or ()
                if status_of(identity) not in FAILED and self.acted.changes(operation)
                for name in task_names(operation, arguments)}

    def messages_sent(self, ctx, coordinator, since, uow) -> list[tuple[str, str]]:
        """A request handed on to an agent counts as acted on."""
        found = []
        rows = uow.connection.execute(
            'SELECT m.project_id,m.body,m.created_at,p.display_name FROM agent_messages m '
            "JOIN principals p ON p.id=m.recipient_id AND p.kind='agent' "
            'WHERE m.sender_id=? AND m.created_at>=? ORDER BY m.event_id', (coordinator, stamp(since)[:19]))
        for row in rows:
            at = moment(row['created_at'])
            if since <= at <= since + LATER and self.promises.allowed(ctx, row['project_id'], 'agents_messages_list', uow):
                found.append((stamp(at), f'message to {row["display_name"]}: {store.one_line(row["body"], LINE)}'))
        return found

    def held_by(self, ctx, coordinator, since, words, changed, uow) -> list[dict]:
        """Open (or since closed) Tasks and reminders not yet due that share a word: first the Tasks created or changed at
        once, then by the title's score, the whole score and the latest change."""
        if not words:
            return []
        ranked = []             # ((acted at once, title score, whole score, last change), row, is a Task)

        def rank(row, title, text, task, acted=False):
            value = score(words, text)
            if value:
                ranked.append(((acted, score(words, title), value, row['updated_at']), row, task))

        rows = uow.connection.execute(
            'SELECT id,title,status,due,updated_at,fields_json,snoozed_until,created_by,created_at FROM tasks '
            f"WHERE status NOT IN ({','.join('?' * len(CLOSED_STATES))}) OR updated_at>=?",
            (*CLOSED_STATES, stamp(since)))
        for row in rows:
            held = _held_fields(row)
            text = ' '.join([row['title'], *(str(held.get(key) or '')
                                             for key in ('overview', 'status_line', 'next_step'))])
            made = row['created_by'] == coordinator and since <= moment(row['created_at']) <= since + LATER
            rank(row, row['title'], text, True, made or row['id'] in changed)
        if self.promises.allowed(ctx, None, 'schedules_get', uow):      # the Watcher reads reminders at Global
            for row in uow.connection.execute(f"SELECT * FROM ({REMINDERS}) WHERE state='scheduled'"):
                rank(row, row['text'], row['text'], False)
        found = []
        for _, row, task in sorted(ranked, key=lambda entry: entry[0], reverse=True):
            item = self._task_item(ctx, row, since, uow) if task else {
                'id': row['id'], 'text': _cut(row['text'], HELD_TEXT), 'status': row['state'],
                'due': self.when(row['next_at'])}
            if item is None:
                continue
            item['last_change'] = self.when(row['updated_at'])
            found.append(item)
            if len(found) == HELD:
                break
        return found

    def _task_item(self, ctx, row, since, uow) -> dict | None:
        """None for a Task the Watcher may not read, or one closed before the request."""
        seen = self.promises.task(ctx, row['id'], uow)
        if seen is None or seen[1] and moment(seen[1]) < since:
            return None
        item = {'id': row['id'], 'title': _cut(row['title'], HELD_TEXT), 'status': row['status'], 'due': row['due']}
        if row['status'] in CLOSED_STATES:
            item['results'] = results(uow, row['id'])
        else:
            item.update(self.ahead(row))
        return item

    def ahead(self, row) -> dict:
        found = {}
        step = str(_held_fields(row).get('next_step') or '').strip()
        if step:
            found['next_step'] = _cut(step, HELD_TEXT)
        if row['snoozed_until'] and moment(row['snoozed_until']) > datetime.now(timezone.utc):
            found['snoozed_until'] = self.when(row['snoozed_until'])
        return found

    def mentions(self, trace, coordinator, since, words) -> list[dict]:
        """Ordubashy's newest messages to the owner after the request that share a word: said, not proof."""
        found = []
        if not words:
            return found
        # Driven by the time index, one text lookup each, so the whole text index is never read.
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
