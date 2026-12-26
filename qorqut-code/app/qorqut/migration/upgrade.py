"""One ordered offline upgrade over every schema transform a store may still owe.

A transform adds its own objects or, where it says so, changes the definition
of an existing one or (``REMOVES``, see ``removal``) takes objects out; a state of the chain differs from the one before it by
exactly that.

The transforms are kept in the order their changes are released. This command
derives every state between them from this build's own composition, with the
later transforms taken out, so a store at any state of the chain is recognised
and walked to the build's target. The chain is empty while the stores in use
match the build's target; its only state is then ``base``. It holds ``rule_checks`` (the owner's check of a rule an agent
filed), ``project_hierarchy`` (subprojects), ``context_step_aside`` (a blocked Context input no longer holds the queue),
``action_digest`` (the daily Action digest's backlog and cursor), ``installed_extensions`` (the status of each installed
extension and the agents it is switched on for), ``extension_deliveries`` (the record of extension texts delivered to
agents), ``delta_proposal_targets`` (where a delta proposal's change lands: core, a plugin or an extension),
``observation_classes`` (the class of an observation and the Trace events that show it), ``workflow_runs`` (the
runs of saved workflows by agents, and the schedules that make them), ``attention_state`` (the focus revision
and the last reminded board key), ``flares`` (the flare queue and its item and observation links),
``calendar_event_tasks`` (the host-only links from calendar events to their Tasks), ``public_ids`` (the six-character
public name of each record, kept for good), ``watcher_runs`` (the Watcher's hourly runs and the items of their reports),
``signoff_submissions`` (canonical owner submissions and handling state), ``ordubashy_authority`` (the scoped owner-authority
ledger), ``task_outcomes`` (per-outcome acceptance and evidence), and ``signoff_submission_tasks`` (stable source-to-Task
follow-up bindings), ``signoff_recipients`` (the index behind the Signoff recipient lookup), ``instruction_receipts``
(private owner directives and their append-only receipts), ``outbound_attempts``
(the host-only record of outbound provider calls whose result must not be lost), and ``intake_ledger`` (clause labels,
completeness and refusal counts per owner input, and the go-live time from which owner messages count), and
``outcome_reopening`` (the two guards that let a stated reason reopen a verified outcome), ``public_acts`` (the public act
a session was given in the owner's name, with the approval it stands on), and
``signoff_about_tasks`` (the Tasks a card is about, beside those that wait on it). These additive
Ordubashy transforms start empty: old cards, approvals and Tasks are never replayed or upgraded into fresh input,
authority or evidence.

Run ``python -m qorqut.migration.upgrade COMMAND --instance-root ROOT`` with the
target component selection and optional --extensions-config.

``inspect`` is read-only. It reports the state the store is at, the transforms
already applied and still pending, and the rows each applied transform holds.

``apply`` requires exclusive instance ownership. It runs every pending transform
and advances the target identity in one transaction, so a failure at any step
leaves the store exactly as it was. Immediately before the first removal transform it runs the retire pre-step
(``retire_permanent_workers``: hand-over, archive, retired profiles; needs the instance paths) and, after the commit, moves the
retired agents' folders into the archive (an update of the installed app leaves that to the first start). Before commit it also
runs the Task-plan removal step
(``task_plans_removal``: exports Task plan fields and ``task-plan`` engine runs to the archive, then strips those fields
and removes those runs; needs the instance paths when any exist). ``apply --dry-run`` prints what the retire step would do
and changes nothing.

``revert --to STATE`` requires the same ownership and walks back to ``base`` (no
transform applied) or to a named transform (that one stays applied), also in
one transaction. It refuses to drop rows a transform holds unless
``--discard-rows`` is given. Safety ledgers can refuse even with that flag:
retained authority and required-outcome evidence must not disappear on rollback.

A store that matches no state of the chain is refused unchanged, with the
differences from each state by name. Normal service startup never runs this
command or upgrades an existing store.
"""
import argparse
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import sys

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import CORE_OWNER, StorageContribution
from qorqut_operations.storage.core_schema import CORE_SCHEMA
from qorqut_operations.storage.database import APPLICATION_ID
from qorqut_operations.storage.inventory import IDENTITY_TABLE, compile_target, describe, differences, read_objects
from qorqut_operations.storage.specs import CORE_TABLES
from qorqut_operations.storage.sqlfunctions import install_sql_functions
from qorqut.composition.assembly import HostComposition, host_contributions
from qorqut.composition.extension_tables import recorded
from qorqut.extensions import NO_EXTENSIONS
from qorqut.migration import (
    action_digest, attention_state, broadcasts_schedules, calendar_event_tasks, context_step_aside, delegation_columns,
    delegation_handover, delegation_leftovers, delegation_tables, delta_proposal_targets, extension_deliveries, flares,
    inbox_deliveries, installed_extensions, instruction_receipts, intake_ledger, native_chat_held_inputs, observation_classes,
    ordubashy_authority, outbound_attempts, outcome_reopening, project_hierarchy, public_acts, public_ids, reminders_schedules,
    retire_permanent_workers, routines_schedules, rule_checks, schedules, session_schedules, sessions, signoff_about_tasks, signoff_recipients,
    signoff_submission_tasks, signoff_submissions, task_outcomes, task_plans_removal, terminal_control_removal, viewbox_tables,
    watcher_runs, worker_current_work_removal, workflow_runs)
