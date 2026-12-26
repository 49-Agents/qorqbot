"""The one public act a session may carry out in the owner's name, ``{what, approval}``, and the owner's yes it stands on.
Whether that yes covers the act is the manager's judgement; the server only checks that the approval holds."""
from __future__ import annotations

import json
import re

from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.records import public_ids
from qorqut_operations.signoffs.inputs import acknowledges, browser_action
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from .store import first

OWNER = 'session_public_acts'
TABLE = 'session_public_acts'
SCHEMA = ('''CREATE TABLE session_public_acts (
 session_id TEXT PRIMARY KEY REFERENCES sessions(id),
 what TEXT NOT NULL,
 approval_json TEXT NOT NULL CHECK(json_valid(approval_json) AND json_type(approval_json)='object'),
 approved_text TEXT,
 approved_at TEXT,
 named_at TEXT NOT NULL,
 checked_at TEXT
)''',)

# What a caller names; a scheduled run can also stand on its schedule's own card.
KINDS = ('signoff_id', 'entry_id', 'preference')
_STRING = {'type': 'string', 'minLength': 1, 'maxLength': 200}
_WHAT = {'type': 'string', 'minLength': 1, 'maxLength': 300, 'description': 'One sentence: the act, account, target and time.'}
_APPROVAL = {
    'type': 'object', 'additionalProperties': False, 'required': [],
    'properties': {'signoff_id': _STRING, 'question': _STRING, 'entry_id': _STRING, 'preference': _STRING,
                   'quote': {'type': 'string', 'minLength': 2, 'maxLength': 2000}},
    'description': ("The owner's yes, exactly one of: signoff_id (a card they approved or answered, a draft "
                    'included; add question when it has several), entry_id (a standing decision that allows such acts from now on, '
                    'from timeline_get), preference (all or a skill key). A message in which they ask for the act is not the yes: '
                    'ask with a card. quote: their words that allow it, checked '
                    'to stand there; needed for a preference.')}


def _field(required, note):
    return {'type': 'object', 'additionalProperties': False, 'properties': {'what': _WHAT, 'approval': _APPROVAL},
            'required': required, 'description': "The one public act in the owner's name this allows." + note}


FIELD = _field(['what', 'approval'], ' Without it the session only prepares.')
SEND_FIELD = _field(['what', 'approval'], ' It replaces the one the session keeps; a message without it keeps that one.')
SCHEDULE_FIELD = _field(['what'], " Leave approval out when the schedule's own card is the yes. Without the field its runs "
                                  'only prepare.')
CHECK_DESCRIPTION = ('Call right before the last step of a public act in the owner\'s name (publish, post, submit, book, launch). '
                     'holds says whether the approval you were given still stands; then do exactly that act, with the approved text.')

NONE = ("Nothing public in the owner's name: do not publish, post, submit, book or launch anything, or change a public item "
        'in their name. Prepare only, and report when it is ready.')
LAST = 'Call public_act_check right before the last step.'
# How much of the approved text a message quotes; public_act_check returns all of it.
TEXT_SHOWN = 6000
NOTED = ('Returning a draft is their yes, but the note comes first: if it asks for a change, asks something or says to wait, do that '
         'before anything goes out. Otherwise name the draft again with the words of the note as quote')
NOTE_SHOWN = 600


def storage_contribution() -> StorageContribution:
    return StorageContribution(OWNER, {TABLE: TableSpec(('session_id',), mutable=True, revision_column=None)}, schema=SCHEMA)


def load(connection, session_id):
    act = first(connection, f'SELECT * FROM {TABLE} WHERE session_id=?', (session_id,))
    if act is not None:
        act['approval'] = json.loads(act.pop('approval_json'))
    return act


