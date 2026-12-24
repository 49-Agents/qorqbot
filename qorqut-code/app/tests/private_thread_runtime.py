"""An isolated store with the real Signoff, private-message and receipt paths, for tests of the owner's private threads.

``build_runtime`` gives the owner, the coordinator and a worker; ``create`` opens a private thread on a question Signoff with
the owner's first message, ``reply`` answers in it as the coordinator.
"""
import itertools
import json
from types import SimpleNamespace

from qorqut_operations.application import Application, OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, InvocationContext, InvocationOptions, PolicyDecision, Principal, new_id, plain
from qorqut_operations.signoffs import ABSENT, SignoffPorts
from qorqut_operations.signoffs.service import SignoffService
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths

from qorqut.agents.attention import Attention
from qorqut.composition.assembly import host_assembly
from qorqut.composition.catalog import builtin_registry
from qorqut.inbox.private_conversations import PrivateConversations
from qorqut.extensions import NO_EXTENSIONS
from qorqut.reminders.service import ReminderService
from qorqut.schedules.operations import ScheduleOperations
from qorqut.service.changes import ChangeFeed
from qorqut.signoffs.ports import HostExecution, HostPeers, HostReferences, HostTasks, PrivateSignoffVisibility

from db_template import initialize_target


class Policy:
    def resolve(self, ctx, descriptor, targets, uow):
        return PolicyDecision('allow', 'test', {'global_capability': descriptor.global_capability})

    def context_for(self, principal_id, *args, uow=None, **kwargs):
        # The owner's own view, which the inbox counts read; no agent has attention work here.
        if uow is not None and uow.repository('principals').get(principal_id)['kind'] == 'human':
            return InvocationContext(Principal(principal_id, 'human'), global_capabilities={'read_global_context'})
        raise DomainError('not_found', 'No active attention work in this fixture')


