"""One ordered offline upgrade over every schema transform a store may still owe.

A transform adds its own objects or, where it says so, changes the definition
of an existing one; a state of the chain differs from the one before it by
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
completeness and refusal counts per owner input, and the go-live time from which owner messages count). These additive
Ordubashy transforms start empty: old cards, approvals and Tasks are never replayed or upgraded into fresh input,
authority or evidence.

Run ``python -m qorqut.migration.upgrade COMMAND --instance-root ROOT`` with the
target component selection and optional --extensions-config.

``inspect`` is read-only. It reports the state the store is at, the transforms
already applied and still pending, and the rows each applied transform holds.

``apply`` requires exclusive instance ownership. It runs every pending transform
and advances the target identity in one transaction, so a failure at any step
leaves the store exactly as it was.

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
from qorqut_operations.storage.inventory import IDENTITY_TABLE, compile_target, describe, differences, read_objects
from qorqut_operations.storage.sqlfunctions import install_sql_functions

from qorqut.composition.assembly import HostComposition, host_contributions
from qorqut.composition.extension_tables import recorded
from qorqut.extensions import NO_EXTENSIONS
from qorqut.migration import delegation_handover
from qorqut.migration import (action_digest, attention_state, context_step_aside, delta_proposal_targets, extension_deliveries,
                              installed_extensions, observation_classes, project_hierarchy, rule_checks, workflow_runs, flares, calendar_event_tasks,
                              public_ids, watcher_runs, signoff_submissions, ordubashy_authority, task_outcomes, signoff_submission_tasks,
                              signoff_recipients, instruction_receipts, outbound_attempts, intake_ledger)
from qorqut.service.changes import ChangeFeed
from qorqut.service.instance_arguments import add_instance_arguments, instance_paths_from_arguments
from qorqut.service.ownership import InstanceOwnership

# Release order, oldest first. A new schema transform is appended here; it provides NAME, OBJECTS (what it adds),
# strip(contribution), forward(connection, objects), backward(connection) and held_rows(connection). One that changes
# the definition of an existing object also names it in CHANGED.
TRANSFORMS = (rule_checks, project_hierarchy, context_step_aside, action_digest, installed_extensions, extension_deliveries,
              delta_proposal_targets, observation_classes, workflow_runs, attention_state, flares, calendar_event_tasks, public_ids,
              watcher_runs, signoff_submissions, ordubashy_authority, task_outcomes, signoff_submission_tasks, signoff_recipients,
              instruction_receipts, outbound_attempts, intake_ledger)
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


def chain(extensions=NO_EXTENSIONS, *, tables):
    """``(assembly, objects)`` for every state, oldest first: entry k is this build's composition with every transform
    after the first k taken out. The last entry is the build's own target. ``tables`` is what the store records of
    extension tables (``extension_tables.recorded``); it is part of every state, and no transform touches it."""
    states = []
    for applied in range(len(TRANSFORMS) + 1):
        later = TRANSFORMS[applied:]
        # The engine seeds its own schema, so the transforms see it here and not among the host contributions.
        builder = HostComposition(core_schema=_before(StorageContribution(CORE_OWNER, schema=CORE_SCHEMA), later).schema)
        for contribution in host_contributions(ChangeFeed(), extensions, tables=tables):
            contribution = _before(contribution, later)
            if contribution is not None:
                builder.add(contribution)
        assembly = builder.freeze()
        states.append((assembly, compile_target(assembly).objects))
    for transform, (_, old), (_, new) in zip(TRANSFORMS, states, states[1:]):
        changed = {key for key, value in old.items() if new.get(key) != value}
        if set(new) - set(old) != set(transform.OBJECTS) or changed != set(getattr(transform, 'CHANGED', ())):
            raise DomainError('invalid_database', f'Transform {transform.NAME} must only add or change its own declared objects')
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


def apply(connection, extensions=NO_EXTENSIONS):
    """Caller holds InstanceOwnership. Every pending transform and the target identity advance atomically. The store's
    record of extension tables is read inside the same transaction."""
    install_sql_functions(connection)
    connection.execute('BEGIN IMMEDIATE')
    try:
        states = chain(extensions, tables=recorded(connection))
        start = recognise(connection, states)
        for position in range(start + 1, len(states)):
            if TRANSFORMS[position - 1] is instruction_receipts:
                # A store before this state may hold open delegated assignments, which nothing runs any more.
                delegation_handover.run(connection)
            TRANSFORMS[position - 1].forward(connection, states[position][1])
            _settle(connection, states, position)
        if connection.execute('PRAGMA foreign_key_check').fetchone():
            raise DomainError('invalid_database', 'References failed verification after the upgrade; no changes made')
        result = _report(connection, states, len(TRANSFORMS))
        connection.execute('COMMIT')
    except BaseException:
        connection.execute('ROLLBACK')
        raise
    return {'from': STATES[start], 'added': list(STATES[start + 1:]), **result}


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
    parser.add_argument('--to', choices=STATES, help='revert only: the state to return to')
    parser.add_argument('--discard-rows', action='store_true', help='revert only: allow dropping ordinary retained rows; safety ledgers still refuse')
    options = parser.parse_args(argv)
    try:
        if options.command == 'revert' and options.to is None:
            raise DomainError('validation_error', f'revert needs --to with one of: {", ".join(STATES)}')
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
                        result = apply(connection, extensions)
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