def save(connection, session_id, act, at) -> None:
    connection.execute(
        f'INSERT INTO {TABLE}(session_id,what,approval_json,approved_text,approved_at,named_at) VALUES(?,?,?,?,?,?) '
        'ON CONFLICT(session_id) DO UPDATE SET what=excluded.what,approval_json=excluded.approval_json,'
        'approved_text=excluded.approved_text,approved_at=excluded.approved_at,named_at=excluded.named_at,checked_at=NULL',
        (session_id, act['what'], json.dumps(act['approval'], sort_keys=True), act.get('approved_text'), act.get('approved_at'), at))


def mark_checked(connection, session_id, at) -> None:
    connection.execute(f'UPDATE {TABLE} SET checked_at=? WHERE session_id=?', (at, session_id))


def _words(text) -> str:
    return ' '.join((text or '').split()).casefold()


def _stands(quote, text) -> bool:
    words = _words(quote)
    return bool(words) and re.search(r'(?<!\w)' + re.escape(words) + r'(?!\w)', _words(text)) is not None


def _no(reason):
    raise DomainError('not_approved', reason)


def approval_words(connection, approval) -> str:
    def shown(identity):
        return public_ids.registered(connection, identity) or identity

    if approval.get('signoff_id'):
        question = approval.get('question')
        return f'card {shown(approval["signoff_id"])}' + (f', question {question}' if question else '')
    if approval.get('entry_id'):
        return f'standing decision {shown(approval["entry_id"])}'
    if approval.get('preference'):
        return f'the preference for {approval["preference"]}'
    return "this schedule's approved card"


def _permission(connection, act) -> str:
    at = act.get('approved_at')
    lines = [f'In the owner\'s name you may do this one public act: {act["what"]}',
             f'Approved by {approval_words(connection, act["approval"])}' + (f' on {at[:10]}' if at else '') + '.']
    text = act.get('approved_text')
    if text:
        cut = len(text) - TEXT_SHOWN
        lines.append(f'Approved text ({cut} more characters not shown; public_act_check returns all of it):\n{text[:TEXT_SHOWN]}'
                     if cut > 0 else f'Approved text:\n{text}')
    return '\n'.join([*lines, f'Nothing else in the owner\'s name. {LAST}'])


def opening(connection, session_id) -> str:
    act = load(connection, session_id)
    return NONE if act is None else _permission(connection, act)


def with_opening(app, session_id, message) -> str:
    """In a workflow kickoff the words go inside its tag, which tells Chat that the owner did not write them."""
    from qorqut.experience.runs import TAG         # late: the runs module imports the sessions service

    with app.database.read() as uow:
        allowed = opening(uow.connection, session_id)
    end = f'\n</{TAG}>'
    return message[:-len(end)] + '\n' + allowed + end if message.endswith(end) else message + '\n\n' + allowed


def on_send(connection, session_id, act) -> str:
    if act is not None:
        return _permission(connection, act)
    held = load(connection, session_id)
    return NONE if held is None else f'Your one public act in the owner\'s name is unchanged: {held["what"]} {LAST}'


