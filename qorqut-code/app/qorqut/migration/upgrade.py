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
retired agents' folders into the archive (an update of the installed app leaves that to the first start). Before commit it also runs the Task-plan removal step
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
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import CORE_OWNER, StorageContribution
from qorqut_operations.storage.core_schema import CORE_SCHEMA
from qorqut_operations.storage.database import APPLICATION_ID
from qorqut_operations.storage.specs import CORE_TABLES
from qorqut_operations.storage.inventory import IDENTITY_TABLE, compile_target, describe, differences, read_objects
from qorqut_operations.storage.sqlfunctions import install_sql_functions

from qorqut.composition.assembly import HostComposition, host_contributions
from qorqut.composition.extension_tables import recorded
from qorqut.extensions import NO_EXTENSIONS
from qorqut.migration import delegation_handover
from qorqut.migration import (action_digest, attention_state, context_step_aside, delta_proposal_targets, extension_deliveries,
                              installed_extensions, observation_classes, project_hierarchy, rule_checks, workflow_runs, flares, calendar_event_tasks,
                              public_ids, watcher_runs, signoff_submissions, ordubashy_authority, task_outcomes, signoff_submission_tasks,
                              signoff_recipients, instruction_receipts, outbound_attempts, intake_ledger,
                              native_chat_held_inputs,
                              schedules, sessions, session_schedules, delegation_columns, delegation_tables, delegation_leftovers,
                              viewbox_tables, retire_permanent_workers, terminal_control_removal, worker_current_work_removal,
                              task_plans_removal, broadcasts_schedules, reminders_schedules, routines_schedules, inbox_deliveries,
                              outcome_reopening, public_acts, signoff_about_tasks)
from qorqut.service.changes import ChangeFeed
from qorqut.service.instance_arguments import add_instance_arguments, instance_paths_from_arguments
from qorqut.service.ownership import InstanceOwnership

# The retire pre-step and the transforms that follow it (delegation_*, viewbox_tables, terminal_control_removal) go BEFORE the
# transforms of the scheduled messages, reminders and routines (broadcasts_schedules, reminders_schedules,
# routines_schedules): the retire step reads the reminder and broadcast tables in the shape they had before those.
# Release order, oldest first. A new schema transform is appended here; it provides NAME, OBJECTS (what it adds),
# strip(contribution), forward(connection, objects), backward(connection) and held_rows(connection). One that changes
# the definition of an existing object also names it in CHANGED; one that removes objects names them in REMOVES and provides
# restore(contributions) (migration/removal.py).
TRANSFORMS = (rule_checks, project_hierarchy, context_step_aside, action_digest, installed_extensions, extension_deliveries,
              delta_proposal_targets, observation_classes, workflow_runs, attention_state, flares, calendar_event_tasks, public_ids,
              watcher_runs, signoff_submissions, ordubashy_authority, task_outcomes, signoff_submission_tasks, signoff_recipients,
              instruction_receipts, outbound_attempts, intake_ledger, schedules, sessions, session_schedules, delegation_columns,
              delegation_tables, viewbox_tables, terminal_control_removal, worker_current_work_removal,
              broadcasts_schedules, reminders_schedules, routines_schedules, native_chat_held_inputs, inbox_deliveries,
              outcome_reopening, public_acts, signoff_about_tasks)
BASE = 'base'
STATES = (BASE, *(transform.NAME for transform in TRANSFORMS))


def _before(contribution, transforms):
    """``contribution`` as it stood before every one of ``transforms``; None when one of them introduced it. They are undone
    newest first: a transform may take out what an earlier one added, and that one's strip needs it back first."""
    for transform in reversed(transforms):
        contribution = transform.strip(contribution)
        if contribution is None:
            break
    return contribution


def _before_all(contributions, transforms):
    """``contributions`` (in order) as they stood before every one of ``transforms``: each one stripped, and the objects a
    removal transform took out put back by its ``restore``. Newest first, as ``_before``."""
    contributions = list(contributions)
    for transform in reversed(transforms):
        contributions = [kept for kept in (transform.strip(contribution) for contribution in contributions) if kept is not None]
        if hasattr(transform, 'restore'):
            contributions = list(transform.restore(contributions))
    return contributions


