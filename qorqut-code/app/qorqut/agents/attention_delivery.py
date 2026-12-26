"""Reminders of the Todo board: a row of ``attention_reminders`` is one occurrence, from pending over claimed to
submitted, or uncertain when it may have been typed. A claim is settled only against the exact claim it made."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from uuid import UUID, uuid4

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.database import labelled
from qorqut_system import private_files

from . import attention as boards

# Activity this soon after a reminder is the agent's short reply to it, not work.
REMINDER_REPLY = timedelta(minutes=3)
BOARD_KINDS = ('board_normal', 'board_reassess')
_CHANGE = 'UPDATE attention_reminders SET revision=revision+1,updated_at=?,'
_RELEASE = (_CHANGE + "state='pending',route=NULL,claim_token=NULL,claim_consumer_id=NULL,"
            'claim_binding_generation=NULL,claim_expires_at=NULL WHERE ')
_CLAIM_KEYS = ('claim_token', 'claim_consumer_id', 'claim_binding_generation', 'focus_generation')


def _time(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timestamp must have a timezone')
    return parsed.astimezone(timezone.utc)


def _stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _latest(moments):
    return max(filter(None, moments), key=_time, default=None)


def _board_key(counted):
    """Fingerprint of the counted (Task id, status) pairs: the same board is not reminded of twice."""
    if not counted:
        return None
    encoded = json.dumps(sorted(counted), ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _counted_key(counted):
    return [(item['ref']['id'], item['task']['status']) for item in counted]


def _reminder(uow, occurrence_id):
    return uow.connection.execute('SELECT * FROM attention_reminders WHERE id=?', (occurrence_id,)).fetchone()


def _registered(uow, agent_id, session_id, registration_id):
    return uow.connection.execute('SELECT 1 FROM agent_activity WHERE agent_id=? AND session_id=? AND registration_id=?',
                                  (agent_id, session_id, registration_id)).fetchone()


def record_attention_activity(uow, agent_id, kind, at, event_key, *, attention):
    """Moves the board clock to the time ``at`` of the source itself; False when a later one is already recorded."""
    field = {'agent_activity': 'last_agent_activity_at', 'owner_message': 'last_owner_message_at'}.get(kind)
    if field is None or not isinstance(event_key, str) or not 0 < len(event_key) <= 200:
        raise ValueError('invalid activity provenance')
    at = _stamp(_time(at))
    known = attention.state(uow, agent_id).get(field)
    if known and _time(known) >= _time(at):
        return False
    clock_advice(uow, agent_id, attention, _stamp(datetime.now(timezone.utc)), event=kind, event_at=at)
    return True


def _backoff(uow, agent_id, state, event, at):
    execute = uow.connection.execute
    delivered, = execute("SELECT max(delivered_at) FROM attention_reminders WHERE agent_id=? AND state='submitted' "
                         "AND kind IN ('board_normal','board_reassess') AND delivered_at<?", (agent_id, at)).fetchone()
    inbox = execute('SELECT e.created_at FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id '
                    'WHERE d.agent_id=? AND d.required=1 AND e.actor_id IS NOT ? ORDER BY d.event_id DESC LIMIT 1',
                    (agent_id, agent_id)).fetchone()
    activity = _latest((state.get('last_agent_activity_at'), at if event == 'agent_activity' else None))
    if activity and delivered and _time(activity) <= _time(delivered) + REMINDER_REPLY:
        activity = None
    return {'previous_delivery_at': delivered, 'changed_at': _latest((
        state.get('last_owner_message_at'), at if event == 'owner_message' else None, activity, inbox and inbox[0]))}


def clock_advice(uow, agent_id, attention, now, *, event=None, event_at=None, delivered_kind=None, board_mode=None):
    from .attention_clock import advance
    state = dict(attention.state(uow, agent_id))
    stored = {key: state.get(key) for key in boards.CLOCK_FIELDS}
    if delivered_kind:
        state['delivered_kind'] = delivered_kind
    result = advance(state, now=now, mode=attention.board_mode(uow, agent_id) if board_mode is None else board_mode,
                     focus_generation=state['focus_generation'], event=event, event_at=event_at,
                     backoff=_backoff(uow, agent_id, state, event, event_at or now))
    attention.update_clock(uow, agent_id, {key: result[key] for key, old in stored.items()
                                           if key in result and result[key] != old})
    return result


class AttentionRuntime:
    def __init__(self, runtime):
        self.runtime = runtime
        self.attention = runtime.application.ordubashy_attention
        # The hook delivers no reminder any more: a claim made by an older process can only settle.
        self.hooks = HookClaims(self._delivered)

    def _now(self):
        return _stamp(datetime.now(timezone.utc))

    def _text(self, uow, agent_id, kind):
        """The board reminder text, with its board key; reads only."""
        from . import attention_prompt
        view = self.runtime.application.policy.agent_resolver.require_agentic_view()
        with view.read_snapshot():
            instructions = view.runtime_instructions()
        snapshot = self._snapshot(uow, agent_id)
        text = attention_prompt.render(kind, snapshot, instructions=instructions)
        return text, _board_key(snapshot.get('board_counted'))

    def _snapshot(self, uow, agent_id):
        from qorqut.management.identity import configured_ordubashy
        from qorqut_operations.tasks.workers import project_workers
        from . import attention_prompt
        coordinator = configured_ordubashy(uow)
        try:
            self.runtime.application.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)
            self.attention.forget_count(agent_id)
            counted = self.attention.counted_tasks(uow, agent_id)
        except DomainError:
            return {'candidates': None, 'more': False, 'team': None}
        shown = [item for item in counted
                 if agent_id != coordinator or not boards.task_workers(item['task']) - {coordinator}]
        shown.sort(key=lambda item: item['mode'] != 'normal')
        listed = {'normal': [], 'reassess': []}
        for item in shown[:10]:
            listed[item['mode']].append(attention_prompt.describe(
                item['ref'], item['task'], project_workers(uow, item['task'])))
        return {'candidates': listed['normal'], 'parked': listed['reassess'], 'more': False,
                'board_more': max(0, len(shown) - 10), 'board_counted': _counted_key(counted),
                'team': self.attention.team(uow, coordinator, self._now()) if agent_id == coordinator else None}

    def _live_session(self, profile):
        chat = self.runtime.native_chat
        found = chat.registry.reconcile(profile, chat.probe.observe(profile))
        return found.session if found.live and found.session else None

    def _own_claim(self, uow, agent_id, registration_id, claim):
        row = _reminder(uow, claim['id'])
        return bool(row and row['agent_id'] == agent_id
                    and _registered(uow, agent_id, claim['claim_consumer_id'], registration_id))

    def hook_settle(self, agent_id, registration_id, claim):
        from pathlib import Path
        from qorqut.bootstrap.activity_hook import safe_path
        from qorqut.composition.locations import agent_workspace_of
        with self.runtime.native_chat.arbiter.locks(agent_id), self.runtime.application.writer_admission.writer():
            with self.runtime.database.transaction(operation='attention.hook_settle') as uow:
                self.runtime.application.ensure_writes_open(uow)
                known = uow.connection.execute('SELECT 1 FROM agent_profiles WHERE agent_id=?', (agent_id,)).fetchone()
                if not known or not self._own_claim(uow, agent_id, registration_id, claim):
                    return False
                # Both parts are canonical UUIDs, so the client cannot choose a path.
                name = f"{UUID(claim['id'])}-{UUID(claim['claim_token'])}.json"
                path = Path(agent_workspace_of(self.runtime.paths, agent_id)) / '.qorqut/attention-receipts' / name
                if not safe_path(path) or not path.is_file():
                    return False
                info = private_files.stat_folder(path)
                if not private_files.is_private(info) or info.st_size > 4096:
                    return False
                receipt = json.loads(path.read_text())
                if (receipt.get('registration_id') != registration_id
                        or any(receipt.get(key) != claim.get(key) for key in ('id', *_CLAIM_KEYS))):
                    return False
                return self.hooks.settle(uow, receipt, self._now())

    def _delivered(self, uow, row, at):
        agent_id = row['agent_id']
        state = self.attention.state(uow, agent_id)
        if row['kind'] not in BOARD_KINDS or (state['focus_generation'], state['reminder_sequence']) != (
                row['focus_generation'], row['sequence']):
            return
        now = self._now()
        before = clock_advice(uow, agent_id, self.attention, now).get('board_due_at')
        after = clock_advice(uow, agent_id, self.attention, now, event='delivered', event_at=at,
                             delivered_kind=row['kind']).get('board_due_at')
        # A receipt that arrives late must not shorten a deadline that something newer moved.
        if before and after and _time(before) > _time(after):
            self.attention.update_clock(uow, agent_id, {'board_due_at': before})

    def reconcile(self, uow):
        from qorqut.native_chat.nudges import isolated
        now = self._now()
        self.hooks.recover_expired(uow, now)
        for agent_id in boards.enrolled_boards(uow):
            isolated(uow, 'Board reminder reconcile for ' + agent_id,
                     lambda agent_id=agent_id: self.reconcile_board(uow, agent_id, now), savepoint='reconcile_board')

    def reconcile_board(self, uow, agent_id, now):
        from qorqut.native_chat import store
        attention, execute = self.attention, uow.connection.execute
        state = attention.state(uow, agent_id)
        counted = attention.counted_tasks(uow, agent_id)
        mode = boards.board_mode_of(counted)
        waiting = claimed_other = False
        for row in execute("SELECT id,kind,state FROM attention_reminders WHERE agent_id=? AND kind IN "
                           "('board_normal','board_reassess') AND state IN ('pending','claimed')", (agent_id,)).fetchall():
            same = row['kind'] == 'board_' + mode
            if same or row['state'] == 'claimed':
                waiting = True
                claimed_other = claimed_other or not same
            else:
                execute(_CHANGE + "state='cancelled' WHERE id=? AND state='pending'", (now, row['id']))
        if claimed_other:
            return
        if not waiting:
            key = _board_key(_counted_key(counted))
            repeated = key is None or key == state.get('board_reminded_key')
            wanted = {**({'board_mode': mode} if repeated else {}), 'board_due_at': None}
            changes = {field: value for field, value in wanted.items() if state.get(field) != value}
            if changes:
                attention.update_clock(uow, agent_id, changes)
            if repeated:
                return
        for repaired in (False, True):
            advice = clock_advice(uow, agent_id, attention, now, board_mode=mode)
            kind, due, sequence = advice.get('kind'), advice.get('due_at'), advice.get('reminder_sequence')
            if not kind or not due:
                return
            generation = attention.state(uow, agent_id)['focus_generation']
            row = execute('SELECT * FROM attention_reminders WHERE agent_id=? AND kind=? AND focus_generation=? '
                          'AND sequence=?', (agent_id, kind, generation, sequence)).fetchone()
            if repaired or row is None or row['state'] not in ('uncertain', 'cancelled'):
                break
            if row['state'] == 'uncertain':
                # The unresolved receipt keeps its sequence; the reminder still owed gets the next one.
                attention.update_clock(uow, agent_id, {'reminder_sequence': sequence + 1})
            elif row['route'] == 'chat':
                self._settle_chat(uow, row, store.input_by_key(uow.connection, agent_id, 'attention:' + row['id']), now)
            elif row['emission_started_at'] is None:
                execute(_RELEASE + "id=? AND state='cancelled' AND emission_started_at IS NULL", (now, row['id']))
        not_before = advice.get('chat_not_before') or due
        if row is not None and (row['state'] != 'pending' or (row['due_at'], row['not_before']) == (due, not_before)):
            return
        execute('INSERT INTO attention_reminders(id,agent_id,kind,focus_generation,sequence,due_at,not_before,'
                "workflow_run_id,blocked_since,state,created_at,updated_at,revision) VALUES(?,?,?,?,?,?,?,NULL,NULL,"
                "'pending',?,?,1) ON CONFLICT DO UPDATE SET due_at=excluded.due_at,not_before=excluded.not_before,"
                'updated_at=excluded.updated_at,revision=attention_reminders.revision+1 '
                "WHERE attention_reminders.state='pending' AND (attention_reminders.due_at<>excluded.due_at "
                'OR attention_reminders.not_before<>excluded.not_before)',
                (str(uuid4()), agent_id, kind, generation, sequence, due, not_before, now, now))

    def _settle_chat(self, uow, row, native, now, *, clear_board_key=True):
        state = native['state'] if native else 'pending'
        if state == 'submitting':
            return
        execute, delivered_at = uow.connection.execute, None
        if state == 'submitted':
            delivered_at = native['settled_at'] or native['updated_at']
        elif state == 'uncertain' and native.get('reason') == 'transcript_confirmed':
            evidence = json.loads(native.get('evidence_json') or '{}')
            if evidence.get('native_input_observed') is True:
                delivered_at = evidence.get('native_input_observed_at')
        if state == 'submitted' or delivered_at:
            if execute(_CHANGE + "state='submitted',native_input_id=?,delivered_at=? WHERE id=? "
                       "AND state IN ('claimed','cancelled','uncertain') AND route='chat'",
                       (now, native['id'], delivered_at, row['id'])).rowcount:
                self._delivered(uow, row, delivered_at)
        elif native is None or state == 'failed' and (native['reason'] or '').startswith('not_typed:'):
            released = execute(_RELEASE + "id=? AND state IN ('claimed','cancelled') AND route='chat'",
                               (now, row['id'])).rowcount
            if released and clear_board_key and row['kind'] in BOARD_KINDS:
                execute('UPDATE agent_attention SET board_reminded_key=NULL WHERE agent_id=? AND NOT EXISTS (SELECT 1 '
                        "FROM attention_reminders WHERE agent_id=? AND kind IN ('board_normal','board_reassess') "
                        'AND sequence>?)', (row['agent_id'], row['agent_id'], row['sequence']))
        else:
            execute(_CHANGE + "state='uncertain',native_input_id=? WHERE id=? AND state IN ('claimed','cancelled') "
                    "AND route='chat'", (now, native['id'], row['id']))

    def _record_board_key(self, uow, agent, occurrence_id, token, key):
        self.runtime.application.ensure_writes_open(uow)
        return uow.connection.execute(
            'UPDATE agent_attention SET board_reminded_key=? WHERE agent_id=? AND EXISTS (SELECT 1 FROM '
            "attention_reminders WHERE id=? AND agent_id=? AND state='claimed' AND route='chat' AND claim_token=?)",
            (key, agent, occurrence_id, agent, token)).rowcount == 1

    def _pending(self, uow, agent, advice):
        return uow.connection.execute(
            "SELECT * FROM attention_reminders WHERE agent_id=? AND state='pending' AND kind=? AND due_at=? "
            'AND sequence=? AND focus_generation=? LIMIT 1',
            (agent, advice.get('kind'), advice.get('due_at'), advice.get('reminder_sequence'),
             self.attention.state(uow, agent)['focus_generation'])).fetchone()

    def _claim_chat(self, uow, agent):
        """None when there is nothing to type. Database work only: ``write_if_needed`` may run it again."""
        from qorqut.native_chat import store
        self.runtime.application.ensure_writes_open(uow)
        if not boards.enrolled_board(uow, agent):
            return None
        now, execute = self._now(), uow.connection.execute
        # The definitive receipts are chosen before the limit, so that old unresolved inputs cannot hide them.
        for left in (*execute(
                "SELECT r.* FROM attention_reminders r WHERE r.agent_id=? AND r.state='uncertain' AND r.route='chat' "
                "AND EXISTS (SELECT 1 FROM native_inputs n WHERE n.agent_id=r.agent_id "
                "AND n.source_key='attention:'||r.id AND (n.state='submitted' OR (n.state='uncertain' "
                "AND n.reason='transcript_confirmed' AND json_extract(n.evidence_json,'$.native_input_observed')=1 "
                "AND json_extract(n.evidence_json,'$.native_input_observed_at') IS NOT NULL)) "
                'AND NOT EXISTS (SELECT 1 FROM native_inputs newer WHERE newer.agent_id=n.agent_id '
                'AND newer.source_key=n.source_key AND newer.attempt>n.attempt)) ORDER BY r.updated_at,r.id LIMIT 10',
                (agent,)).fetchall(), *execute(
                    "SELECT * FROM attention_reminders WHERE agent_id=? AND state='claimed' AND route='chat' LIMIT 10",
                    (agent,)).fetchall()):
            self._settle_chat(uow, left, store.input_by_key(uow.connection, agent, 'attention:' + left['id']), now)
        owner = execute('SELECT * FROM native_session_owners WHERE agent_id=?', (agent,)).fetchone()
        if not owner or owner['desired_state'] in ('paused', 'stopped') or store.waiting_inputs(uow.connection, agent):
            return None
        session = store.live_session(uow.connection, agent)
        if not session:
            # The reminder stays pending until the woken session is bound.
            return {'wake': True} if self._due_for_chat(uow, agent, now) else None
        if session['conversation_id'] != owner['consumer_id']:
            return None
        advice = clock_advice(uow, agent, self.attention, now)
        row = self._pending(uow, agent, advice) if advice.get('chat_eligible') else None
        if row:
            self.attention.forget_count(agent)
        if not row or not self.attention.reminder_eligible(
                uow, agent, consumer_id=owner['consumer_id'], binding_generation=owner['generation'],
                focus_generation=row['focus_generation'], kind=row['kind']):
            return None
        token = str(uuid4())
        if not execute(_CHANGE + "state='claimed',route='chat',claim_token=?,claim_consumer_id=?,"
                       "claim_binding_generation=?,claim_expires_at=? WHERE id=? AND state='pending' AND revision=?",
                       (now, token, owner['consumer_id'], owner['generation'],
                        _stamp(_time(now) + timedelta(seconds=60)), row['id'], row['revision'])).rowcount:
            return None
        return {'occurrence_id': row['id'], 'generation': row['focus_generation'], 'kind': row['kind'],
                'consumer': owner['consumer_id'], 'binding_generation': owner['generation'], 'token': token,
                'session': session}

    def _due_for_chat(self, uow, agent, now):
        advice = clock_advice(uow, agent, self.attention, now)
        return bool(advice.get('chat_eligible') and advice.get('kind') != 'board_reassess'
                    and self._pending(uow, agent, advice))

    def _wake(self, chat, profile):
        """Never waits; a refusal leaves the reminder pending."""
        opener = getattr(chat, 'opener', None)
        if opener is None:
            return
        try:
            opener.wake(profile, 'attention')
        except DomainError:
            pass
        except Exception:
            logging.getLogger(__name__).debug('Waking %s for a reminder failed', profile['agent_id'], exc_info=True)

    def send_due(self, profile):
        from qorqut.native_chat import store
        from qorqut.native_chat.arbiter import StaleSession
        agent, chat, database = profile['agent_id'], self.runtime.native_chat, self.runtime.database
        with chat.arbiter.locks(agent):
            with labelled(database, 'agents.attention_delivery.send_due'), database.read() as uow:
                receipts = uow.connection.execute(
                    'SELECT r.*,a.registration_id FROM attention_reminders r JOIN agent_activity a '
                    "ON a.agent_id=r.agent_id AND a.session_id=r.claim_consumer_id WHERE r.agent_id=? AND r.route='hook' "
                    "AND r.state IN ('claimed','uncertain') AND r.emission_started_at IS NOT NULL "
                    'ORDER BY r.updated_at LIMIT 10', (agent,)).fetchall()
            for receipt in receipts:
                self.hook_settle(agent, receipt['registration_id'], dict(receipt))
            with labelled(database, 'agents.attention_delivery.send_due'), database.read() as uow:
                if not boards.enrolled_board(uow, agent):
                    return
            claimed = database.write_if_needed(lambda uow: self._claim_chat(uow, agent),
                                               operation='attention.reconcile_chat')
            if claimed is None:
                return
            if claimed.get('wake'):
                self._wake(chat, profile)
                return
            occurrence_id, kind, token = claimed['occurrence_id'], claimed['kind'], claimed['token']
            # Composed outside the write units; the checkpoint validates the claim again right before typing.
            with labelled(database, 'agents.attention_delivery.send_due'), database.read() as uow:
                text, key = self._text(uow, agent, kind)
            with database.transaction(operation='attention.record_board_key') as uow:
                if key is None:
                    self._settle_chat(uow, _reminder(uow, occurrence_id), None, self._now(), clear_board_key=False)
                    self.reconcile_board(uow, agent, self._now())
                    return
                if not self._record_board_key(uow, agent, occurrence_id, token, key):
                    return
            binding = claimed['session']['id']
            session = self._live_session(profile)
            if not session or session['id'] != binding:
                with database.transaction(operation='attention.release_chat') as uow:
                    self._settle_chat(uow, _reminder(uow, occurrence_id), None, self._now())
                return

            def checkpoint():
                with database.transaction(operation='attention.chat_checkpoint') as uow:
                    self.runtime.application.ensure_writes_open(uow)
                    row = _reminder(uow, occurrence_id)
                    self.attention.forget_count(agent)
                    advice = clock_advice(uow, agent, self.attention, self._now())
                    if (not row or (row['state'], row['claim_token']) != ('claimed', token)
                            or [advice.get(name) for name in ('kind', 'due_at', 'reminder_sequence')]
                            != [kind, row['due_at'], row['sequence']] or not advice.get('chat_eligible')
                            or not self.attention.reminder_eligible(
                                uow, agent, consumer_id=claimed['consumer'], kind=kind,
                                binding_generation=claimed['binding_generation'],
                                focus_generation=claimed['generation'])):
                        raise StaleSession()

            source_key = 'attention:' + occurrence_id
            chat.arbiter.admit_nudge(agent, source_key, text, expected_binding=binding,
                                     metadata={'attention_reminder': occurrence_id}, on_checkpoint=checkpoint)
            with database.transaction(operation='attention.settle_chat') as uow:
                self.runtime.application.ensure_writes_open(uow)
                self._settle_chat(uow, _reminder(uow, occurrence_id),
                                  store.input_by_key(uow.connection, agent, source_key), self._now())


class HookClaims:
    """Recovers and settles hook claims of an older process. ``delivered(uow, row, at)`` moves the clock."""

    def __init__(self, delivered):
        self.delivered = delivered

    def recover_expired(self, uow, now):
        """(claims freed, claims made uncertain because their emission had begun)."""
        execute = uow.connection.execute
        expired = "state='claimed' AND route='hook' AND claim_expires_at<=?"
        now = _stamp(_time(now))
        # The updates would take the writer even in the usual case that nothing has expired.
        if execute(f'SELECT 1 FROM attention_reminders WHERE {expired} LIMIT 1', (now,)).fetchone() is None:
            return 0, 0
        uncertain = execute(f"{_CHANGE}state='uncertain' WHERE {expired} AND emission_started_at IS NOT NULL",
                            (now, now)).rowcount
        return execute(f'{_RELEASE}{expired} AND emission_started_at IS NULL', (now, now)).rowcount, uncertain

    def settle(self, uow, receipt, now):
        now = _stamp(_time(now))
        row = _reminder(uow, receipt['id'])
        if (not row or row['route'] != 'hook' or any(row[key] != receipt[key] for key in _CLAIM_KEYS)
                or not row['emission_started_at']
                or not _time(row['emission_started_at']) <= _time(receipt['delivered_at']) <= _time(now)):
            return False
        flushed = receipt['delivered_at']
        if row['state'] == 'submitted':
            return row['delivered_at'] == flushed
        if row['state'] not in ('claimed', 'uncertain') or uow.connection.execute(
                _CHANGE + "state='submitted',delivered_at=? WHERE id=? AND revision=? "
                "AND state IN ('claimed','uncertain') AND claim_token=?",
                (now, flushed, row['id'], row['revision'], receipt['claim_token'])).rowcount != 1:
            return False
        self.delivered(uow, row, flushed)
        return True


def attach_attention_runtime(runtime):
    attention, previous = AttentionRuntime(runtime), runtime.inbox_nudges.reconcile

    def reconcile(uow):
        if previous:
            previous(uow)
        attention.reconcile(uow)

    runtime.inbox_nudges.reconcile = reconcile
    runtime.attention_runtime = attention
    return attention