from qorqut.service.changes import ChangeFeed
from qorqut.service.instance_arguments import add_instance_arguments, instance_paths_from_arguments
from qorqut.service.ownership import InstanceOwnership

# In release order; a new transform goes at the end. It has NAME, OBJECTS (what it adds), strip, forward, backward and held_rows,
# and where it needs them CHANGED (other definitions), REMOVES with restore (objects taken out) and strip_core_tables.
TRANSFORMS = (
    rule_checks, project_hierarchy, context_step_aside, action_digest, installed_extensions, extension_deliveries,
    delta_proposal_targets, observation_classes, workflow_runs, attention_state, flares, calendar_event_tasks, public_ids,
    watcher_runs, signoff_submissions, ordubashy_authority, task_outcomes, signoff_submission_tasks, signoff_recipients,
    instruction_receipts, outbound_attempts, intake_ledger, schedules, sessions, session_schedules, delegation_columns,
    delegation_tables, viewbox_tables, terminal_control_removal, worker_current_work_removal, broadcasts_schedules,
    reminders_schedules, routines_schedules, native_chat_held_inputs, inbox_deliveries, outcome_reopening, public_acts,
    signoff_about_tasks)
BASE = 'base'
STATES = (BASE, *(transform.NAME for transform in TRANSFORMS))


def _invalid(message, **details):
    return DomainError('invalid_database', message, **details)


def chain(extensions=NO_EXTENSIONS, *, tables):
    """``(assembly, objects)`` of every state, oldest first; the last is this build's own target and each other one is derived from
    its successor. ``tables`` is what ``recorded`` says of the store's extension tables."""
    core, core_tables = StorageContribution(CORE_OWNER, schema=CORE_SCHEMA), CORE_TABLES
    contributions = list(host_contributions(ChangeFeed(), extensions, tables=tables))
    states = []
    for transform in (*reversed(TRANSFORMS), None):
        builder = HostComposition(core_schema=core.schema, core_tables=core_tables)
        for contribution in contributions:
            builder.add(contribution)
        assembly = builder.freeze()
        states.insert(0, (assembly, compile_target(assembly).objects))
        if transform is not None:
            core = transform.strip(core)
            contributions = [item for item in map(transform.strip, contributions) if item is not None]
            if hasattr(transform, 'restore'):
                contributions = list(transform.restore(contributions))
            if hasattr(transform, 'strip_core_tables'):
                core_tables = transform.strip_core_tables(core_tables)
    for transform, (_, old), (_, new) in zip(TRANSFORMS, states, states[1:]):
        changed = {key for key, value in old.items() if new.get(key) != value}
        declared = {*getattr(transform, 'CHANGED', ()), *getattr(transform, 'REMOVES', ())}
        if new.keys() - old.keys() != set(transform.OBJECTS) or changed != declared:
            raise _invalid(f'Transform {transform.NAME} must only add, change or remove its own declared objects')
    return states