def chain(extensions=NO_EXTENSIONS, *, tables):
    """``(assembly, objects)`` for every state, oldest first: entry k is this build's composition with every transform
    after the first k taken out. The last entry is the build's own target. ``tables`` is what the store records of
    extension tables (``extension_tables.recorded``); it is part of every state, and no transform touches it."""
    states = []
    for applied in range(len(TRANSFORMS) + 1):
        later = TRANSFORMS[applied:]
        # The engine seeds its own schema, so the transforms see it here and not among the host contributions.
        core_tables = CORE_TABLES
        for transform in reversed(later):
            core_tables = getattr(transform, 'strip_core_tables', lambda tables: tables)(core_tables)
        builder = HostComposition(core_schema=_before(StorageContribution(CORE_OWNER, schema=CORE_SCHEMA), later).schema,
                                  core_tables=core_tables)
        for contribution in _before_all(host_contributions(ChangeFeed(), extensions, tables=tables), later):
            builder.add(contribution)
        assembly = builder.freeze()
        states.append((assembly, compile_target(assembly).objects))
    for transform, (_, old), (_, new) in zip(TRANSFORMS, states, states[1:]):
        changed = {key for key, value in old.items() if new.get(key) != value}
        # An object that is gone counts as changed (a transform may swap one index for another and names the old one in
        # CHANGED); one that REMOVES objects names them in REMOVES.
        if (set(new) - set(old) != set(transform.OBJECTS)
                or changed != {*getattr(transform, 'CHANGED', ()), *getattr(transform, 'REMOVES', ())}):
            raise DomainError('invalid_database', f'Transform {transform.NAME} must only add, change or remove its own declared objects')
    return states


def recognise(connection, states):
    """The index of the state the store is exactly at; otherwise a refusal naming its differences from each state."""
    if connection.execute('PRAGMA application_id').fetchone()[0] != APPLICATION_ID:
        raise DomainError('invalid_database', 'This is not an Operations database')
    version = connection.execute('PRAGMA user_version').fetchone()[0]
    identity = [tuple(row) for row in connection.execute(f'SELECT name,version,digest FROM {IDENTITY_TABLE}')]
    found, problems = read_objects(connection), {}
    for position, (assembly, objects) in enumerate(states):
        wanted = assembly.target
        differing = differences(objects, found)
        if version != wanted.version:
            differing.append(f'changed user_version (expected {wanted.version}, found {version})')
        if identity != [(wanted.name, wanted.version, wanted.digest)]:
            differing.append(f'changed target identity (expected digest {wanted.digest})')
        if not differing:
            return position
        problems[STATES[position]] = describe(differing)
    raise DomainError('invalid_database', 'The store matches no state of the upgrade chain; no changes made',
                      details={'identity': [list(row) for row in identity], 'user_version': version, 'states': problems})


def _report(connection, states, position):
    return {'store': STATES[position], 'applied': list(STATES[1:position + 1]), 'pending': list(STATES[position + 1:]),
            'digest': states[position][0].target.digest, 'target_digest': states[-1][0].target.digest,
            'held_rows': {transform.NAME: transform.held_rows(connection) for transform in TRANSFORMS[:position]}}


def _settle(connection, states, position):
    """Advance or restore the target identity to ``position`` and prove the store is exactly that state."""
    changed = connection.execute(f'UPDATE {IDENTITY_TABLE} SET digest=? WHERE id=?',
                                 (states[position][0].target.digest, 'target')).rowcount
    if changed != 1 or recognise(connection, states) != position:
        raise DomainError('invalid_database', f'The store did not reach the state {STATES[position]}; no changes made')


def inspect(connection, extensions=NO_EXTENSIONS):
    states = chain(extensions, tables=recorded(connection))
    return _report(connection, states, recognise(connection, states))


