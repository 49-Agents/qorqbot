"""What ``watcher_report_send`` asks of each item before anything is written (docs/WATCHER.md §3).

Every item names its record, and the records decide whether it holds:

* ``stalled_work``: a Task that this run's ``watcher_stalled_list`` names, judged now (``stalled``);
* ``unrecorded_ask``: a request of the owner that this run checked with ``watcher_ask_check`` (``asks``), or a row of this
  run's ``watcher_promises_list`` (``promises``). A request does not hold when the item names a Task that was closed as
  done after it, with its results settled;
* ``someone_waiting``: a message of another agent to Ordubashy, sent inside the window and at least 2 hours before its
  end, that nothing has answered, and that this run checked with ``watcher_ask_check``: what was asked is often done
  without a word back.

One item that does not hold refuses the whole report, with one message that names every such item and why.
"""
from __future__ import annotations

from datetime import timedelta
import re

from qorqut_operations.records import public_ids

from qorqut.management.identity import configured_ordubashy
from qorqut.native_chat.fresh_runs import moment
from qorqut.sessions.schema import SESSIONS, UPDATES
from qorqut.trace import read

from .asks import ALL_SETTLED, Asks, check_receipt, results, to_coordinator
from .promises import Promises
from .stalled import Stalled

WAITED = timedelta(hours=2)            # how long before the window's end a message must have been sent
REFUSAL_MAX = 2000
REFUSED = 'The report was not sent. Take these items out or correct them, then send it again.'
NO_RECORD = 'There is no such record that you may read'
ASK_FIRST = 'Call watcher_ask_check for it first, and report it only if nothing there shows it was done or is held'
NOT_LISTED = "It is not on this run's watcher_stalled_list"
NOT_TO_ORDUBASHY = 'It is not a message to Ordubashy from another agent'
_NAME = re.compile(r'[^\W_]+')            # the words of an item among which a public id stands


def refusal_message(failed) -> str:
    """The refusal for the ``(position, record, reason)`` of the items that do not hold. The instruction comes first, so no
    cut can lose it; then as many items as fit, and how many more there are."""
    message = REFUSED
    for shown, (position, record, reason) in enumerate(failed):
        entry = f' Item {position} (record {record}): {reason}.'
        rest = len(failed) - shown - 1
        if len(message) + len(entry) + (len(f' and {rest} more') if rest else 0) > REFUSAL_MAX:
            return f'{message} and {rest + 1} more'
        message += entry
    return message


