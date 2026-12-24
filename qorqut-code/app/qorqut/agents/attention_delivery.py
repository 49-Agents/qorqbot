"""Durable transport claims for attention reminders.

The two-phase hook claim separates a recoverable reservation from an emission
whose result may be uncertain. All methods below run in the caller's admitted
write transaction; eligibility is checked again in that same transaction.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from uuid import uuid4

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.database import labelled
from qorqut_system import private_files


def _time(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timestamp must have a timezone')
    return parsed.astimezone(timezone.utc)


def _stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


_CLOCK_FIELDS = frozenset({'board_mode', 'board_due_at',
    'last_agent_activity_at', 'last_owner_message_at', 'reminder_sequence'})


def _board_key(counted):
    if not counted:
        return None
    encoded = json.dumps(sorted(counted), ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def record_attention_activity(uow, agent_id, kind, at, event_key, *, attention):
    """Record a genuine source timestamp, using that timestamp as watermark."""
    if kind not in ('agent_activity', 'owner_message') or not isinstance(event_key, str) or not 0 < len(event_key) <= 200:
        raise ValueError('invalid activity provenance')
    at = _stamp(_time(at))
    state = attention.state(uow, agent_id)
    field = 'last_agent_activity_at' if kind == 'agent_activity' else 'last_owner_message_at'
    if state.get(field) and _time(state[field]) >= _time(at):
        return False
    clock_advice(uow, agent_id, attention, _stamp(datetime.now(timezone.utc)), event=kind, event_at=at)
    return True


# An agent's own short reply to a reminder is not work: activity this soon after one changes nothing.
REMINDER_REPLY = timedelta(minutes=3)


def _backoff(uow, agent_id, state, event, at):
    """What the reminder back-off needs, for the coordinator's board and every worker's alike.

    ``previous_delivery_at`` is the last reminder delivered before this event. ``changed_at`` is the latest of an
    owner message, an inbox event addressed to the agent that someone else caused
    (a result, a blocker, a message; not a Task edit it merely follows), and the agent's own activity when it
    came later than a short reply to that reminder would."""
    row = uow.connection.execute("SELECT max(delivered_at) FROM attention_reminders WHERE agent_id=? "
        "AND state='submitted' AND kind IN ('board_normal','board_reassess') AND delivered_at<?",
        (agent_id, at)).fetchone()
    delivered = row[0] if row else None
    moments = [state.get('last_owner_message_at')]
    if event == 'owner_message':
        moments.append(at)
    activity = max(filter(None, (state.get('last_agent_activity_at'), at if event == 'agent_activity' else None)),
                   key=_time, default=None)
    if activity and (delivered is None or _time(activity) > _time(delivered) + REMINDER_REPLY):
        moments.append(activity)
    row = uow.connection.execute('SELECT e.created_at FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id '
        'WHERE d.agent_id=? AND d.required=1 AND e.actor_id IS NOT ? ORDER BY d.event_id DESC LIMIT 1', (agent_id, agent_id)).fetchone()
    if row:
        moments.append(row[0])
    return {'previous_delivery_at': delivered, 'changed_at': max(filter(None, moments), key=_time, default=None)}


def clock_advice(uow, agent_id, attention, now, *, event=None, event_at=None, delivered_kind=None,
                 board_mode=None):
    """Advance only the shared board clock columns."""
    from qorqut.agents.attention_clock import advance
    state = dict(attention.state(uow, agent_id))
    stored = {key: state.get(key) for key in _CLOCK_FIELDS}
    if delivered_kind:
        state['delivered_kind'] = delivered_kind
    mode = board_mode if board_mode is not None else attention.board_mode(uow, agent_id)
    result = advance(state, now=now, mode=mode, focus_generation=state['focus_generation'],
        event=event, event_at=event_at,
        backoff=_backoff(uow, agent_id, state, event, event_at or now))
    attention.update_clock(uow, agent_id, {key: result[key] for key in _CLOCK_FIELDS
                                         if key in result and result[key] != stored[key]})
    return result

class AttentionRuntime:
    """Attention scheduling shares the existing nudge pass and input arbiter."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.attention = runtime.application.ordubashy_attention
        # No reminder is delivered through the hook any more; a claim made by an older process can only settle.
        self.hooks = HookClaims(lambda *_: False, self._delivered)

    def _now(self):
        return _stamp(datetime.now(timezone.utc))

    def _text(self, uow, agent_id, kind, *, with_board_key=False):
        """The one board reminder text shared by the hook and chat routes; reads only."""
        from qorqut.agents import attention_prompt
        view = self.runtime.application.policy.agent_resolver.require_agentic_view()
        with view.read_snapshot():
            instructions = view.runtime_instructions()
        state = self.attention.state(uow, agent_id)
        snapshot = self._snapshot(uow, agent_id, state)
        text = attention_prompt.render(kind, snapshot, instructions=instructions)
        return (text, _board_key(snapshot.get('board_counted'))) if with_board_key else text

    def _snapshot(self, uow, agent_id, state):
        """Bounded Todo board projection through authorized lifecycle-only reads."""
        from qorqut.agents import attention_prompt as prompt
        from qorqut.agents.attention import task_workers
        from qorqut.management.identity import configured_ordubashy
        from qorqut_operations.tasks.workers import project_workers
        coordinator = configured_ordubashy(uow)
        snapshot = {'candidates': None, 'more': False, 'team': None}
        try:
            self.runtime.application.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)
            counted = self.attention.counted_tasks(uow, agent_id)
        except DomainError:
            return snapshot
        snapshot['board_counted'] = [(item['ref']['id'], item['task']['status']) for item in counted]
        shown = [item for item in counted if agent_id != coordinator or not task_workers(item['task']) - {coordinator}]
        shown = [item for item in shown if item['mode'] == 'normal'] + [item for item in shown if item['mode'] == 'reassess']
        snapshot['board_more'] = max(0, len(shown) - 10)
        snapshot['candidates'], snapshot['parked'] = [], []
        for item in shown[:10]:
            task, ref = item['task'], item['ref']
            target = snapshot['candidates'] if item['mode'] == 'normal' else snapshot['parked']
            target.append(prompt.describe(ref, task, project_workers(uow, task)))
        if agent_id == coordinator:
            snapshot['team'] = self.attention.team(uow, coordinator, self._now())
        return snapshot

    def _verified_consumer(self, agent_id, consumer_id):
        from qorqut.native_chat import store
        with self.runtime.database.read() as uow:
            profile = store.active_profile(uow.connection, agent_id, self.runtime.paths)
        if not profile:
            return False
        chat = self.runtime.native_chat
        observed = chat.probe.observe(profile)
        reconciled = chat.registry.reconcile(profile, observed)
        return bool(reconciled.live and reconciled.session
                    and reconciled.session['conversation_id'] == consumer_id)

    def hook_claim(self, agent_id, registration_id, consumer_id):
        with self.runtime.native_chat.arbiter.locks(agent_id), self.runtime.application.writer_admission.writer():
            if not self._verified_consumer(agent_id, consumer_id):
                return None
            # Every tool call asks, and a reminder is due once in minutes. The unit takes the writer only for
            # what it has to write (a moved clock, a recovered or new occurrence).
            self.runtime.database.write_if_needed(
                lambda uow: self._claim_due(uow, agent_id, registration_id, consumer_id), operation='attention.hook_claim')
            return None

    def _claim_due(self, uow, agent_id, registration_id, consumer_id):
        """The claim's one unit: bring this board's occurrence up to date; the hook never claims reminders.
        Database work only, so the unit can be repeated."""
        from qorqut.agents.attention import enrolled_board
        self.runtime.application.ensure_writes_open(uow)
        if not enrolled_board(uow, agent_id):
            return None
        binding = uow.connection.execute('SELECT * FROM native_session_owners WHERE agent_id=?', (agent_id,)).fetchone()
        registered = uow.connection.execute('SELECT 1 FROM agent_activity WHERE agent_id=? AND session_id=? '
            'AND registration_id=?', (agent_id, consumer_id, registration_id)).fetchone()
        if not binding or not registered or binding['consumer_id'] != consumer_id:
            return None
        now = self._now()
        self.hooks.recover_expired(uow, now, agent_id=agent_id)
        self.reconcile_board(uow, agent_id, now)
        return None

    def hook_begin(self, agent_id, registration_id, claim):
        with self.runtime.native_chat.arbiter.locks(agent_id), self.runtime.application.writer_admission.writer():
            if not self._verified_consumer(agent_id, claim['claim_consumer_id']):
                return False
            with self.runtime.database.transaction(operation='attention.hook_begin') as uow:
                self.runtime.application.ensure_writes_open(uow)
                registered = uow.connection.execute('SELECT 1 FROM agent_activity WHERE agent_id=? AND session_id=? '
                    'AND registration_id=?', (agent_id, claim['claim_consumer_id'], registration_id)).fetchone()
                row = uow.connection.execute('SELECT agent_id FROM attention_reminders WHERE id=?', (claim['id'],)).fetchone()
                return bool(registered and row and row['agent_id'] == agent_id and self.hooks.begin(uow, claim, self._now()))

    def hook_settle(self, agent_id, registration_id, claim):
        from pathlib import Path
        from qorqut.bootstrap.activity_hook import safe_path
        from qorqut.composition.locations import agent_workspace_of
        with self.runtime.native_chat.arbiter.locks(agent_id), self.runtime.application.writer_admission.writer():
            with self.runtime.database.transaction(operation='attention.hook_settle') as uow:
                self.runtime.application.ensure_writes_open(uow)
                registered = uow.connection.execute('SELECT 1 FROM agent_activity WHERE agent_id=? AND session_id=? '
                    'AND registration_id=?', (agent_id, claim['claim_consumer_id'], registration_id)).fetchone()
                profile = uow.connection.execute('SELECT 1 FROM agent_profiles WHERE agent_id=?', (agent_id,)).fetchone()
                row = uow.connection.execute('SELECT agent_id FROM attention_reminders WHERE id=?', (claim['id'],)).fetchone()
                if not registered or not profile or not row or row['agent_id'] != agent_id:
                    return False
                # Both components are canonical UUIDs, so the client cannot choose a path.
                from uuid import UUID
                occurrence, token = str(UUID(claim['id'])), str(UUID(claim['claim_token']))
                workspace = agent_workspace_of(self.runtime.paths, agent_id)
                path = Path(workspace) / '.qorqut' / 'attention-receipts' / (occurrence + '-' + token + '.json')
                if not safe_path(path) or not path.is_file():
                    return False
                receipt_info = private_files.stat_folder(path)
                if not private_files.is_private(receipt_info) or receipt_info.st_size > 4096:
                    return False
                receipt = json.loads(path.read_text())
                if receipt.get('registration_id') != registration_id or any(receipt.get(key) != claim.get(key) for key in
                    ('id', 'claim_token', 'claim_consumer_id', 'claim_binding_generation', 'focus_generation')):
                    return False
                return self.hooks.settle(uow, receipt, self._now())

    def _delivered(self, uow, row, at):
        if row['kind'] not in ('board_normal', 'board_reassess'):
            # A claim begun by an older process may settle after this version is running; do not move the board clock.
            return
        state = self.attention.state(uow, row['agent_id'])
        if (state['focus_generation'] != row['focus_generation']
                or state['reminder_sequence'] != row['sequence']):
            return
        now = self._now()
        before = clock_advice(uow, row['agent_id'], self.attention, now)
        after = clock_advice(uow, row['agent_id'], self.attention, now, event='delivered', event_at=at,
                             delivered_kind=row['kind'])
        # The receipt may arrive after a newer owner message or activity moved
        # the deadline. Consume the occurrence without shortening that deadline.
        field = 'board_due_at'
        prior, current = before.get(field), after.get(field)
        if prior and current and _time(prior) > _time(current):
            self.attention.update_clock(uow, row['agent_id'], {field: prior})

    def reconcile(self, uow):
        """One bounded pass over every enrolled board; none of them can postpone another's occurrence.

        Each board is reconciled in its own savepoint. A board that cannot be read is rolled back and reported alone,
        so it cannot discard the other boards' occurrences or the timed duties that share this write unit."""
        from qorqut.agents.attention import enrolled_boards
        from qorqut.native_chat.nudges import isolated
        now = self._now()
        self.hooks.recover_expired(uow, now)
        for agent_id in enrolled_boards(uow):
            isolated(uow, 'Board reminder reconcile for ' + agent_id,
                     lambda agent_id=agent_id: self.reconcile_board(uow, agent_id, now), savepoint='reconcile_board')

    def reconcile_board(self, uow, agent_id, now):
        state = self.attention.state(uow, agent_id)
        counted = self.attention.counted_tasks(uow, agent_id)
        mode = 'normal' if any(item['mode'] == 'normal' for item in counted) else 'reassess' if counted else 'empty'
        kind = {'normal': 'board_normal', 'reassess': 'board_reassess'}.get(mode)
        active = uow.connection.execute("SELECT id,kind,state FROM attention_reminders WHERE agent_id=? "
            "AND kind IN ('board_normal','board_reassess') AND state IN ('pending','claimed')", (agent_id,)).fetchall()
        for row in active:
            if row['kind'] != kind and row['state'] == 'pending':
                uow.connection.execute("UPDATE attention_reminders SET state='cancelled',updated_at=?,revision=revision+1 "
                                       "WHERE id=? AND state='pending'", (now, row['id']))
        active = [row for row in active if row['state'] == 'claimed' or row['kind'] == kind]
        if not active:
            key = _board_key([(item['ref']['id'], item['task']['status']) for item in counted])
            if key is None or key == state.get('board_reminded_key'):
                changes = {field: value for field, value in (('board_mode', mode), ('board_due_at', None))
                           if state.get(field) != value}
                if changes:
                    self.attention.update_clock(uow, agent_id, changes)
                return
            if state.get('board_due_at') is not None:
                self.attention.update_clock(uow, agent_id, {'board_due_at': None})
        elif any(row['state'] == 'claimed' and row['kind'] != kind for row in active):
            return
        advice = clock_advice(uow, agent_id, self.attention, now, board_mode=mode)
        kind, due = advice.get('kind'), advice.get('due_at')
        if not kind or not due:
            return
        state = self.attention.state(uow, agent_id)
        previous = uow.connection.execute('SELECT * FROM attention_reminders WHERE agent_id=? AND kind=? '
            'AND focus_generation=? AND sequence=?', (agent_id, kind, state['focus_generation'],
                                                        advice['reminder_sequence'])).fetchone()
        if previous and previous['state'] == 'uncertain':
            # Keep the unresolved receipt under its old key and assign the owed occurrence a new sequence.
            self.attention.update_clock(uow, agent_id, {'reminder_sequence': advice['reminder_sequence'] + 1})
            advice = clock_advice(uow, agent_id, self.attention, now, board_mode=mode)
            kind, due = advice.get('kind'), advice.get('due_at')
            if not kind or not due:
                return
            state = self.attention.state(uow, agent_id)
            previous = None
        if previous and previous['state'] == 'cancelled':
            if previous['route'] == 'chat':
                from qorqut.native_chat import store
                native = store.input_by_key(uow.connection, agent_id, 'attention:' + previous['id'])
                self._settle_chat(uow, previous, native, now)
            elif previous['emission_started_at'] is None:
                uow.connection.execute("UPDATE attention_reminders SET state='pending',route=NULL,claim_token=NULL,"
                    'claim_consumer_id=NULL,claim_binding_generation=NULL,claim_expires_at=NULL,updated_at=?,revision=revision+1 '
                    "WHERE id=? AND state='cancelled' AND emission_started_at IS NULL", (now, previous['id']))
            advice = clock_advice(uow, agent_id, self.attention, now, board_mode=mode)
            kind, due = advice.get('kind'), advice.get('due_at')
            if not kind or not due:
                return
            state = self.attention.state(uow, agent_id)
        not_before = advice.get('chat_not_before') or due
        current = uow.connection.execute('SELECT state,due_at,not_before FROM attention_reminders '
            'WHERE agent_id=? AND kind=? AND focus_generation=? AND sequence=?',
            (agent_id, kind, state['focus_generation'], advice['reminder_sequence'])).fetchone()
        if current is not None and (current['state'] != 'pending' or
                (current['due_at'] == due and current['not_before'] == not_before)):
            return
        uow.connection.execute('INSERT INTO attention_reminders '
            '(id,agent_id,kind,focus_generation,sequence,due_at,not_before,workflow_run_id,blocked_since,state,created_at,updated_at,revision) '
            "VALUES(?,?,?,?,?,?,?,NULL,NULL,'pending',?,?,1) ON CONFLICT DO UPDATE SET due_at=excluded.due_at,"
            'not_before=excluded.not_before,updated_at=excluded.updated_at,revision=attention_reminders.revision+1 '
            "WHERE attention_reminders.state='pending' AND (attention_reminders.due_at<>excluded.due_at "
            'OR attention_reminders.not_before<>excluded.not_before)',
            (str(uuid4()), agent_id, kind, state['focus_generation'], advice['reminder_sequence'],
             due, not_before, now, now))

    def _settle_chat(self, uow, row, native, now, *, clear_board_key=True):
        state = native['state'] if native else 'pending'
        if state == 'submitting':
            return
        # Keep the transport's uncertainty as history. Exact marked transcript
        # evidence proves arrival, not processing, and consumes this occurrence
        # without typing it again. Ordinary uncertain inputs stay quarantined.
        evidence = json.loads(native.get('evidence_json') or '{}') if native else {}
        observed_at = (evidence.get('native_input_observed_at') if state == 'uncertain'
            and native.get('reason') == 'transcript_confirmed'
            and evidence.get('native_input_observed') is True else None)
        if state == 'submitted' or observed_at:
            delivered_at = observed_at or native['settled_at'] or native['updated_at']
            changed = uow.connection.execute("UPDATE attention_reminders SET state='submitted',native_input_id=?,"
                "delivered_at=?,updated_at=?,revision=revision+1 WHERE id=? AND state IN ('claimed','cancelled','uncertain') AND route='chat'",
                (native['id'], delivered_at, now, row['id']))
            if changed.rowcount:
                self._delivered(uow, row, delivered_at)
        elif state == 'uncertain':
            uow.connection.execute("UPDATE attention_reminders SET state='uncertain',native_input_id=?,updated_at=?,"
                "revision=revision+1 WHERE id=? AND state IN ('claimed','cancelled') AND route='chat'", (native['id'], now, row['id']))
        elif native is None or (state == 'failed' and (native['reason'] or '').startswith('not_typed:')):
            changed = uow.connection.execute("UPDATE attention_reminders SET state='pending',route=NULL,claim_token=NULL,"
                "claim_consumer_id=NULL,claim_binding_generation=NULL,claim_expires_at=NULL,updated_at=?,revision=revision+1 "
                "WHERE id=? AND state IN ('claimed','cancelled') AND route='chat'", (now, row['id']))
            if changed.rowcount and clear_board_key and row['kind'] in ('board_normal', 'board_reassess'):
                uow.connection.execute("UPDATE agent_attention SET board_reminded_key=NULL WHERE agent_id=? "
                    "AND NOT EXISTS (SELECT 1 FROM attention_reminders WHERE agent_id=? "
                    "AND kind IN ('board_normal','board_reassess') AND sequence>?)",
                    (row['agent_id'], row['agent_id'], row['sequence']))
        else:
            # An unrecognized input state cannot prove the occurrence was not typed.
            uow.connection.execute("UPDATE attention_reminders SET state='uncertain',native_input_id=?,updated_at=?,"
                "revision=revision+1 WHERE id=? AND state IN ('claimed','cancelled') AND route='chat'", (native['id'], now, row['id']))

    def _record_board_key(self, uow, agent, occurrence_id, token, key):
        self.runtime.application.ensure_writes_open(uow)
        return uow.connection.execute("UPDATE agent_attention SET board_reminded_key=? WHERE agent_id=? AND EXISTS "
            "(SELECT 1 FROM attention_reminders WHERE id=? AND agent_id=? AND state='claimed' AND route='chat' AND claim_token=?)",
            (key, agent, occurrence_id, agent, token)).rowcount == 1

    def _claim_chat(self, uow, agent):
        """The chat route's one unit: settle what earlier attempts left, then claim the due occurrence for chat.
        Returns what the attempt needs, or None when nothing is to be typed. Database work only, so the unit can
        be repeated."""
        from qorqut.agents.attention import enrolled_board
        from qorqut.native_chat import store
        self.runtime.application.ensure_writes_open(uow)
        if not enrolled_board(uow, agent):
            return None
        now = self._now()
        # Search for definitive receipts in SQL before applying the
        # bound, so old unresolved inputs cannot hide newer evidence.
        known = uow.connection.execute("SELECT r.* FROM attention_reminders r WHERE r.agent_id=? "
            "AND r.state='uncertain' AND r.route='chat' AND EXISTS (SELECT 1 FROM native_inputs n "
            "WHERE n.agent_id=r.agent_id AND n.source_key='attention:'||r.id AND (n.state='submitted' "
            "OR (n.state='uncertain' AND n.reason='transcript_confirmed' "
            "AND json_extract(n.evidence_json,'$.native_input_observed')=1 "
            "AND json_extract(n.evidence_json,'$.native_input_observed_at') IS NOT NULL)) "
            "AND NOT EXISTS (SELECT 1 FROM native_inputs newer WHERE newer.agent_id=n.agent_id "
            "AND newer.source_key=n.source_key AND newer.attempt>n.attempt)) ORDER BY r.updated_at,r.id LIMIT 10",
            (agent,)).fetchall()
        for uncertain in known:
            self._settle_chat(uow, uncertain, store.input_by_key(uow.connection, agent, 'attention:' + uncertain['id']), now)
        for claimed in uow.connection.execute("SELECT * FROM attention_reminders WHERE agent_id=? "
                "AND state='claimed' AND route='chat' LIMIT 10", (agent,)).fetchall():
            self._settle_chat(uow, claimed, store.input_by_key(uow.connection, agent, 'attention:' + claimed['id']), now)
        owner = uow.connection.execute('SELECT * FROM native_session_owners WHERE agent_id=?', (agent,)).fetchone()
        if not owner or owner['desired_state'] in ('paused', 'stopped') or store.waiting_inputs(uow.connection, agent):
            return None
        session = store.live_session(uow.connection, agent)
        if not session or session['conversation_id'] != owner['consumer_id']:
            # An agent that is asleep and on is woken for a reminder that is due: nothing is claimed here, the reminder stays
            # pending, and it is claimed and typed the ordinary way once the session is bound.
            return {'wake': True} if not session and self._due_for_chat(uow, agent, now) else None
        advice = clock_advice(uow, agent, self.attention, now)
        current = self.attention.state(uow, agent)
        if not advice.get('chat_eligible'):
            return None
        row = uow.connection.execute("SELECT * FROM attention_reminders WHERE agent_id=? AND state='pending' "
            'AND kind=? AND due_at=? AND sequence=? AND focus_generation=? LIMIT 1',
            (agent, advice.get('kind'), advice.get('due_at'), advice.get('reminder_sequence'),
             current['focus_generation'])).fetchone()
        if not row or not self.attention.reminder_eligible(uow, agent, consumer_id=owner['consumer_id'],
                binding_generation=owner['generation'], focus_generation=row['focus_generation'], kind=row['kind']):
            return None
        token = str(uuid4())
        expires = _stamp(_time(now) + timedelta(seconds=60))
        changed = uow.connection.execute("UPDATE attention_reminders SET state='claimed',route='chat',claim_token=?,"
            'claim_consumer_id=?,claim_binding_generation=?,claim_expires_at=?,updated_at=?,revision=revision+1 '
            "WHERE id=? AND state='pending' AND revision=?", (token, owner['consumer_id'], owner['generation'], expires, now,
            row['id'], row['revision']))
        if not changed.rowcount:
            return None
        return {'occurrence_id': row['id'], 'generation': row['focus_generation'], 'kind': row['kind'],
                'consumer': owner['consumer_id'], 'binding_generation': owner['generation'], 'token': token,
                'session': session}

    def _due_for_chat(self, uow, agent, now):
        """Whether a reminder is due for the chat route right now, for an agent with no live session (reads only)."""
        advice = clock_advice(uow, agent, self.attention, now)
        if not advice.get('chat_eligible') or advice.get('kind') == 'board_reassess':
            return False
        current = self.attention.state(uow, agent)
        return uow.connection.execute("SELECT 1 FROM attention_reminders WHERE agent_id=? AND state='pending' "
            'AND kind=? AND due_at=? AND sequence=? AND focus_generation=? LIMIT 1',
            (agent, advice.get('kind'), advice.get('due_at'), advice.get('reminder_sequence'),
             current['focus_generation'])).fetchone() is not None

    def _wake(self, chat, profile):
        """Start opening the asleep agent for its due reminder; never waits, and a refusal (off, paced, failing) leaves the reminder
        pending exactly as it was."""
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
        """At most one chat attempt, under the arbiter's existing agent lock."""
        from qorqut.native_chat import store
        from qorqut.native_chat.arbiter import StaleSession
        agent = profile['agent_id']
        chat = self.runtime.native_chat
        with chat.arbiter.locks(agent):
            with labelled(self.runtime.database, 'agents.attention_delivery.send_due'), self.runtime.database.read() as uow:
                receipts = uow.connection.execute("SELECT r.*,a.registration_id FROM attention_reminders r "
                    'JOIN agent_activity a ON a.agent_id=r.agent_id AND a.session_id=r.claim_consumer_id '
                    "WHERE r.agent_id=? AND r.route='hook' AND r.state IN ('claimed','uncertain') "
                    'AND r.emission_started_at IS NOT NULL ORDER BY r.updated_at LIMIT 10', (agent,)).fetchall()
            for receipt in receipts:
                self.hook_settle(agent, receipt['registration_id'], dict(receipt))
            with labelled(self.runtime.database, 'agents.attention_delivery.send_due'), self.runtime.database.read() as uow:
                from qorqut.agents.attention import enrolled_board
                if not enrolled_board(uow, agent):
                    return
            # Runs for every agent on every pass and usually finds nothing to settle and nothing due, so the
            # unit takes the writer only when it has a receipt to record or an occurrence to claim.
            claimed = self.runtime.database.write_if_needed(lambda uow: self._claim_chat(uow, agent),
                                                            operation='attention.reconcile_chat')
            if claimed is None:
                return
            if claimed.get('wake'):
                self._wake(chat, profile)
                return
            occurrence_id, generation, kind = claimed['occurrence_id'], claimed['generation'], claimed['kind']
            consumer, binding_generation = claimed['consumer'], claimed['binding_generation']
            token, session = claimed['token'], claimed['session']
            # Keep catalog loading and board projection out of SQLite's sole
            # writer. The existing checkpoint revalidates this exact claim
            # immediately before the native input is submitted.
            with labelled(self.runtime.database, 'agents.attention_delivery.send_due'), self.runtime.database.read() as uow:
                if kind in ('board_normal', 'board_reassess'):
                    text, key = self._text(uow, agent, kind, with_board_key=True)
                else:
                    text, key = self._text(uow, agent, kind), None
            if kind in ('board_normal', 'board_reassess'):
                with self.runtime.database.transaction(operation='attention.record_board_key') as uow:
                    if key is None:
                        row = uow.connection.execute('SELECT * FROM attention_reminders WHERE id=?', (occurrence_id,)).fetchone()
                        self._settle_chat(uow, row, None, self._now(), clear_board_key=False)
                        self.reconcile_board(uow, agent, self._now())
                        return
                    if not self._record_board_key(uow, agent, occurrence_id, token, key):
                        return
            observed = chat.probe.observe(profile)
            reconciled = chat.registry.reconcile(profile, observed)
            if not reconciled.live or not reconciled.session or reconciled.session['id'] != session['id']:
                with self.runtime.database.transaction(operation='attention.release_chat') as uow:
                    row = uow.connection.execute('SELECT * FROM attention_reminders WHERE id=?', (occurrence_id,)).fetchone()
                    self._settle_chat(uow, row, None, self._now())
                return

            def checkpoint():
                with self.runtime.database.transaction(operation='attention.chat_checkpoint') as uow:
                    self.runtime.application.ensure_writes_open(uow)
                    current = uow.connection.execute('SELECT * FROM attention_reminders WHERE id=?', (occurrence_id,)).fetchone()
                    now = self._now()
                    advice = clock_advice(uow, agent, self.attention, now)
                    if (not current or current['state'] != 'claimed' or current['claim_token'] != token
                            or advice.get('kind') != kind or advice.get('due_at') != current['due_at']
                            or advice.get('reminder_sequence') != current['sequence'] or not advice.get('chat_eligible')
                            or not self.attention.reminder_eligible(uow, agent, consumer_id=consumer,
                                binding_generation=binding_generation, focus_generation=generation, kind=kind)):
                        raise StaleSession()
            result = chat.arbiter.admit_nudge(agent, 'attention:' + occurrence_id, text,
                expected_binding=session['id'], metadata={'attention_reminder': occurrence_id}, on_checkpoint=checkpoint)
            with self.runtime.database.transaction(operation='attention.settle_chat') as uow:
                self.runtime.application.ensure_writes_open(uow)
                row = uow.connection.execute('SELECT * FROM attention_reminders WHERE id=?', (occurrence_id,)).fetchone()
                native = store.input_by_key(uow.connection, agent, 'attention:' + occurrence_id)
                self._settle_chat(uow, row, native, self._now())