def new_places(connection, paths, pending, update):
    """The files and folders, relative to the instance, that ``apply(update=update)`` can leave beside the two stores. None of them
    exists yet, so an updater that saves them as missing takes no space and removes them when it puts everything back."""
    places = task_plans_removal.places(paths, update)
    if delegation_columns.NAME in pending:
        places += retire_permanent_workers.places(connection, paths, update)
    return [place.relative_to(paths.instance_root).as_posix() for place in places]


def apply(connection, extensions=NO_EXTENSIONS, paths=None, *, dry_run=False, update=None):
    """Caller holds InstanceOwnership. Every pending transform and the target identity advance atomically. The store's
    record of extension tables is read inside the same transaction.

    ``paths`` are the instance paths: the retire pre-step needs them to archive the retired agents (it refuses without them
    when there is anything to archive). The pre-step runs immediately before ``delegation_columns``, the first schema transform
    of the removal, after every earlier transform. The retired agents' folders move only after the commit. ``dry_run`` runs the
    chain as far as the pre-step, returns what the pre-step would do (``result['report']``, markdown) and rolls everything back.

    ``update`` is the version that an update of the installed app brings. Such an update can still fail after this commit and is
    then taken back as a whole: the archives have the names that ``new_places`` gave the updater, and no folder moves here. The
    first start of the new version moves them."""
    install_sql_functions(connection)
    connection.execute('BEGIN IMMEDIATE')
    retirement = None
    plan_removal = None
    try:
        states = chain(extensions, tables=recorded(connection))
        start = recognise(connection, states)
        reached = start >= STATES.index(delegation_columns.NAME)
        if dry_run and reached:
            connection.execute('ROLLBACK')
            return {'from': STATES[start], 'dry_run': True, 'report': 'Nothing to retire: this store has already passed the retire step.\n'}
        if start == STATES.index(delegation_columns.NAME) and not dry_run:
            delegation_leftovers.acknowledge_assignment_deliveries(connection)   # a store the columns transform already reached
        for position in range(start + 1, len(states)):
            transform = TRANSFORMS[position - 1]
            if transform is delegation_columns:
                delegation_handover.run(connection)      # first, so that the archive, HANDOVER.md and the dry run show it
                if dry_run:
                    report = retire_permanent_workers.render(retire_permanent_workers.plan(connection, paths))
                    connection.execute('ROLLBACK')
                    return {'from': STATES[start], 'dry_run': True, 'report': report}
                retirement = retire_permanent_workers.run(connection, paths, update=update)
                # Data left by a removed feature is settled once, before any of the removal's schema transforms.
                delegation_leftovers.acknowledge_assignment_deliveries(connection)
            transform.forward(connection, states[position][1])
            _settle(connection, states, position)
        if dry_run:
            connection.execute('ROLLBACK')
            return {'from': STATES[start], 'dry_run': True, 'report': 'Nothing to retire: this build has no retire step in its chain.\n'}
        plan_removal = task_plans_removal.run(connection, paths, update=update)
        if connection.execute('PRAGMA foreign_key_check').fetchone():
            raise DomainError('invalid_database', 'References failed verification after the upgrade; no changes made')
        result = _report(connection, states, len(TRANSFORMS))
        connection.execute('COMMIT')
    except BaseException:
        if connection.in_transaction:
            connection.execute('ROLLBACK')
        if plan_removal is not None:
            plan_removal.discard()
        if retirement is not None:
            retirement.discard()
        raise
    if plan_removal is not None:
        plan_removal.finish()
    problems = []
    if update is None:
        problems += retirement.finish() if retirement is not None else []
        problems += retire_permanent_workers.finish_moves(connection, paths)
    return {'from': STATES[start], 'added': list(STATES[start + 1:]), **result,
            'retired': retirement.summary if retirement is not None else None,
            'task_plans': plan_removal.summary if plan_removal is not None else None,
            'folder_problems': problems}


