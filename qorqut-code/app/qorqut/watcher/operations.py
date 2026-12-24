"""The Watcher's tools: the period to read, its whole window as one timeline, what the server worked out from the
records, what the records show about one request of the owner, and the one report it may write.

``watcher_run_get`` answers a run's period, the time now and who Ordubashy is: the run named by ``run_id`` (its public or
internal id), else the caller's running run. Each run stands alone; nothing of earlier runs is shown.

``watcher_window_read`` is the running run's whole window as one compact timeline, page by page (``window``). Only its
last page returns ``window_receipt``, which the report asks for. Who may call it, and when, is as for the next.

``watcher_promises_list`` is the server's own list of the promises that went wrong in the running run's window
(``promises``). Only the active Watcher in person may call it, and only while a run of its own is running.
``watcher_stalled_list`` is, under the same conditions, the server's list of the stalled Tasks the running run is to name
(``stalled``).

``watcher_ask_check`` is what the records show about one request of the owner, or one agent's message to Ordubashy, in the
running run's window (``asks``), for the Watcher to read before it says the request was dropped or the agent is waiting.
Only the active Watcher in person may call it, while a run of its own is running.

``watcher_report_send`` is the Watcher's only write. Only the active holder of the role, in person, on its own running
run, may call it, and only with the ``window_receipt`` of that run. Every item names its record, and one that the records
do not bear out refuses the whole report (``checks``). With one or more items it writes one direct message to Ordubashy,
composed here: the note of ``docs/WATCHER.md`` word for word, then the items numbered with their evidence. With no items it
sends nothing. Either way it stores the items, marks the run ``done`` and records the summary, the item count, the message
id, the body as sent and the items' records on the run, which is the log of the Watcher's work. The host binds the run:
the call names none, and a second report, or one with no running run, is refused. A saved receipt is replayed only while
the caller has no running run.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, apply_records, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.records import public_ids

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import WATCHER_ROLE
from qorqut.intake_contracts import SCHEMA_VERSION
from qorqut.management.identity import configured_ordubashy

from .asks import Asks
from .checks import Checks
from .promises import Promises
from .runs import Runs, ordubashy, stamp
from .schema import ITEMS, ITEM_KINDS, KIND_LABELS, NOTE, RUNS
from .stalled import Stalled
from .window import Window, window_receipt

GLOBAL = {'scope': {'const': 'global'}}
IDENTITY = {'type': 'string', 'minLength': 1, 'maxLength': 100}
# A Trace event of the owner's, or an agent message by its public or internal id.
CHECKED_ID = {'type': 'string', 'minLength': 5, 'maxLength': 64, 'pattern': '^[0-9A-Za-z-]+$'}
ITEM = schema({
    'kind': {'enum': list(ITEM_KINDS)},
    'text': {'type': 'string', 'minLength': 1, 'maxLength': 600},
    'evidence': {'type': 'string', 'minLength': 1, 'maxLength': 600},
    'record': IDENTITY,
    'check_receipt': {'type': 'string', 'maxLength': 200}}, ('kind', 'text', 'evidence', 'record'))

DESCRIPTIONS = {
    'watcher_run_get': (
        'The period of this watch (the 8 hours before its slot), the time now, and Ordubashy\'s agent id and name. The '
        'opening of your run already holds this; use this only to read it again. Leave run_id out for your running run. '
        'Changes nothing.'),
    'watcher_window_read': (
        'Watcher only, in your running watch run. Your whole window as one compact timeline, oldest first, chosen and cut '
        'by the server. It lists what Ordubashy changed, also what was written to the context or a timeline. Read it to '
        'the end: call with no cursor, then with each next_cursor, until a page returns window_receipt, which '
        'watcher_report_send needs. Changes nothing.'),
    'watcher_promises_list': (
        'Watcher only, in your running watch run. The promises that went wrong in this run\'s window, worked out by the '
        'server: at most 50, newest first, each with its reason. Report one with the kind unrecorded_ask and its source, '
        'Task or outcome id as record. Changes nothing.'),
    'watcher_ask_check': (
        'Watcher only, in your running watch run. What the records show about one request of the owner, or one message of '
        'an agent to Ordubashy, from that message until now. record is the id (in [brackets]) of the owner\'s message to '
        'Ordubashy, of the owner\'s answer or comment on a card of Ordubashy\'s, or of the agent\'s message, no older than '
        'your window. Call it for every request you think was dropped and every agent you think is waiting, before you '
        'report it, and give the check_receipt it returns with the item. cards: Signoffs Ordubashy proposed in the 30 '
        'minutes after the message, in time order, then later ones '
        'that share a word with it, best match first, 20 in all; about says to whom and what a send goes. A card in state '
        'applied that was delivered means it was done, whatever a message says. done: what Ordubashy did in those 30 '
        'minutes, also each card he rejected or cancelled, his browser work as one line. held_by: Tasks and reminders '
        'not yet due that share a word with it, first the Tasks he created or changed in those 30 minutes, then those '
        'whose title holds one; an open Task gives its next_step and, while snoozed, snoozed_until; a closed Task says '
        'under results whether its results are settled, and a request whose Task was closed as done was not dropped. '
        'mentions: what Ordubashy later said to the owner that shares a word with it; it is what was said, not proof. '
        'Changes nothing.'),
    'watcher_stalled_list': (
        'Watcher only, in your running watch run. The stalled Tasks this run is to name, worked out by the server: at '
        'most 50, past due first, then the longest without a change, each with its next step and workers. total counts '
        'those to name, stalled_now every Task that is stalled. Report one with the kind stalled_work and its id as record. '
        'Changes nothing.'),
    'watcher_report_send': (
        'Watcher only. End your running watch run with its report to Ordubashy: items (0 to 12 objects with kind, '
        'text, evidence and record; kind is unrecorded_ask, stalled_work or someone_waiting; text and evidence at most 600 '
        'characters each) and summary, which is always needed; items may be left out when nothing was found. record is '
        'the id of the item\'s record: for unrecorded_ask the owner\'s message (with the check_receipt that '
        'watcher_ask_check gave for it) or a row of watcher_promises_list, for stalled_work a Task of '
        'watcher_stalled_list, for someone_waiting the agent\'s message (with its check_receipt too). It also needs the '
        'window_receipt that the last page of watcher_window_read returns. When the records do not bear an item out, the '
        'whole report is refused and the answer names each such item. With items it writes one direct message to '
        'Ordubashy; with none it sends nothing. Either way the run is done and cannot report again. More than 12 items is '
        'refused: keep the 12 that matter most.'),
}


def at_global(app, ctx, uow):
    return app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)


def watcher(app, ctx, uow):
    """The active Watcher in person, at Global: never the owner, another agent or a delegated identity."""
    ctx = at_global(app, ctx, uow)
    if (ctx.principal_kind != 'agent'
            or ctx.principal_id != active_role_holder(uow.connection, WATCHER_ROLE)):
        raise DomainError('forbidden', 'This tool belongs to the Watcher')
    return ctx


def run_view(run):
    return {'id': run['id'], 'state': run['state'], 'scheduled_for': run['slot'],
            'period': {'start': run['window_start'], 'end': run['window_end']}, 'attempts': run['attempts'],
            'started_at': run['started_at'], 'finished_at': run['finished_at'], 'result': run['result_json']}


def report_response(run, items):
    """The receipt of a saved report: each item as a clause by its position, with the Watcher's own kind. The run
    row keeps the summary, the item count, the message id and the body."""
    return {'schema_version': SCHEMA_VERSION,
            'saved': [{'clause': f'c{position}', 'kind': item['kind']} for position, item in enumerate(items, 1)],
            'remaining': [], 'missing': [], 'conflicts': [], 'event_state': 'handled', 'run_state': run['state']}


def report_refusal(arguments, field_errors):
    """A report that names a run is told the exact call."""
    if 'run_id' in arguments:
        return ('The report was not sent. Call watcher_report_send with items (0 to 12 objects with kind, text, '
                'evidence and record), summary and window_receipt, with no run_id.')
    return None


def report_body(items) -> str:
    """The one message to Ordubashy: the note word for word, a blank line, then each item numbered with its evidence."""
    lines = [NOTE, '']
    for number, item in enumerate(items, 1):
        lines.append(f'{number}. [{KIND_LABELS[item["kind"]]}] {item["text"]}')
        lines.append(f'    Evidence: {item["evidence"]}')
    return '\n'.join(lines)


class Watcher:
    def __init__(self, runtime, *, clock=utc_clock, runs=None, window=None):
        self.runtime, self.app, self.clock = runtime, runtime.application, clock
        self.runs = runs or Runs(runtime, clock=clock)
        self.window = window or Window(runtime)

    def register(self):
        # Which role may call which tool is the host's policy (``composition.policy._watcher``); each handler below
        # proves the exact identity again.
        base = dict(scope_kinds=frozenset({'global'}), global_capability='read_global_context', supports_signoff=False,
                    resolve_namespace=lambda ctx, args: 'global')
        agent = frozenset({'mcp'})
        self.runtime.registry.register(OperationDescriptor(
            'watcher_run_get', schema({**GLOBAL, 'run_id': IDENTITY}), description=DESCRIPTIONS['watcher_run_get'],
            effect_kind='read', read=self.run_get, exposure=agent, **base))
        self.runtime.registry.register(OperationDescriptor(
            'watcher_window_read', schema({**GLOBAL, 'cursor': {'type': 'string', 'maxLength': 1000}}),
            description=DESCRIPTIONS['watcher_window_read'], effect_kind='read', read=self.window_read, exposure=agent, **base))
        self.runtime.registry.register(OperationDescriptor(
            'watcher_promises_list', schema(GLOBAL), description=DESCRIPTIONS['watcher_promises_list'],
            effect_kind='read', read=self.promises_list, exposure=agent, **base))
        self.runtime.registry.register(OperationDescriptor(
            'watcher_ask_check', schema({**GLOBAL, 'record': CHECKED_ID}, ('record',)),
            description=DESCRIPTIONS['watcher_ask_check'], effect_kind='read', read=self.ask_check, exposure=agent, **base))
        self.runtime.registry.register(OperationDescriptor(
            'watcher_stalled_list', schema(GLOBAL), description=DESCRIPTIONS['watcher_stalled_list'],
            effect_kind='read', read=self.stalled_list, exposure=agent, **base))
        self.runtime.registry.register(OperationDescriptor(
            'watcher_report_send',
            schema({**GLOBAL, 'items': {'type': 'array', 'items': ITEM},
                    'summary': {'type': 'string', 'minLength': 1, 'maxLength': 4000},
                    # Optional here so that our own words answer a report without it.
                    'window_receipt': {'type': 'string', 'maxLength': 200}},
                   ('summary',)),
            description=DESCRIPTIONS['watcher_report_send'], effect_kind='records', prepare=self.report_prepare,
            apply=self.report_apply, replay_validator=self.report_replay, describe_refusal=report_refusal, exposure=agent,
            **base))
        self.runtime.watcher = self
        return self

    def builder(self, ctx, name, args, title):
        return PlanBuilder(ctx, name, args, title, clock=self.clock, namespace='global', affected_scope={'kind': 'global'})

    # ----- the read ----------------------------------------------------------------------------------------------------

    def run_get(self, ctx, args, options, uow):
        ctx = watcher(self.app, ctx, uow)
        identity = args.get('run_id')
        if identity is None:
            identity = self.running_id(ctx, uow)
            if identity is None:
                raise DomainError('not_found', 'You have no running watch run. Name a run with run_id.')
        else:
            # The public id the opening carries, or the internal id.
            named = public_ids.resolve(uow.connection, identity)
            identity = named[1] if named else identity
        found = uow.repository(RUNS).get(identity)
        if found is None:
            raise DomainError('not_found', 'No watch run has this id; the kickoff names the running one')
        now = self.clock()
        return {'run_id': found['id'], 'state': found['state'],
                'period': {'start': found['window_start'], 'end': found['window_end']},
                'now': timestamp(lambda: now), 'ordubashy': ordubashy(uow)}

    def window_read(self, ctx, args, options, uow):
        ctx = watcher(self.app, ctx, uow)
        identity = self.running_id(ctx, uow)
        if identity is None:
            raise DomainError('invalid_transition', 'Nothing was read. You have no running watch run, so there is no window '
                                                    'to read.')
        return self.window.page(uow.repository(RUNS).get(identity), ctx.principal_id, args.get('cursor'), uow)

    def promises_list(self, ctx, args, options, uow):
        ctx = watcher(self.app, ctx, uow)
        identity = self.running_id(ctx, uow)
        if identity is None:
            raise DomainError('invalid_transition', 'No promises were read. You have no running watch run, so there is no '
                                                    'window to read.')
        run = uow.repository(RUNS).get(identity)
        return Promises(self.runtime).read(ctx, {'start': run['window_start'], 'end': run['window_end']}, uow)

    def stalled_list(self, ctx, args, options, uow):
        ctx = watcher(self.app, ctx, uow)
        identity = self.running_id(ctx, uow)
        if identity is None:
            raise DomainError('invalid_transition', 'No Tasks were read. You have no running watch run, so there is no '
                                                    'window to read.')
        run = uow.repository(RUNS).get(identity)
        return Stalled(self.runtime).read(ctx, {'start': run['window_start'], 'end': run['window_end']}, uow, self.clock())

    def ask_check(self, ctx, args, options, uow):
        ctx = watcher(self.app, ctx, uow)
        identity = self.running_id(ctx, uow)
        if identity is None:
            raise DomainError('invalid_transition', 'Nothing was checked. You have no running watch run, so there is no '
                                                    'window.')
        return Asks(self.runtime, window=self.window).check(ctx, uow.repository(RUNS).get(identity), args['record'], uow)

    # ----- the report --------------------------------------------------------------------------------------------------

    @staticmethod
    def running_id(ctx, uow):
        """The id of the caller's running run, or None."""
        found = uow.connection.execute(f"SELECT id FROM {RUNS} WHERE state='running' AND agent_id=? ORDER BY started_at, id "
                                       'LIMIT 1', (ctx.principal_id,)).fetchone()
        return found['id'] if found else None

    def own_run(self, ctx, uow):
        """The Watcher's own running run: the host names it, never the model."""
        identity = self.running_id(ctx, uow)
        if identity is None:
            raise DomainError('invalid_transition', 'The report was not sent. You have no running watch run: a run takes one '
                                                    'report, so do not send one again.')
        return uow.repository(RUNS).get(identity)

    def report_prepare(self, ctx, args, options, uow):
        ctx = watcher(self.app, ctx, uow)
        run = self.own_run(ctx, uow)
        if args.get('window_receipt') != window_receipt(run):
            raise DomainError('validation_error', 'The report was not sent. You have not read your window to its end. Call '
                                                  'watcher_window_read with your last next_cursor until it returns '
                                                  'window_receipt, then send the report with it.')
        items = args.get('items', [])
        if len(items) > 12:
            raise DomainError('validation_error', 'The report was not sent. The Watcher sends at most 12 items: keep the 12 '
                                                  'that matter most and leave the rest for another hour.')
        message_id = new_id() if items else None
        if items and configured_ordubashy(uow) is None:
            raise DomainError('operation_unavailable', 'The report was not sent. No active Ordubashy is configured to receive it.')
        if items:
            refused = Checks(self.runtime, window=self.window).refusal(ctx, run, items, self.clock(), uow)
            if refused:
                raise DomainError('validation_error', refused)
        builder = self.builder(ctx, 'watcher_report_send', args, 'Send the watch report')
        for position, item in enumerate(items, 1):
            identity = new_id()
            builder.record(ITEMS, identity, None, {
                'id': identity, 'run_id': run['id'], 'position': position, 'kind': item['kind'], 'text': item['text'],
                'evidence': item['evidence'], 'created_at': builder.at}, label=f'Item {position}')
        builder.record(RUNS, run['id'], run, {
            'state': 'done', 'finished_at': builder.at,
            'result_json': {'summary': args['summary'], 'item_count': len(items), 'message_id': message_id,
                            'body': report_body(items) if items else None,
                            'records': [item['record'] for item in items]}}, label='Watch run')
        return builder.build()

    def report_apply(self, ctx, plan, uow):
        ctx = watcher(self.app, ctx, uow)
        args = plain(plan.arguments)
        run = self.own_run(ctx, uow)
        # The plan's run target is the run bound when the report was prepared.
        bound, = (target.resource.resource_id for target in plan.expected_targets if target.resource.resource_type == RUNS)
        if run['id'] != bound:
            raise DomainError('invalid_transition', 'The report was not sent. The run it was prepared for is no longer your '
                                                    'running run.')
        rows = apply_records(ctx, plan, uow)
        changed = next(row for row in rows if row['id'] == run['id'])
        items = args.get('items', [])
        if items:
            self.send(uow, ctx, report_body(items), changed['result_json']['message_id'])
        return report_response(changed, items)

    def report_replay(self, ctx, args, result, uow):
        """A saved report never stands in for another run's. A successful report ends its run, so a caller that has a
        running run now is not retrying that report."""
        ctx = watcher(self.app, ctx, uow)
        if self.running_id(ctx, uow) is not None:
            raise DomainError('idempotency_conflict', 'The report was not sent. This idempotency_key was used for an earlier '
                                                      'watch: send the report again with a new idempotency_key.')

    def send(self, uow, ctx, body, message_id):
        """The one direct message to Ordubashy, written as ``agents_message_send`` writes one, so the normal inbox nudge
        delivers it."""
        recipient = configured_ordubashy(uow)
        if recipient is None:
            raise DomainError('operation_unavailable', 'The report was not sent. No active Ordubashy is configured to receive it.')
        now = timestamp(self.clock)
        event_id = uow.connection.execute(
            'INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,created_at) '
            "VALUES(NULL,'agent_messages',?,?,'direct_message',?,?)",
            (message_id, ctx.principal_id, body[:160], now)).lastrowid
        uow.connection.execute(
            'INSERT INTO agent_messages(id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,body,created_at,'
            'current_sender_id,current_recipient_id) VALUES(?,?,NULL,?,?,NULL,?,?,?,?,?)',
            (message_id, event_id, ctx.principal_id, recipient, message_id, body, now, ctx.principal_id, recipient))
        uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (recipient, event_id))


__all__ = ['DESCRIPTIONS', 'ITEM', 'Watcher', 'report_body', 'run_view']