"""The Watcher's tools: its run's period, window timeline, promises, stalled Tasks and ask checks, and the one report it
may write. Only the active Watcher in person may call them; the host binds the run, so a report names none."""
from __future__ import annotations

from qorqut_operations.application.plans import PlanBuilder, apply_records, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.records import public_ids

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import WATCHER_ROLE
from qorqut.experience.access import at_global, declare
from qorqut.intake_contracts import SCHEMA_VERSION
from qorqut.management.identity import configured_ordubashy
from qorqut.sessions.store import direct_message

from .asks import Asks
from .checks import Checks
from .promises import Promises
from .runs import Runs, ordubashy
from .schema import ITEM_KINDS, ITEMS, KIND_LABELS, NOTE, RUNS
from .stalled import Stalled
from .window import Window, window_receipt

GLOBAL = {'scope': {'const': 'global'}}
IDENTITY = {'type': 'string', 'minLength': 1, 'maxLength': 100}
# A Trace event of the owner's, or an agent message by its public or internal id.
CHECKED_ID = {'type': 'string', 'minLength': 5, 'maxLength': 64, 'pattern': '^[0-9A-Za-z-]+$'}
_PROSE = {'type': 'string', 'minLength': 1, 'maxLength': 600}
ITEM = schema({'kind': {'enum': list(ITEM_KINDS)}, 'text': _PROSE, 'evidence': _PROSE, 'record': IDENTITY,
               'check_receipt': {'type': 'string', 'maxLength': 200}}, ('kind', 'text', 'evidence', 'record'))

DESCRIPTIONS = {
    'watcher_run_get': (
        'The period of this watch (the 8 hours before its slot), the time now, and Ordubashy\'s agent id and name. The '
        'opening of your run already holds this; use this only to read it again. Leave run_id out for your running run. '
        'Changes nothing.'),
    'watcher_window_read': (
        'Watcher only, in your running watch run. Your whole window as one compact timeline, oldest first, chosen and '
        'cut by the server. It lists what Ordubashy changed, also what was written to the context or a timeline. Read it '
        'to the end: call with no cursor, then with each next_cursor, until a page returns window_receipt, which '
        'watcher_report_send needs. Changes nothing.'),
    'watcher_promises_list': (
        'Watcher only, in your running watch run. The promises that went wrong in this run\'s window, worked out by the '
        'server: at most 50, newest first, each with its reason. Report one with the kind unrecorded_ask and its source, '
        'Task or outcome id as record. Changes nothing.'),
    'watcher_ask_check': (
        'Watcher only, in your running watch run. What the records show about one request of the owner, or one message '
        'of an agent to Ordubashy, from that message until now. record is the id (in [brackets]) of the owner\'s message '
        'to Ordubashy, of the owner\'s answer or comment on a card of Ordubashy\'s, or of the agent\'s message, no older '
        'than your window. Call it for every request you think was dropped and every agent you think is waiting, before '
        'you report it, and give the check_receipt it returns with the item. cards: Signoffs Ordubashy proposed in the '
        '30 minutes after the message, in time order, then later ones that share a word with it, best match first, 20 '
        'in all; about says to whom and what a send goes. A card in state applied that was delivered means it was done, '
        'whatever a message says. done: what Ordubashy did in those 30 minutes, also each card he rejected or '
        'cancelled, his browser work as one line. held_by: Tasks and reminders not yet due that share a word with it, '
        'first the Tasks he created or changed in those 30 minutes, then those whose title holds one; an open Task gives '
        'its next_step and, while snoozed, snoozed_until; a closed Task says under results whether its results are '
        'settled, and a request whose Task was closed as done was not dropped. mentions: what Ordubashy later said to '
        'the owner that shares a word with it; it is what was said, not proof. Changes nothing.'),
    'watcher_stalled_list': (
        'Watcher only, in your running watch run. The stalled Tasks this run is to name, worked out by the server: at '
        'most 50, past due first, then the longest without a change, each with its next step and workers. total counts '
        'those to name, stalled_now every Task that is stalled. Report one with the kind stalled_work and its id as '
        'record. Changes nothing.'),
    'watcher_report_send': (
        'Watcher only. End your running watch run with its report to Ordubashy: items (0 to 12 objects with kind, '
        'text, evidence and record; kind is unrecorded_ask, stalled_work or someone_waiting; text and evidence at most '
        '600 characters each) and summary, which is always needed; items may be left out when nothing was found. record '
        'is the id of the item\'s record: for unrecorded_ask the owner\'s message (with the check_receipt that '
        'watcher_ask_check gave for it) or a row of watcher_promises_list, for stalled_work a Task of '
        'watcher_stalled_list, for someone_waiting the agent\'s message (with its check_receipt too). It also needs the '
        'window_receipt that the last page of watcher_window_read returns. When the records do not bear an item out, the '
        'whole report is refused and the answer names each such item. With items it writes one direct message to '
        'Ordubashy; with none it sends nothing. Either way the run is done and cannot report again. More than 12 items '
        'is refused: keep the 12 that matter most.'),
}
_UNSENT = 'The report was not sent. '
_NO_RECIPIENT = _UNSENT + 'No active Ordubashy is configured to receive it.'
_NO_WINDOW = ' You have no running watch run, so there is no window to read.'