def _recognise(connection, states):
    """The position of the state that the store is exactly at."""
    if connection.execute('PRAGMA application_id').fetchone()[0] != APPLICATION_ID:
        raise _invalid('This is not an Operations database')
    version = connection.execute('PRAGMA user_version').fetchone()[0]
    identity = [tuple(row) for row in connection.execute(f'SELECT name,version,digest FROM {IDENTITY_TABLE}')]
    found, problems = read_objects(connection), {}
    for position, (assembly, objects) in enumerate(states):
        wanted, differing = assembly.target, differences(objects, found)
        if version != wanted.version:
            differing.append(f'changed user_version (expected {wanted.version}, found {version})')
        if identity != [(wanted.name, wanted.version, wanted.digest)]:
            differing.append(f'changed target identity (expected digest {wanted.digest})')
        if not differing:
            return position
        problems[STATES[position]] = describe(differing)
    raise _invalid('The store matches no state of the upgrade chain; no changes made',
                   details={'identity': [list(row) for row in identity], 'user_version': version, 'states': problems})


def _report(connection, states, position):
    return {'store': STATES[position], 'applied': list(STATES[1:position + 1]), 'pending': list(STATES[position + 1:]),
            'digest': states[position][0].target.digest, 'target_digest': states[-1][0].target.digest,
            'held_rows': {transform.NAME: transform.held_rows(connection) for transform in TRANSFORMS[:position]}}


@contextmanager
def _transaction(connection, always=False):
    """The body ends the transaction; a failure rolls it back, with ``always`` also where SQLite has already ended it."""
    install_sql_functions(connection)
    connection.execute('BEGIN IMMEDIATE')
    try:
        yield
    except BaseException:
        if always or connection.in_transaction:
            connection.execute('ROLLBACK')
        raise


def _settle(connection, states, position):
    """Record the identity of a state and prove that the store is exactly at it."""
    changed = connection.execute(f'UPDATE {IDENTITY_TABLE} SET digest=? WHERE id=?', (states[position][0].target.digest, 'target')).rowcount
    if changed != 1 or _recognise(connection, states) != position:
        raise _invalid(f'The store did not reach the state {STATES[position]}; no changes made')


def _check_references(connection, what):
    if connection.execute('PRAGMA foreign_key_check').fetchone():
        raise _invalid(f'References failed verification after the {what}; no changes made')


def inspect(connection, extensions=NO_EXTENSIONS):
    states = chain(extensions, tables=recorded(connection))
    return _report(connection, states, _recognise(connection, states))


def new_places(connection, paths, pending, update):
    """The files and folders, relative to the instance, that ``apply(update=update)`` can leave beside the two stores. None of them
    exists yet, so an updater that saves them as missing takes no space and removes them when it puts everything back."""
    places = task_plans_removal.places(paths, update)
    if delegation_columns.NAME in pending:
        places += retire_permanent_workers.places(connection, paths, update)
    return [place.relative_to(paths.instance_root).as_posix() for place in places]


def apply(connection, extensions=NO_EXTENSIONS, paths=None, *, dry_run=False, update=None):
    """The caller holds the InstanceOwnership. ``paths`` are needed when there is anything to archive. ``dry_run`` rolls back and
    returns what the retirement, which runs just before ``delegation_columns``, would do, as markdown under ``report``.

    ``update`` is the version that an update of the installed app brings. Such an update can still fail after this commit and is
    then taken back as a whole: the archives have the names that ``new_places`` gave the updater, and no folder moves here. The
    first start of the new version moves them."""
    retirement = plans = None
    try:
        with _transaction(connection):
            states = chain(extensions, tables=recorded(connection))
            start, retire_at = _recognise(connection, states), STATES.index(delegation_columns.NAME)

            def rehearsed(report):
                connection.execute('ROLLBACK')
                return {'from': STATES[start], 'dry_run': True, 'report': report}
            if dry_run and start >= retire_at:
                return rehearsed('Nothing to retire: this store has already passed the retire step.\n')
            if start == retire_at:
                delegation_leftovers.acknowledge_assignment_deliveries(connection)
            for position in range(start + 1, len(states)):
                transform = TRANSFORMS[position - 1]
                if transform is delegation_columns:
                    delegation_handover.run(connection)     # first, so that the archive, HANDOVER.md and the dry run show it
                    if dry_run:
                        return rehearsed(retire_permanent_workers.render(retire_permanent_workers.plan(connection, paths)))
                    retirement = retire_permanent_workers.run(connection, paths, update=update)
                    delegation_leftovers.acknowledge_assignment_deliveries(connection)
                transform.forward(connection, states[position][1])
                _settle(connection, states, position)
            if dry_run:
                return rehearsed('Nothing to retire: this build has no retire step in its chain.\n')
            plans = task_plans_removal.run(connection, paths, update=update)
            _check_references(connection, 'upgrade')
            result = _report(connection, states, len(TRANSFORMS))
            connection.execute('COMMIT')
    except BaseException:
        for step in (plans, retirement):
            if step is not None:
                step.discard()
        raise
    plans.finish()
    problems = [] if update else [*(retirement.finish() if retirement else ()), *retire_permanent_workers.finish_moves(connection, paths)]
    return {'from': STATES[start], 'added': list(STATES[start + 1:]), **result, 'retired': retirement and retirement.summary,
            'task_plans': plans.summary, 'folder_problems': problems}


