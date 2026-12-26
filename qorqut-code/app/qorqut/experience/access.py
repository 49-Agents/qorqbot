from dataclasses import replace
import threading

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.contracts import DomainError

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import LEARNING_APPLIER_ROLE, WATCHER_ROLE
from qorqut.management.identity import configured_ordubashy, installation_owner


def at_global(app, ctx, uow):
    return app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)


def _require(allowed, message):
    if not allowed:
        raise DomainError('forbidden', message)


def is_applier(uow, ctx):
    return ctx.principal_kind == 'agent' and ctx.principal_id == active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)


def applier(app, ctx, uow):
    ctx = at_global(app, ctx, uow)
    _require(is_applier(uow, ctx), 'This tool belongs to the Learning Applier')
    return ctx


def trace_reader(app, ctx, uow):
    ctx = at_global(app, ctx, uow)
    holders = {active_role_holder(uow.connection, role) for role in (LEARNING_APPLIER_ROLE, WATCHER_ROLE)} - {None}
    _require(ctx.principal_kind == 'agent' and ctx.principal_id in holders,
             'This tool belongs to the Learning Applier and the Watcher')
    return ctx


def filer(app, ctx, uow):
    ctx = at_global(app, ctx, uow)
    _require(ctx.principal_kind == 'agent', 'Points for the Learning Applier\'s review are filed by agents')
    return ctx


def reader(app, ctx, uow):
    ctx = at_global(app, ctx, uow)
    if not (ctx.principal_kind == 'human' and ctx.principal_id == installation_owner(uow)):
        _require(ctx.principal_kind == 'agent' and ctx.principal_id in {
            configured_ordubashy(uow), active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)} - {None},
                 'Observations and delta proposals are read by the owner, Ordubashy and the Learning Applier')
    return ctx


def display_name(uow, principal_id):
    found = uow.connection.execute('SELECT display_name FROM principals WHERE id=?', (principal_id,)).fetchone()
    return found['display_name'] if found else None


def declare(registry, name, input_schema, **options):
    registry.register(OperationDescriptor(name, input_schema, **{
        'effect_kind': 'read' if options.get('read') else 'records', 'scope_kinds': frozenset({'global'}),
        'global_capability': 'read_global_context', 'supports_signoff': False,
        'resolve_namespace': lambda ctx, args: 'global', 'exposure': frozenset({'mcp'}), **options}))


def keep_outcome(owner, key, outcome, limit=256) -> None:
    """What an operation's external stage hands to its apply, by the thread that runs both; ``owner`` has ``lock``
    and ``outcomes``."""
    with owner.lock:
        while len(owner.outcomes) >= limit:
            owner.outcomes.pop(next(iter(owner.outcomes)))
        owner.outcomes[(threading.get_ident(), *key)] = outcome


def take_outcome(owner, *key):
    with owner.lock:
        return owner.outcomes.pop((threading.get_ident(), *key), None)