def build_runtime(tmp_path):
    database = Database(tmp_path / 'operations.sqlite', assembly=host_assembly(ChangeFeed()))
    initialize_target(database)
    registry = builtin_registry()
    ports = SignoffPorts(execution=HostExecution(), peers=HostPeers(), tasks=HostTasks(), references=HostReferences(),
        platform=ABSENT, email=ABSENT, management=ABSENT, focus=ABSENT, narrowing=PrivateSignoffVisibility({}))
    signoffs = SignoffService(database, ports, locks=LockPaths.under(tmp_path / 'locks'))
    app = Application(database, registry, policy=Policy(), signoffs=signoffs)
    signoffs.bind(app)
    for descriptor in signoffs.descriptors():
        registry.register(descriptor)
    inbox = SimpleNamespace(app=app, domains=SimpleNamespace())
    runtime = SimpleNamespace(database=database, application=app, signoffs=signoffs, inbox=inbox,
        focus=SimpleNamespace(inbox=inbox), paths=SimpleNamespace(runtime=tmp_path / 'runtime'), selection=NO_EXTENSIONS)
    app.ordubashy_attention = Attention(runtime)
    app.attention = SimpleNamespace(legacy=SimpleNamespace(
        resolve=lambda ctx, source, uow: {**source, 'label': 'Example', 'project_slug': None}))
    runtime.private_conversations = PrivateConversations(inbox, references=signoffs.notes).register()
    runtime.reminders = ReminderService(runtime).register()
    owner, coordinator, worker = new_id(), new_id(), new_id()
    with database.transaction() as uow:
        for identity, kind in ((owner, 'human'), (coordinator, 'agent'), (worker, 'agent')):
            uow.repository('principals').insert({'id': identity, 'kind': kind, 'display_name': kind})
        uow.repository('installation').insert({'id': 'service', 'installation_id': new_id(),
            'owner_principal_id': owner, 'management_coordinator_id': coordinator})
        for identity, role in ((coordinator, 'ordubashy'), (worker, 'session')):
            uow.repository('agent_profiles', project_id=None).insert({'agent_id': identity, 'principal_id': identity,
                'name': role, 'workspace': str(tmp_path / role), 'status': 'active',
                'profile_json': {'name': role, 'status': 'active', 'role': {'id': role}, 'runtime': 'claude-code',
                    'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})
    # Every report belongs to a Task. The Task engine is not part of this fixture, so ``tasks_get`` is its read of a Global
    # Task row; ``report_task(runtime)`` adds one.
    def read_task(ctx, args, options, uow):
        row = uow.connection.execute('SELECT id,title FROM tasks WHERE project_id IS NULL AND id=?', (args['task_id'],)).fetchone()
        if row is None:
            raise DomainError('not_found', 'Task does not exist')
        return {'task': dict(row)}
    registry.register(OperationDescriptor('tasks_get', schema({'scope': {'enum': ['project', 'global']}, 'task_id': {'type': 'string'}}, ('task_id',)),
        scope_kinds=frozenset({'project', 'global'}), global_capability='read_global_context', effect_kind='read',
        supports_signoff=False, resolve_namespace=lambda ctx, args: 'global', read=read_task))
    runtime.owner = InvocationContext(Principal(owner, 'human'), source='dashboard', global_capabilities={'read_global_context'})
    runtime.coordinator = InvocationContext(Principal(coordinator, 'agent'), source='mcp', profile_revision=1, global_capabilities={'read_global_context'})
    runtime.worker = InvocationContext(Principal(worker, 'agent'), source='mcp', profile_revision=1, global_capabilities={'read_global_context'})
    return runtime


def fire_due(runtime, now):
    """Let the schedule engine claim every reminder slot due at ``now`` (the first pass stores the slots, the next ones fire them);
    returns how many reminders have an open occurrence afterwards. Reminders are message schedules: the reminder pass only publishes."""
    from qorqut.schedules.engine import ScheduleEngine
    runtime.reminders.clock = lambda: now
    engine = ScheduleEngine(runtime, clock=lambda: now, interval=2.0)
    for _ in range(3):
        engine.tick()
    with runtime.database.read() as uow:
        return uow.connection.execute("SELECT COUNT(*) FROM reminders WHERE current_occurrence_id IS NOT NULL").fetchone()[0]


def with_schedules(runtime):
    """Register the ``schedules_*`` tools on a runtime of this fixture: reminders are message schedules, set, snoozed and
    dismissed through them. (The workflow-run fixtures register them with their own operations; do not call this for those.)"""
    runtime.registry = runtime.application.registry
    runtime.schedules = ScheduleOperations(runtime, runs=SimpleNamespace(engine=None, zone='UTC')).register()
    return runtime


def invoke(runtime, operation, args=None, *, ctx=None, key=None):
    result = runtime.application.invoke(ctx or runtime.owner, operation, {'scope': 'global', **(args or {})},
        InvocationOptions(idempotency_key=key or new_id()))
    assert result.status == 'ok', plain(result.error)
    return plain(result.data)


def report_task(runtime, identity='report-work'):
    """A Global Task for a report to belong to, as the ``report_task`` argument names it."""
    with runtime.database.transaction() as uow:
        uow.connection.execute("INSERT OR IGNORE INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) "
            "VALUES(NULL,?,'Report work','done',?,'2026-11-01T09:00:00.000000Z','2026-11-01T09:00:00.000000Z')",
            (identity, runtime.owner.principal_id))
    return {'id': identity, 'project_id': None}


def create(runtime, text='First private question', title='A private thread', **kwargs):
    """A question Signoff and the owner's first private message to Ordubashy on it: a private thread to talk in."""
    signoff = invoke(runtime, 'signoffs_input_create', {'request_key': new_id(), 'form': {
        'title': title, 'explanation': 'Talk about it here', 'kind': 'question', 'selection_mode': 'none'}})['signoff']
    invoke(runtime, 'owner_conversation_send', {'source': source(signoff), 'text': text, **kwargs})
    return signoff


def source(signoff):
    return {'type': 'signoff', 'id': signoff['id'], 'project_id': signoff['review_project_id']}


def reply(runtime, signoff, text='Reply'):
    return invoke(runtime, 'owner_conversation_send', {'source': source(signoff), 'text': text}, ctx=runtime.coordinator)


def card(runtime, fields, *, by=None, at, done=None, state='applied', execution='completed', operation='message_send', **values):
    """A card an agent raised at ``at`` and what became of it: a send whose job ended at ``done``, unless said otherwise.
    ``fields`` is what the card shows, by name."""
    identity = new_id()
    proposer = (by or runtime.coordinator).principal_id
    with runtime.database.transaction() as uow:
        fill_row(uow.connection, 'signoffs', {'id': identity, 'review_scope_kind': 'global', 'proposer_principal_id': proposer,
            'proposer_agent_id': proposer, 'operation_name': operation, 'operation_version': 1, 'state': state,
            'category': 'internal_change', 'created_at': at, 'updated_at': done or at, 'applied_at': done and at,
            'execution_json': json.dumps({'state': execution, 'finished_at': done} if done and execution else {}),
            'expected_targets_json': '[]', 'affected_scope_json': '{"kind":"global"}',
            'policy_binding_json': '{"operations":[{"binding":{"global_capability":"read_global_context"}}]}',
            'preview_json': json.dumps({'title': 'Card', 'changes': [{'fields': [
                {'path': path, 'before': None, 'after': value} for path, value in fields.items()]}]}), **values})
    return identity


def telegram(runtime, identity, at, *, state='sent', body='A message'):
    """A Telegram message of the coordinator to the owner, in the tables the extension would bring."""
    from qorqut.composition.retired_storage.telegram import SCHEMA
    agent = runtime.coordinator.principal_id
    with runtime.database.transaction() as uow:
        for statement in SCHEMA:
            if statement.startswith(('CREATE TABLE telegram_messages ', 'CREATE TABLE telegram_outbox ')):
                uow.connection.execute(statement.replace('CREATE TABLE', 'CREATE TABLE IF NOT EXISTS', 1))
        fill_row(uow.connection, 'telegram_messages', {'id': identity, 'direction': 'outbound', 'chat_name': 'ordubashy', 'chat_id': 1,
            'agent_id': agent, 'purpose': 'update', 'body': body, 'occurred_at': at})
        fill_row(uow.connection, 'telegram_outbox', {'message_id': identity, 'state': state, 'agent_id': agent})


_FILLED = itertools.count(1_000_000)


def fill_row(connection, table, values=None, _children=()):
    """Insert one row of made-up values into ``table`` for a test that only needs the table written.

    A required reference gets an existing row of the table it names, which is made first (the same way) when there is none;
    a required reference to the table itself names the row itself. ``values`` sets columns by name instead. CHECK constraints are
    off for the statement and are turned on again, so the values only have to have the right type. Only for a unit of work that
    is going to commit."""
    info = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
    keys = [column for column in info if column['pk']]
    references = {row['from']: (row['table'], row['to']) for row in connection.execute(f'PRAGMA foreign_key_list("{table}")')}
    names, made = [], []
    own = {}
    for column in info:
        name, kind, required = column['name'], column['type'].upper(), column['notnull']
        if values and name in values:
            names.append(name)
            made.append(values[name])
            continue
        if column['pk'] and len(keys) == 1 and kind == 'INTEGER':
            continue                                    # the row id makes itself
        if name in references:
            parent, target = references[name]
            if parent == table:
                if required:
                    names.append(name)
                    made.append(own)                    # filled in below, with the row's own key
                continue
            key = f'"{target or "id"}"'
            # A reference that is also the row's own key names a parent no other row names yet.
            unused = f' WHERE {key} NOT IN (SELECT "{name}" FROM "{table}")' if column['pk'] and len(keys) == 1 else ''
            found = connection.execute(f'SELECT {key} FROM "{parent}"{unused} LIMIT 1').fetchone()
            if found is None and required and parent not in _children:
                fill_row(connection, parent, None, (*_children, table))
                found = connection.execute(f'SELECT {key} FROM "{parent}"{unused} ORDER BY rowid DESC LIMIT 1').fetchone()
            if found is not None:
                names.append(name)
                made.append(found[0])
            continue
        if column['dflt_value'] is not None and not column['pk']:
            continue
        if not required and not column['pk']:
            continue
        if name.endswith('_json'):
            value = '{}'
        elif name == 'change_set':
            value = b'x'
        elif kind.startswith('INT'):
            value = next(_FILLED)
        elif kind in ('TEXT', ''):
            value = new_id()
        else:
            value = b'x'
        names.append(name)
        made.append(value)
    own_key = made[names.index(keys[0]['name'])] if keys and keys[0]['name'] in names else None
    made = [own_key if value is own else value for value in made]
    connection.execute('PRAGMA ignore_check_constraints = ON')
    try:
        connection.execute(f'INSERT INTO "{table}"({",".join(chr(34) + name + chr(34) for name in names)}) '
                           f'VALUES({",".join("?" * len(made))})', made)
    finally:
        connection.execute('PRAGMA ignore_check_constraints = OFF')