def revert(connection, extensions=NO_EXTENSIONS, *, to, discard_rows=False):
    """The caller holds the InstanceOwnership. The transform named ``to`` stays applied."""
    if to not in STATES:
        raise DomainError('validation_error', f'Revert goes to one of: {", ".join(STATES)}')
    goal, dropped = STATES.index(to), {}
    with _transaction(connection, always=True):
        states = chain(extensions, tables=recorded(connection))
        start = _recognise(connection, states)
        if start < goal:
            raise DomainError('validation_error', f'The store is at {STATES[start]}, which is before {to}; revert only walks back')
        for position in range(start, goal, -1):
            transform = TRANSFORMS[position - 1]
            held = dropped[transform.NAME] = transform.held_rows(connection)
            if held and not discard_rows:
                raise DomainError('validation_error', f'Reverting {transform.NAME} would drop {held} rows it holds. No changes made; '
                                  '--discard-rows permits removal only when the transform allows it',
                                  details={'held_rows': {transform.NAME: held}})
            transform.backward(connection)
            _settle(connection, states, position - 1)
        _check_references(connection, 'revert')
        result = _report(connection, states, goal)
        connection.execute('COMMIT')
    return {'from': STATES[start], 'removed': list(STATES[goal + 1:start + 1]), 'dropped_rows': dropped, **result}


def _run(options):
    command = options.command
    if command == 'revert' and options.to is None:
        raise DomainError('validation_error', f'revert needs --to with one of: {", ".join(STATES)}')
    if command != 'apply' and options.dry_run:
        raise DomainError('validation_error', '--dry-run belongs to apply only')
    if command != 'revert' and (options.to is not None or options.discard_rows):
        raise DomainError('validation_error', '--to and --discard-rows belong to revert only')
    paths, extensions = instance_paths_from_arguments(options, required=()), NO_EXTENSIONS
    if options.extensions_config is not None:
        from qorqut.extensions import select
        from qorqut.installation import extensions_configuration
        extensions = select(extensions_configuration(options.extensions_config)['extensions'])
    database = Path(paths.database).resolve(strict=True)
    if command == 'inspect':
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as connection:
            connection.execute('PRAGMA query_only=ON')
            return inspect(connection, extensions)
    ownership = InstanceOwnership(paths).acquire()
    try:
        with closing(sqlite3.connect(database, isolation_level=None, timeout=30)) as connection:
            if command == 'revert':
                return revert(connection, extensions, to=options.to, discard_rows=options.discard_rows)
            runtime = getattr(paths, 'runtime', None)
            if runtime is not None:
                from qorqut.dashboard_preferences import apply_operational_timezone
                apply_operational_timezone(runtime)
            return apply(connection, extensions, paths, dry_run=options.dry_run)
    finally:
        ownership.release()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=['inspect', 'apply', 'revert'])
    add_instance_arguments(parser)
    parser.add_argument('--extensions-config', type=Path)
    parser.add_argument('--dry-run', action='store_true', help='apply only: list what the retire step would do (result.report), then roll back')
    parser.add_argument('--to', choices=STATES, help='revert only: the state to return to')
    parser.add_argument('--discard-rows', action='store_true',
                        help='revert only: allow dropping ordinary retained rows; safety ledgers still refuse')
    options = parser.parse_args(argv)
    try:
        response, status = {'ok': True, 'result': _run(options)}, 0
    except DomainError as error:
        response, status = {'ok': False, 'error': error.to_dict()}, 1
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as error:
        response, status = {'ok': False, 'error': {'code': 'invalid_request', 'message': str(error)}}, 1
    sys.stdout.write(json.dumps(response) + '\n')
    return status


if __name__ == '__main__':
    raise SystemExit(main())