def revert(connection, extensions=NO_EXTENSIONS, *, to, discard_rows=False):
    """Caller holds InstanceOwnership. Walks back to the state ``to``; transforms and the identity go back atomically."""
    if to not in STATES:
        raise DomainError('validation_error', f'Revert goes to one of: {", ".join(STATES)}')
    goal = STATES.index(to)
    install_sql_functions(connection)
    connection.execute('BEGIN IMMEDIATE')
    try:
        states = chain(extensions, tables=recorded(connection))
        start = recognise(connection, states)
        if start < goal:
            raise DomainError('validation_error', f'The store is at {STATES[start]}, which is before {to}; revert only walks back')
        dropped = {}
        for position in range(start, goal, -1):
            transform = TRANSFORMS[position - 1]
            dropped[transform.NAME] = transform.held_rows(connection)
            if dropped[transform.NAME] and not discard_rows:
                raise DomainError('validation_error', f'Reverting {transform.NAME} would drop {dropped[transform.NAME]} '
                                  'rows it holds. No changes made; --discard-rows permits removal only when the transform allows it',
                                  details={'held_rows': {transform.NAME: dropped[transform.NAME]}})
            transform.backward(connection)
            _settle(connection, states, position - 1)
        if connection.execute('PRAGMA foreign_key_check').fetchone():
            raise DomainError('invalid_database', 'References failed verification after the revert; no changes made')
        result = _report(connection, states, goal)
        connection.execute('COMMIT')
    except BaseException:
        connection.execute('ROLLBACK')
        raise
    return {'from': STATES[start], 'removed': list(STATES[goal + 1:start + 1]), 'dropped_rows': dropped, **result}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=['inspect', 'apply', 'revert'])
    add_instance_arguments(parser)
    parser.add_argument('--extensions-config', type=Path)
    parser.add_argument('--dry-run', action='store_true', help='apply only: list what the retire step would do (result.report), then roll back')
    parser.add_argument('--to', choices=STATES, help='revert only: the state to return to')
    parser.add_argument('--discard-rows', action='store_true', help='revert only: allow dropping ordinary retained rows; safety ledgers still refuse')
    options = parser.parse_args(argv)
    try:
        if options.command == 'revert' and options.to is None:
            raise DomainError('validation_error', f'revert needs --to with one of: {", ".join(STATES)}')
        if options.command != 'apply' and options.dry_run:
            raise DomainError('validation_error', '--dry-run belongs to apply only')
        if options.command != 'revert' and (options.to is not None or options.discard_rows):
            raise DomainError('validation_error', '--to and --discard-rows belong to revert only')
        paths = instance_paths_from_arguments(options, required=())
        extensions = NO_EXTENSIONS
        if options.extensions_config is not None:
            from qorqut.extensions import select
            from qorqut.installation import extensions_configuration
            extensions = select(extensions_configuration(options.extensions_config)['extensions'])
        database = Path(paths.database).resolve(strict=True)
        if options.command == 'inspect':
            with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as connection:
                connection.execute('PRAGMA query_only=ON')
                result = inspect(connection, extensions)
        else:
            ownership = InstanceOwnership(paths).acquire()
            try:
                with closing(sqlite3.connect(database, isolation_level=None, timeout=30)) as connection:
                    if options.command == 'apply':
                        runtime = getattr(paths, 'runtime', None)
                        if runtime is not None:
                            from qorqut.dashboard_preferences import apply_operational_timezone
                            apply_operational_timezone(runtime)
                        result = apply(connection, extensions, paths, dry_run=options.dry_run)
                    else:
                        result = revert(connection, extensions, to=options.to, discard_rows=options.discard_rows)
            finally:
                ownership.release()
        response, status = {'ok': True, 'result': result}, 0
    except DomainError as error:
        response, status = {'ok': False, 'error': error.to_dict()}, 1
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as error:
        response, status = {'ok': False, 'error': {'code': 'invalid_request', 'message': str(error)}}, 1
    sys.stdout.write(json.dumps(response) + '\n')
    return status


if __name__ == '__main__':
    raise SystemExit(main())