def watcher(app, ctx, uow):
    ctx = at_global(app, ctx, uow)
    if ctx.principal_kind != 'agent' or ctx.principal_id != active_role_holder(uow.connection, WATCHER_ROLE):
        raise DomainError('forbidden', 'This tool belongs to the Watcher')
    return ctx


def report_response(run, items):
    saved = [{'clause': f'c{position}', 'kind': item['kind']} for position, item in enumerate(items, 1)]
    return {'schema_version': SCHEMA_VERSION, 'saved': saved, 'remaining': [], 'missing': [], 'conflicts': [],
            'event_state': 'handled', 'run_state': run['state']}


def report_refusal(arguments, field_errors):
    if 'run_id' not in arguments:
        return None
    return (_UNSENT + 'Call watcher_report_send with items (0 to 12 objects with kind, text, evidence and record), '
            'summary and window_receipt, with no run_id.')


def report_body(items) -> str:
    lines = [NOTE, '']
    for number, item in enumerate(items, 1):
        lines += [f'{number}. [{KIND_LABELS[item["kind"]]}] {item["text"]}', f'    Evidence: {item["evidence"]}']
    return '\n'.join(lines)


class Watcher:
    def __init__(self, runtime, *, clock=utc_clock, runs=None, window=None):
        self.runtime, self.app, self.clock = runtime, runtime.application, clock
        self.runs = runs or Runs(runtime, clock=clock)
        self.window = window or Window(runtime)

    def register(self):
        def tool(name, properties, required=(), **options):
            declare(self.runtime.registry, name, schema({**GLOBAL, **properties}, required),
                    description=DESCRIPTIONS[name], **options)

        tool('watcher_run_get', {'run_id': IDENTITY}, read=self.run_get)
        tool('watcher_window_read', {'cursor': {'type': 'string', 'maxLength': 1000}}, read=self.window_read)
        tool('watcher_promises_list', {}, read=self.promises_list)
        tool('watcher_ask_check', {'record': CHECKED_ID}, ('record',), read=self.ask_check)
        tool('watcher_stalled_list', {}, read=self.stalled_list)
        tool('watcher_report_send', {
            'items': {'type': 'array', 'items': ITEM},
            'summary': {'type': 'string', 'minLength': 1, 'maxLength': 4000},
            # Optional here so that our own words answer a report without it.
            'window_receipt': {'type': 'string', 'maxLength': 200}},
            ('summary',), prepare=self.report_prepare, apply=self.report_apply,
            replay_validator=self.report_replay, describe_refusal=report_refusal)
        self.runtime.watcher = self
        return self

    def builder(self, ctx, name, args, title):
        return PlanBuilder(ctx, name, args, title, clock=self.clock, namespace='global',
                           affected_scope={'kind': 'global'})

    def run_get(self, ctx, args, options, uow):
        ctx = watcher(self.app, ctx, uow)
        identity = args.get('run_id')
        if identity is None:
            identity = self.running_id(ctx, uow)
            if identity is None:
                raise DomainError('not_found', 'You have no running watch run. Name a run with run_id.')
        else:
            named = public_ids.resolve(uow.connection, identity)    # the opening carries the public id
            identity = named[1] if named else identity
        found = uow.repository(RUNS).get(identity)
        if found is None:
            raise DomainError('not_found', 'No watch run has this id; the kickoff names the running one')
        return {'run_id': found['id'], 'state': found['state'],
                'period': {'start': found['window_start'], 'end': found['window_end']},
                'now': timestamp(self.clock), 'ordubashy': ordubashy(uow)}

    def _running(self, ctx, uow, refusal):
        identity = self.running_id(ctx, uow)
        if identity is None:
            raise DomainError('invalid_transition', refusal)
        return uow.repository(RUNS).get(identity)

    def _watching(self, ctx, uow, refusal):
        """``(context of the Watcher, its running run, that run's window)``."""
        ctx = watcher(self.app, ctx, uow)
        run = self._running(ctx, uow, refusal)
        return ctx, run, {'start': run['window_start'], 'end': run['window_end']}

    def window_read(self, ctx, args, options, uow):
        ctx, run, _ = self._watching(ctx, uow, 'Nothing was read.' + _NO_WINDOW)
        return self.window.page(run, ctx.principal_id, args.get('cursor'), uow)

    def promises_list(self, ctx, args, options, uow):
        ctx, _, window = self._watching(ctx, uow, 'No promises were read.' + _NO_WINDOW)
        return Promises(self.runtime).read(ctx, window, uow)

    def stalled_list(self, ctx, args, options, uow):
        ctx, _, window = self._watching(ctx, uow, 'No Tasks were read.' + _NO_WINDOW)
        return Stalled(self.runtime).read(ctx, window, uow, self.clock())

    def ask_check(self, ctx, args, options, uow):
        ctx, run, _ = self._watching(
            ctx, uow, 'Nothing was checked. You have no running watch run, so there is no window.')
        return Asks(self.runtime, window=self.window).check(ctx, run, args['record'], uow)

    @staticmethod
    def running_id(ctx, uow):
        found = uow.connection.execute(f"SELECT id FROM {RUNS} WHERE state='running' AND agent_id=? "
                                       'ORDER BY started_at, id LIMIT 1', (ctx.principal_id,)).fetchone()
        return found['id'] if found else None

    def own_run(self, ctx, uow):
        return self._running(ctx, uow, _UNSENT + 'You have no running watch run: a run takes one report, so do not send '
                                                 'one again.')

    def report_prepare(self, ctx, args, options, uow):
        ctx = watcher(self.app, ctx, uow)
        run = self.own_run(ctx, uow)
        if args.get('window_receipt') != window_receipt(run):
            raise DomainError('validation_error', _UNSENT + 'You have not read your window to its end. Call '
                                                  'watcher_window_read with your last next_cursor until it returns '
                                                  'window_receipt, then send the report with it.')
        items = args.get('items', [])
        if len(items) > 12:
            raise DomainError('validation_error', _UNSENT + 'The Watcher sends at most 12 items: keep the 12 that matter '
                                                  'most and leave the rest for another hour.')
        message_id = None
        if items:
            message_id = new_id()
            if configured_ordubashy(uow) is None:
                raise DomainError('operation_unavailable', _NO_RECIPIENT)
            refused = Checks(self.runtime, window=self.window).refusal(ctx, run, items, self.clock(), uow)
            if refused:
                raise DomainError('validation_error', refused)
        builder = self.builder(ctx, 'watcher_report_send', args, 'Send the watch report')
        for position, item in enumerate(items, 1):
            identity = new_id()
            builder.record(ITEMS, identity, None, {
                'id': identity, 'run_id': run['id'], 'position': position, 'kind': item['kind'], 'text': item['text'],
                'evidence': item['evidence'], 'created_at': builder.at}, label=f'Item {position}')
        result = {'summary': args['summary'], 'item_count': len(items), 'message_id': message_id,
                  'body': report_body(items) if items else None, 'records': [item['record'] for item in items]}
        builder.record(RUNS, run['id'], run, {'state': 'done', 'finished_at': builder.at, 'result_json': result},
                       label='Watch run')
        return builder.build()

    def report_apply(self, ctx, plan, uow):
        ctx = watcher(self.app, ctx, uow)
        args = plain(plan.arguments)
        run = self.own_run(ctx, uow)
        # The plan's run target is the run bound when the report was prepared.
        bound, = (target.resource.resource_id for target in plan.expected_targets
                  if target.resource.resource_type == RUNS)
        if run['id'] != bound:
            raise DomainError('invalid_transition',
                              _UNSENT + 'The run it was prepared for is no longer your running run.')
        changed = next(row for row in apply_records(ctx, plan, uow) if row['id'] == run['id'])
        items = args.get('items', [])
        if items:
            self.send(uow, ctx, report_body(items), changed['result_json']['message_id'])
        return report_response(changed, items)

    def report_replay(self, ctx, args, result, uow):
        """A successful report ends its run, so a caller with a running run is not retrying that report."""
        ctx = watcher(self.app, ctx, uow)
        if self.running_id(ctx, uow) is not None:
            raise DomainError('idempotency_conflict', _UNSENT + 'This idempotency_key was used for an earlier watch: '
                                                      'send the report again with a new idempotency_key.')

    def send(self, uow, ctx, body, message_id):
        recipient = configured_ordubashy(uow)
        if recipient is None:
            raise DomainError('operation_unavailable', _NO_RECIPIENT)
        direct_message(uow.connection, message_id, ctx.principal_id, recipient, body, timestamp(self.clock))
