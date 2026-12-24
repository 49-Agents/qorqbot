"""The Watcher's two tools: the period to read, and the one report it may write.

``watcher_run_get`` is the read a run starts with: the run's period, the time now and who Ordubashy is. Each run stands
alone; nothing of earlier runs is shown.

``watcher_report_send`` is the Watcher's only write. Only the active holder of the role, in person, on its own running
run, may call it. With one or more items it writes one direct message to Ordubashy, composed here: the note of
``docs/WATCHER.md`` word for word, then the items numbered with their evidence. With no items it sends nothing. Either way
it stores the items, marks the run ``done`` and records the summary, the item count, the message id and the body as sent on
the run, which is the log of the Watcher's work. A second call for the same run is refused.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, apply_records, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, new_id, plain

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import WATCHER_ROLE
from qorqut.management.identity import configured_ordubashy

from .runs import Runs, stamp
from .schema import ITEMS, ITEM_KINDS, KIND_LABELS, NOTE, RUNS

GLOBAL = {'scope': {'const': 'global'}}
IDENTITY = {'type': 'string', 'minLength': 1, 'maxLength': 100}
ITEM = schema({
    'kind': {'enum': list(ITEM_KINDS)},
    'text': {'type': 'string', 'minLength': 1, 'maxLength': 600},
    'evidence': {'type': 'string', 'minLength': 1, 'maxLength': 600}}, ('kind', 'text', 'evidence'))

DESCRIPTIONS = {
    'watcher_run_get': (
        'The period of this watch (the 8 hours before its slot), the time now, and Ordubashy\'s agent id and name. Call '
        'it first in the run. Changes nothing.'),
    'watcher_report_send': (
        'Watcher only. End the running watch run with its report to Ordubashy: run_id, items (0 to 12 objects with kind, '
        'text and evidence; kind is unrecorded_ask, stalled_work or someone_waiting; text and evidence at most 600 '
        'characters each), and summary. With items it writes one direct message to Ordubashy; with none it sends nothing. '
        'Either way the run is done and cannot report again. More than 12 items is refused: keep the 12 that matter most.'),
}


def at_global(app, ctx, uow):
    return app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)


def watcher(app, ctx, uow):
    """The active Watcher in person, at Global: never the owner, another agent or a delegated identity."""
    ctx = at_global(app, ctx, uow)
    if (ctx.principal_kind != 'agent' or ctx.delegation_assignment_id is not None
            or ctx.principal_id != active_role_holder(uow.connection, WATCHER_ROLE)):
        raise DomainError('forbidden', 'This tool belongs to the Watcher')
    return ctx


def run_view(run):
    return {'id': run['id'], 'state': run['state'], 'scheduled_for': run['slot'],
            'period': {'start': run['window_start'], 'end': run['window_end']}, 'attempts': run['attempts'],
            'started_at': run['started_at'], 'finished_at': run['finished_at'], 'result': run['result_json']}


def report_body(items) -> str:
    """The one message to Ordubashy: the note word for word, a blank line, then each item numbered with its evidence."""
    lines = [NOTE, '']
    for number, item in enumerate(items, 1):
        lines.append(f'{number}. [{KIND_LABELS[item["kind"]]}] {item["text"]}')
        lines.append(f'    Evidence: {item["evidence"]}')
    return '\n'.join(lines)


class Watcher:
    def __init__(self, runtime, *, clock=utc_clock, runs=None):
        self.runtime, self.app, self.clock = runtime, runtime.application, clock
        self.runs = runs or Runs(runtime, clock=clock)

    def register(self):
        # Which role may call which tool is the host's policy (``composition.policy._watcher``); each handler below
        # proves the exact identity again.
        base = dict(scope_kinds=frozenset({'global'}), global_capability='read_global_context', supports_signoff=False,
                    resolve_namespace=lambda ctx, args: 'global')
        agent = frozenset({'mcp'})
        self.runtime.registry.register(OperationDescriptor(
            'watcher_run_get', schema({**GLOBAL, 'run_id': IDENTITY}, ('run_id',)), description=DESCRIPTIONS['watcher_run_get'],
            effect_kind='read', read=self.run_get, exposure=agent, **base))
        self.runtime.registry.register(OperationDescriptor(
            'watcher_report_send',
            schema({**GLOBAL, 'run_id': IDENTITY, 'items': {'type': 'array', 'items': ITEM},
                    'summary': {'type': 'string', 'minLength': 1, 'maxLength': 4000}},
                   ('run_id', 'items', 'summary')),
            description=DESCRIPTIONS['watcher_report_send'], effect_kind='records', prepare=self.report_prepare,
            apply=self.report_apply, exposure=agent, **base))
        self.runtime.watcher = self
        return self

    def builder(self, ctx, name, args, title):
        return PlanBuilder(ctx, name, args, title, clock=self.clock, namespace='global', affected_scope={'kind': 'global'})

    # ----- the read ----------------------------------------------------------------------------------------------------

    def run_get(self, ctx, args, options, uow):
        watcher(self.app, ctx, uow)
        found = uow.repository(RUNS).get(args['run_id'])
        if found is None:
            raise DomainError('not_found', 'No watch run has this id; the kickoff names the running one')
        now = self.clock()
        return {'run_id': found['id'], 'state': found['state'],
                'period': {'start': found['window_start'], 'end': found['window_end']},
                'now': timestamp(lambda: now), 'ordubashy': self.ordubashy(uow)}

    @staticmethod
    def ordubashy(uow):
        identity = configured_ordubashy(uow)
        if identity is None:
            return {'agent_id': None, 'name': None}
        found = uow.connection.execute('SELECT display_name FROM principals WHERE id=?', (identity,)).fetchone()
        return {'agent_id': identity, 'name': found['display_name'] if found else None}

    # ----- the report --------------------------------------------------------------------------------------------------

    def own_run(self, ctx, uow, identity):
        """The Watcher's own running run."""
        found = uow.repository(RUNS).get(identity)
        if found is None:
            raise DomainError('not_found', 'No watch run has this id; the kickoff names the running one')
        if found['state'] != 'running':
            raise DomainError('invalid_transition', f'This run is {found["state"]}, not running: its report was sent already')
        if found['agent_id'] != ctx.principal_id:
            raise DomainError('forbidden', 'This run is not yours: report on the run the kickoff names')
        return found

    def report_prepare(self, ctx, args, options, uow):
        ctx = watcher(self.app, ctx, uow)
        run = self.own_run(ctx, uow, args['run_id'])
        items = args['items']
        if len(items) > 12:
            raise DomainError('validation_error', 'The report was not sent. The Watcher sends at most 12 items: keep the 12 '
                                                  'that matter most and leave the rest for another hour.')
        message_id = new_id() if items else None
        if items and configured_ordubashy(uow) is None:
            raise DomainError('operation_unavailable', 'The report was not sent. No active Ordubashy is configured to receive it.')
        builder = self.builder(ctx, 'watcher_report_send', args, 'Send the watch report')
        for position, item in enumerate(items, 1):
            identity = new_id()
            builder.record(ITEMS, identity, None, {
                'id': identity, 'run_id': run['id'], 'position': position, 'kind': item['kind'], 'text': item['text'],
                'evidence': item['evidence'], 'created_at': builder.at}, label=f'Item {position}')
        builder.record(RUNS, run['id'], run, {
            'state': 'done', 'finished_at': builder.at,
            'result_json': {'summary': args['summary'], 'item_count': len(items), 'message_id': message_id,
                            'body': report_body(items) if items else None}}, label='Watch run')
        return builder.build()

    def report_apply(self, ctx, plan, uow):
        ctx = watcher(self.app, ctx, uow)
        args = plain(plan.arguments)
        run = self.own_run(ctx, uow, args['run_id'])
        rows = apply_records(ctx, plan, uow)
        changed = next(row for row in rows if row['id'] == run['id'])
        result = changed['result_json']
        if args['items']:
            self.send(uow, ctx, report_body(args['items']), result['message_id'])
        return {'run': run_view(changed), 'items': result['item_count'], 'message_id': result['message_id']}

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