class PublicActs:
    def __init__(self, runtime):
        self.runtime, self.app = runtime, runtime.application

    def manager_context(self, manager_id, uow):
        return self.app.policy.context_for(manager_id, project_id=None, review_project_id=None, uow=uow)

    def named(self, ctx, public_act, uow) -> dict:
        approval = dict(plain(public_act['approval']))
        given = [key for key in KINDS if approval.get(key)]
        if len(given) != 1 or (approval.get('question') and given != ['signoff_id']):
            raise DomainError('validation_error', 'public_act.approval names exactly one of signoff_id, entry_id or preference '
                                                  '(question goes with signoff_id)')
        try:
            text, at = self.read(ctx, approval, uow)
        except DomainError as error:
            if error.code == 'validation_error':
                raise
            raise DomainError(error.code, f'public_act is not accepted: {error.message}') from None
        return {'what': public_act['what'], 'approval': approval, 'approved_text': text, 'approved_at': at}

    def saved_start(self, ctx, public_act, uow) -> dict:
        """As a schedule keeps it; without an approval the schedule's own card is the yes."""
        if not public_act.get('approval'):
            return {'what': public_act['what']}
        return {key: value for key, value in self.named(ctx, public_act, uow).items() if value is not None}

    def start_run(self, connection, session_id, schedule, at) -> None:
        saved = schedule['action_ref_json'].get('public_act')
        card = schedule.get('approval_json') or {}
        if not saved or not (saved.get('approval') or card.get('signoff_id')):
            return
        approval = {**(saved.get('approval') or {}), 'schedule_id': schedule['id'], 'schedule_updated_at': schedule['updated_at'],
                    'schedule_card': card.get('signoff_id')}
        save(connection, session_id, {'what': saved['what'], 'approval': approval, 'approved_text': saved.get('approved_text'),
                                      'approved_at': saved.get('approved_at') or card.get('approved_at')}, at)

    def still(self, act, manager_id, uow) -> None:
        ctx = self.manager_context(manager_id, uow)
        approval = act['approval']
        if approval.get('schedule_id'):
            self._schedule(act, uow)
            if not any(approval.get(key) for key in KINDS):
                self.read(ctx, {'signoff_id': approval['schedule_card']}, uow)
                return
        text, _ = self.read(ctx, approval, uow)
        if text != act['approved_text']:
            _no('what was approved has been edited since')

    def _schedule(self, act, uow) -> None:
        from qorqut.schedules.schema import SCHEDULES
        approval = act['approval']
        found = uow.repository(SCHEDULES, project_id=None).get(approval['schedule_id'])
        if found is None or (found['status'] == 'ended' and found['updated_at'] != approval['schedule_updated_at']):
            _no('the schedule was removed')
        saved = found['action_ref_json'].get('public_act') or {}
        named = {key: approval[key] for key in (*KINDS, 'question', 'quote') if approval.get(key)}
        if (saved.get('what') != act['what'] or (saved.get('approval') or {}) != named
                or (found.get('approval_json') or {}).get('signoff_id') != approval['schedule_card']):
            _no('the schedule was edited since')

    def read(self, ctx, approval, uow):
        """``(approved text, when)``; refuses, with the reason, one that does not hold."""
        if approval.get('signoff_id'):
            return self._card(ctx, approval, uow)
        if approval.get('entry_id'):
            return self._decision(ctx, approval, uow)
        if approval.get('message_id'):          # kept by a version that still took a message for the yes
            _no('a message is not the owner\'s yes; ask with a card')
        return self._preference(ctx, approval, uow)

    def _card(self, ctx, approval, uow):
        signoffs = self.app.signoffs
        row = signoffs._row(signoffs._context(ctx, uow), approval['signoff_id'], uow)
        decision, form = row['decision_json'] or {}, row['preview_json'].get('input') or {}
        if row['superseded_by_id']:
            _no('the card was replaced by a newer one')
        if row['state'] == 'rejected' or decision.get('kind') == 'reject':
            _no('the owner rejected the card')
        if row['state'] == 'cancelled' or signoffs.ports.execution.execution_state(row, uow) == 'canceled':
            _no('the card was withdrawn')
        if row['state'] == 'pending':
            _no('the card still waits for the owner')
        if row['state'] == 'conflicted':
            _no('the card no longer applies')
        if not uow.connection.execute("SELECT 1 FROM principals WHERE id=? AND kind='human'", (decision.get('by'),)).fetchone():
            _no('the owner did not decide the card in person')
        kind, quote = decision.get('kind'), approval.get('quote')
        note = signoffs.decision_text(decision, uow) if kind == 'respond' else None
        if kind == 'approve':
            text = row['preview_json']['title']
        elif kind != 'respond' or row['state'] != 'answered':
            _no('the card holds no yes of the owner')
        elif decision.get('talk_first'):
            _no('the card came back to talk first')
        elif acknowledges(form):
            _no('that card only reported something; marking it read approves nothing')
        elif browser_action(form):
            _no('that card asked the owner to do a step, which approves nothing')
        elif form.get('kind') == 'draft_review':
            return self._draft(form, decision, note, quote)
        elif 'questions' in form:
            text, note = self._question(form, decision, approval.get('question'), uow)
        else:
            text = self._answer(form['title'], form.get('choices'), decision.get('selected_choices'), note)
        if quote and not _stands(quote, note):
            _no('those words are not in the owner\'s note on the card')
        return text, decision.get('at')

    @staticmethod
    def _draft(form, decision, note, quote):
        """An approved draft is a yes to its text as the owner left it. An older one only returned with a note needs a
        ``quote`` of it, to show that the note was read."""
        note, answer = (note or '').strip(), decision.get('draft_answer')
        if answer == 'reject':
            _no('the owner rejected the draft')
        if quote and not _stands(quote, note):
            _no('those words are not in the owner\'s note on the draft')
        if note and not quote and not answer:
            _no(f'the owner returned that draft with a note: "{note[:NOTE_SHOWN]}". {NOTED}')
        values = decision.get('draft_values') or {}
        lines = [f'{field["label"]}: {values.get(field["id"], "")}' for field in form['draft_fields']]
        return '\n'.join([*lines, *([f'Note: {note}'] if note else [])]), decision.get('at')

    def _question(self, form, decision, question, uow):
        """``(text, the owner's note on it)`` of one question of a card with several."""
        questions = {item['id']: item for item in form['questions']}
        if question is None and len(questions) > 1:
            _no(f'the card has several questions: name one with question ({", ".join(questions)})')
        question = question or next(iter(questions))
        if question not in questions:
            _no(f'the card has no question {question}; it has {", ".join(questions)}')
        answer = next((item for item in decision.get('answers') or () if item['question_id'] == question), {})
        if answer.get('status') != 'answered':
            _no(f'the owner did not answer that question ({(answer.get("status") or "no answer").replace("_", " ")})')
        note = answer.get('notes')
        asked = questions[question]
        return self._answer(asked['prompt'], asked.get('choices'), answer.get('selected_choices'), note), note

    @staticmethod
    def _answer(prompt, choices, selected, note):
        selected = selected or ()
        if 'reject' in selected:
            _no('the owner rejected it')
        labels = [choice['label'] for choice in choices or () if choice['id'] in selected]
        noted = (note or '').strip()
        if not labels and not noted:
            _no('the owner gave no answer on it')
        lines = [prompt, *([f'Answer: {", ".join(labels)}'] if labels else []), *([f'Note: {note}'] if noted else [])]
        return '\n'.join(lines)

    def _decision(self, ctx, approval, uow):
        row = first(uow.connection, "SELECT * FROM timeline_entries WHERE id=? AND action='add'", (approval['entry_id'],))
        if row is None:
            _no('no decision on a timeline has that id')
        self.runtime.timeline.readable(ctx, {'type': row['item_type'], 'id': row['item_id'], 'project_id': row['project_id']}, uow)
        if row['kind'] != 'decision':
            _no(f'that entry is a {row["kind"]}, not a decision')
        if uow.connection.execute('SELECT 1 FROM timeline_entries WHERE removes_id=?', (row['id'],)).fetchone():
            _no('the decision no longer stands')
        if approval.get('quote') and not _stands(approval['quote'], row['text']):
            _no('those words are not in the decision')
        return row['text'], row['created_at']

    def _preference(self, ctx, approval, uow):
        quote = approval.get('quote')
        if not quote:
            raise DomainError('validation_error', 'public_act.approval.quote: give the sentence of the preference that allows it')
        preferences = self.app.registry.get('preferences_list').read
        found = preferences(ctx, {'scope': 'global', 'target': approval['preference']}, None, uow)
        if not _stands(quote, found.get('text')):
            _no('that sentence is not in the preference')
        return quote, None