class Checks:
    def __init__(self, runtime, *, window):
        self.runtime, self.window = runtime, window
        self.promises = Promises(runtime)           # its rows, and how the Watcher's read access to a record is asked
        self.stalled = Stalled(runtime)
        self.asks = Asks(runtime, window=window)

    def refusal(self, ctx, run, items, now, uow) -> str | None:
        """The message that refuses the report, or None when every item holds. ``ctx`` is the Watcher at Global and ``run``
        its running run."""
        window = {'start': run['window_start'], 'end': run['window_end']}
        due = listed = None                     # each worked out once, and only when an item needs it
        failed = []
        for position, item in enumerate(items, 1):
            record = item['record']
            if item['kind'] == 'stalled_work':
                if due is None:
                    due = {task.id for task in self.stalled.due(ctx, uow, window, now)}
                reason = self.not_stalled(ctx, record, due, now, uow)
            elif item['kind'] == 'unrecorded_ask':
                if listed is None:
                    listed = self.listed(ctx, window, uow)
                reason = self.not_asked(ctx, run, item, listed, uow)
            else:
                reason = self.not_waiting(ctx, run, record, item.get('check_receipt'), uow)
            if reason:
                failed.append((position, record, reason))
        return refusal_message(failed) if failed else None

    # ----- stalled work ------------------------------------------------------------------------------------------------

    def not_stalled(self, ctx, record, due, now, uow) -> str | None:
        found = public_ids.resolve(uow.connection, record)
        identity = found[1] if found and found[0] == 'task' else record
        if identity in due:
            return None
        if self.promises.task(ctx, identity, uow) is None:
            return NO_RECORD
        return self.stalled.why_not(ctx, uow, identity, now) or NOT_LISTED

    # ----- an ask with no record ---------------------------------------------------------------------------------------

    def listed(self, ctx, window, uow) -> set[str]:
        """The ids the rows of the run's ``watcher_promises_list`` show: their source, Task and outcome."""
        rows = self.promises.read(ctx, window, uow)['items']
        return {identity for row in rows
                for identity in (row.get('source', {}).get('id'), row.get('task_id'), row.get('outcome_id')) if identity}

    def not_asked(self, ctx, run, item, listed, uow) -> str | None:
        record = item['record']
        if record in listed:
            return None
        if item.get('check_receipt') != check_receipt(run, record):
            return ASK_FIRST if self.happened_at(record) else NO_RECORD
        return self.closed_since(ctx, item, uow)

    def happened_at(self, record):
        """When the Trace event ``record`` happened, or None when there is none."""
        with self.window.trace.store() as trace:
            event = trace.execute('SELECT ts FROM events WHERE id=?', (record,)).fetchone()
        return read.parse_ts(event['ts']) if event else None

    def closed_since(self, ctx, item, uow) -> str | None:
        """Why a request does not hold when the item names, by its public id, a Task that was closed as done after it was
        made, with all its results settled. Any other Task it names says nothing: it may be one that does not hold the
        request."""
        finished = []
        for name in dict.fromkeys(_NAME.findall(f'{item["text"]} {item["evidence"]}')):
            found = public_ids.is_public(name) and public_ids.resolve(uow.connection, name)
            seen = found and self.promises.task(ctx, found[1], uow)
            if seen and seen[0].status == 'done' and results(uow, seen[0].id) == ALL_SETTLED:
                finished.append((name, moment(seen[1])))
        # An agent's message has a receipt of the same kind and no Trace event: it is no request of the owner.
        asked = finished and self.happened_at(item['record'])
        for name, closed_at in finished:
            if asked and closed_at > asked:
                return f'Task {name}, which it names, was closed as done after the request, with its results settled'
        return None

    # ----- someone waiting ---------------------------------------------------------------------------------------------

    def not_waiting(self, ctx, run, record, receipt, uow) -> str | None:
        """None when the message ``record`` still waits for Ordubashy and the run has checked it, else why not."""
        message = self.asks.message_of(ctx, record, uow)
        if message is None:
            return NO_RECORD
        lead, sender = configured_ordubashy(uow), message['sender']
        if not to_coordinator(message, lead, ctx.principal_id):
            return NOT_TO_ORDUBASHY
        sent, end = read.parse_ts(message['created_at']), read.parse_ts(run['window_end'])
        at = self.asks.when(message['created_at'])
        if not read.parse_ts(run['window_start']) <= sent < end:
            return f'It was sent at {at}, outside your window'
        if end - sent < WAITED:
            return f'It was sent at {at}, less than 2 hours before the end of your window'
        if uow.connection.execute(f"SELECT 1 FROM {UPDATES} WHERE event_id=? AND kind='done'",
                                  (message['event_id'],)).fetchone():
            return f'It is the done report of a session, sent at {at}, and asks nothing'
        answer = uow.connection.execute(
            'SELECT created_at FROM agent_messages WHERE current_sender_id=? AND current_recipient_id=? AND event_id>? '
            'ORDER BY event_id LIMIT 1', (lead, sender, message['event_id'])).fetchone()
        if answer:
            return f'Ordubashy sent that agent a message after it, at {self.asks.when(answer["created_at"])}'
        settled = self.settled_session(sender, lead, sent, uow)
        if settled:
            return settled
        return None if receipt == check_receipt(run, message['id']) else ASK_FIRST

    def settled_session(self, sender, lead, sent, uow) -> str | None:
        """For a session's message: whether Ordubashy has since sent to the session, or it has ended. A send is read from
        its saved receipt, which every ``sessions_send`` leaves, also one that reopens the session."""
        session = uow.connection.execute(f'SELECT state,ended_at FROM {SESSIONS} WHERE id=?', (sender,)).fetchone()
        if session is None:
            return None
        sends = [row['created_at'] for row in uow.connection.execute(
            "SELECT created_at FROM idempotency_receipts WHERE principal_id=? AND target_namespace='global' "
            "AND operation_name='sessions_send' AND json_extract(result_json,'$.status')='ok' "
            "AND json_extract(result_json,'$.data.session_id')=?", (lead, sender))]
        later = [value for value in sends if read.parse_ts(value) > sent]
        if later:
            return f'Ordubashy sent to that session after it, at {self.asks.when(min(later, key=read.parse_ts))}'
        if session['state'] == 'ended':
            return f'That session ended at {self.asks.when(session["ended_at"])}'
        return None


__all__ = ['Checks', 'REFUSAL_MAX', 'refusal_message']