class HookClaims:
    """CAS protocol shared by the authenticated hook and reconciliation pass.

    ``eligible`` must verify the current agent, binding, focus generation and
    hook deadline in the supplied transaction. ``delivered`` rearms only when
    the current focus and occurrence are still applicable.
    """

    def __init__(self, eligible, delivered):
        self.eligible = eligible
        self.delivered = delivered

    def begin(self, uow, claim, now):
        now = _stamp(_time(now))
        conn = uow.connection
        row = conn.execute('SELECT * FROM attention_reminders WHERE id=?', (claim['id'],)).fetchone()
        if (not row or row['state'] != 'claimed' or row['route'] != 'hook'
                or row['claim_token'] != claim['claim_token']
                or row['claim_consumer_id'] != claim['claim_consumer_id']
                or row['claim_binding_generation'] != claim['claim_binding_generation']
                or row['focus_generation'] != claim['focus_generation']
                or row['revision'] != claim['revision'] or row['emission_started_at'] is not None
                or _time(now) >= _time(row['claim_expires_at'])
                or not self.eligible(uow, row, claim['claim_consumer_id'], claim['claim_binding_generation'], now)):
            return False
        changed = conn.execute('UPDATE attention_reminders SET emission_started_at=?,updated_at=?,revision=revision+1 '
            "WHERE id=? AND state='claimed' AND revision=? AND claim_token=? AND emission_started_at IS NULL",
            (now, now, claim['id'], claim['revision'], claim['claim_token']))
        return changed.rowcount == 1

    def recover_expired(self, uow, now, *, agent_id=None):
        # A begun emission has crossed the uncertainty boundary. In particular,
        # a lost begin response cannot be treated as an unstarted emission.
        now = _stamp(_time(now))
        conn = uow.connection
        scope = ' AND agent_id=?' if agent_id is not None else ''
        parameters = (now, now, agent_id) if agent_id is not None else (now, now)
        # Both updates below take the writer even when no claim has expired, which is the usual case.
        if conn.execute("SELECT 1 FROM attention_reminders WHERE state='claimed' AND route='hook' AND claim_expires_at<=?"
                        + scope + ' LIMIT 1', parameters[1:]).fetchone() is None:
            return 0, 0
        uncertain = conn.execute("UPDATE attention_reminders SET state='uncertain',updated_at=?,revision=revision+1 "
            "WHERE state='claimed' AND route='hook' AND emission_started_at IS NOT NULL AND claim_expires_at<=?" + scope,
            parameters).rowcount
        pending = conn.execute("UPDATE attention_reminders SET state='pending',route=NULL,claim_token=NULL,"
            'claim_consumer_id=NULL,claim_binding_generation=NULL,claim_expires_at=NULL,updated_at=?,revision=revision+1 '
            "WHERE state='claimed' AND route='hook' AND emission_started_at IS NULL AND claim_expires_at<=?" + scope,
            parameters).rowcount
        return pending, uncertain

    def settle(self, uow, receipt, now):
        now = _stamp(_time(now))
        conn = uow.connection
        row = conn.execute('SELECT * FROM attention_reminders WHERE id=?', (receipt['id'],)).fetchone()
        if not row or row['route'] != 'hook' or row['claim_token'] != receipt['claim_token']:
            return False
        if (row['claim_consumer_id'] != receipt['claim_consumer_id']
                or row['claim_binding_generation'] != receipt['claim_binding_generation']
                or row['focus_generation'] != receipt['focus_generation'] or not row['emission_started_at']):
            return False
        flushed = receipt['delivered_at']
        if _time(flushed) < _time(row['emission_started_at']) or _time(flushed) > _time(now):
            return False
        if row['state'] == 'submitted':
            return row['delivered_at'] == flushed
        if row['state'] not in ('claimed', 'uncertain'):
            return False
        changed = conn.execute("UPDATE attention_reminders SET state='submitted',delivered_at=?,updated_at=?,revision=revision+1 "
            "WHERE id=? AND revision=? AND state IN ('claimed','uncertain') AND claim_token=?",
            (flushed, now, row['id'], row['revision'], receipt['claim_token']))
        if changed.rowcount != 1:
            return False
        self.delivered(uow, row, flushed)
        return True


def attach_attention_runtime(runtime):
    attention = AttentionRuntime(runtime)
    previous = runtime.inbox_nudges.reconcile

    def reconcile(uow):
        if previous:
            previous(uow)
        attention.reconcile(uow)

    runtime.inbox_nudges.reconcile = reconcile
    runtime.attention_runtime = attention
    return attention
