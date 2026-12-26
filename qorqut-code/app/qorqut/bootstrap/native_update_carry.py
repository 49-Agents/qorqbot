"""Inspect and update an existing instance for a new native runtime."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import traceback

from qorqut.agentic.upgrade import apply_upgrade, prepare_upgrade, public_plan
from qorqut.bootstrap import native_update_check
from qorqut.bootstrap.initialize import load_prepared
from qorqut.bootstrap.legacy_selection import effective_entries
from qorqut.extensions import installed_selection
from qorqut.installation import extensions_configuration
from qorqut.instance_paths import InstancePaths
from qorqut.migration import upgrade
from qorqut.service.ownership import InstanceOwnership
from qorqut_operations.contracts import DomainError


BACKUP_PATHS = (
    'operations/.runtime/operations.sqlite3',
    'operations/.runtime/operations.sqlite3-wal',
    'operations/.runtime/operations.sqlite3-shm',
    'operations/agentic',
    'operations/.runtime/agentic',
    'operations/.runtime/agentic-verified',
    'config',
    'operations/.runtime/artifacts',
    'private/extensions/treg',
    'private/extensions/mail',
    'operations/context-graph',
    'operations/.runtime/context',
    # The other places that the carry-overs of the extensions (the launcher's ``migrate_instance``) move files from and to.
    # Their old places in ``config`` are saved above.
    'private/mail-engine',
    'private/slack',
    'private/whatsapp',
    'private/whatsapp-personal-send.key',
    'private/whatsapp-setup.json',
    'private/extensions/openrouter',
    'private/extensions/slack',
    'private/extensions/telegram',
    'private/extensions/google',
    'private/extensions/fastmail',
    'private/extensions/imessage',
    'private/extensions/whatsapp/binding.json',
    'private/extensions/whatsapp/send.key',
    'private/extensions/whatsapp/linking.json',
)
WHATSAPP_OLD_DATA, WHATSAPP_DATA = 'private/whatsapp', 'private/extensions/whatsapp/data'


def backup_paths(instance):
    """What the updater saves before anything is moved or changed. WhatsApp's data folder can be large and an update only
    touches it while the old folder is still there to move, so it is saved only then."""
    moves = os.path.lexists(Path(instance) / WHATSAPP_OLD_DATA)
    return [*BACKUP_PATHS, *([WHATSAPP_DATA] if moves else [])]


class Refused(Exception):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def _version(prepared):
    data = json.loads((prepared / 'PAYLOAD.json').read_text())
    version = data.get('version') if isinstance(data, dict) else None
    if not isinstance(version, str) or not version:
        raise Refused('instructions_unsupported', 'The new version could not be read.')
    return version


def _selection(paths):
    try:
        configuration = extensions_configuration(paths.instance_root / 'config/extensions.json')
        return installed_selection({**configuration, 'extensions': effective_entries(configuration.get('extensions'))})
    except (DomainError, OSError, ValueError, TypeError, KeyError) as exc:
        raise Refused('store_refused', 'The existing database could not be opened.') from exc


def _inspect(connection, paths, selection, version):
    found = upgrade.inspect(connection, selection)
    # The upgrade makes archives beside the stores. They are saved as missing, so putting everything back removes them.
    return {**found, 'new_places': upgrade.new_places(connection, paths, found['pending'], version) if found['pending'] else []}


def _database(paths, selection, version):
    """Inspect without creating or changing side files in the instance."""
    database = paths.database
    wal = database.with_name(database.name + '-wal')
    try:
        if not database.is_file() or database.is_symlink() or wal.is_symlink():
            raise OSError('unsafe database or write-ahead file')
        if wal.exists() and wal.stat().st_size:
            with tempfile.TemporaryDirectory(prefix='qorqbot-update-', dir='/tmp') as directory:
                copy = Path(directory) / database.name
                shutil.copyfile(database, copy)
                shutil.copyfile(wal, copy.with_name(copy.name + '-wal'))
                with closing(sqlite3.connect(copy.as_uri() + '?mode=ro', uri=True)) as connection:
                    connection.execute('PRAGMA query_only=ON')
                    return _inspect(connection, paths, selection, version)
        with closing(sqlite3.connect(database.as_uri() + '?immutable=1', uri=True)) as connection:
            connection.execute('PRAGMA query_only=ON')
            return _inspect(connection, paths, selection, version)
    except DomainError as exc:
        if exc.code == 'invalid_database' and 'matches no state' in exc.message:
            raise Refused('database_unrecognised', 'The existing database is not supported by this update.') from exc
        raise Refused('store_refused', 'The existing database could not be opened.') from exc
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise Refused('store_refused', 'The existing database could not be opened.') from exc


def _dirty_paths(paths):
    from qorqut.native_paths import environment, executable
    from qorqut_system import programs
    env = environment({'PATH': programs.system_path(), 'HOME': '/nonexistent', 'GIT_CONFIG_NOSYSTEM': '1',
                       'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_SYSTEM': '/dev/null',
                       'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C'})
    try:
        output = subprocess.run([executable('git'), '--no-optional-locks', '-c', 'core.fsmonitor=false',
                                 '-c', 'core.untrackedCache=false', '-c', 'status.renames=false',
                                 '-C', str(paths.agentic_root), 'status', '--porcelain=v1', '-z',
                                 '--untracked-files=all', '--no-renames'], check=True, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env, timeout=30).stdout
        return sorted({os.fsdecode(item[3:]) for item in output.split(b'\0') if item})
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused('instructions_unsupported', 'The instruction files could not be checked.') from exc


def _conflict(paths, *, external=True):
    names = sorted(set(paths))
    display = ', '.join(names[:5])
    message = (f'Some instruction files were changed outside Qorqbot: {display}. The update was not installed.'
               if external else f'These instruction files were changed both by you and in the update: {display}. '
                                'The update was not installed.')
    raise Refused('instruction_conflict',
                  message,
                  {'paths': names})


def _instructions(paths, export):
    try:
        plan = prepare_upgrade(paths, export)
    except (DomainError, OSError, ValueError, TypeError, KeyError) as exc:
        raise Refused('instructions_unsupported', 'The instruction files could not be updated.') from exc
    if plan.get('kind') != 'agentic_managed_update_v2' or plan.get('state', {}).get('migration_required'):
        raise Refused('instructions_unsupported', 'The instruction files need a separate update.')
    if any(item.get('state') == 'missing' for item in plan.get('provisioning', {}).get('items', ())):
        raise Refused('private_folder_missing', 'A private folder needed for the update is missing.')
    conflicts = plan.get('conflicts') or []
    content = [item.get('path') for item in conflicts if item.get('code') in ('local_upstream_conflict', 'local_modification')
               and isinstance(item.get('path'), str)]
    if content:
        _conflict(content, external=False)
    dirty = _dirty_paths(paths) if any(item.get('code') == 'dirty_git_worktree' for item in conflicts) else []
    unobserved = [item.get('path') for item in conflicts if item.get('code') == 'unobserved_inventory_divergence'
                  and isinstance(item.get('path'), str)]
    commit = sorted(set(dirty))
    from qorqut_agentic.layout import require_editable
    rejected = []
    for path in sorted(set(dirty) | set(unobserved)):
        try:
            require_editable([path])
        except Exception:
            rejected.append(path)
    if rejected:
        _conflict(rejected)
    tolerated = {'dirty_git_worktree', 'runtime_wal_present', 'unobserved_inventory_divergence'}
    if any(item.get('code') not in tolerated for item in conflicts):
        raise Refused('instructions_unsupported', 'The instruction files could not be updated.')
    if not plan.get('complete') and not conflicts:
        raise Refused('instructions_unsupported', 'The instruction files could not be updated.')
    return plan, {'changes': len(plan.get('changes') or []), 'commit_first': commit,
                  'scan_first': bool(unobserved), 'checkpoint_state': False}


def plan(prepared, instance):
    prepared, instance = Path(prepared), Path(instance)
    _, _, components = load_prepared(prepared)
    paths = InstancePaths(instance, components)
    selection = _selection(paths)
    version = _version(prepared)
    database = _database(paths, selection, version)
    backup = [*backup_paths(instance), *database['new_places']]
    wal = paths.agentic_runtime / 'state.sqlite3-wal'
    if wal.is_symlink():
        raise Refused('instructions_unsupported', 'The instruction files could not be checked.')
    if wal.exists() and wal.stat().st_size:
        return {'needed': True, 'version': version, 'database': {'store': database['store'],
                'pending': database['pending']}, 'instructions': {'changes': None, 'commit_first': [],
                'scan_first': False, 'checkpoint_state': True}, 'backup': backup}
    instruction_plan, instructions = _instructions(paths, prepared / 'src')
    changes = instruction_plan.get('changes') or []
    admitted = native_update_check.admissible(instruction_plan) and (
        not changes or all(native_update_check.provenance_only(change, paths.agentic_root) for change in changes))
    if not database['pending'] and database['digest'] == database['target_digest'] and admitted:
        return {'needed': False, 'backup': backup_paths(instance)}
    return {'needed': True, 'version': version, 'database': {'store': database['store'], 'pending': database['pending']},
            'instructions': instructions, 'backup': backup}


def _step(name):
    print(json.dumps({'step': name}), flush=True)


def _checkpoint(paths):
    database = paths.agentic_runtime / 'state.sqlite3'
    wal = database.with_name(database.name + '-wal')
    if wal.is_symlink():
        raise Refused('instructions_unsupported', 'The instruction files could not be checked.')
    if not wal.exists() or not wal.stat().st_size:
        return False
    with closing(sqlite3.connect(database.as_uri() + '?mode=rw', uri=True, timeout=20)) as connection:
        busy, _, _ = connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        check = connection.execute('PRAGMA quick_check').fetchone()[0]
    if busy or (wal.exists() and wal.stat().st_size) or check != 'ok':
        raise Refused('instructions_unsupported', 'The instruction files could not be saved for the update.')
    return True


def _owner_id(paths):
    with closing(sqlite3.connect(paths.database.as_uri() + '?mode=ro', uri=True)) as connection:
        row = connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
    if not row or not isinstance(row[0], str) or not row[0]:
        raise Refused('store_refused', 'The owner of this installation could not be found.')
    return row[0]


def _adopt(paths, workspace, selection, owner):
    from qorqut.bootstrap.initialize import owner_context
    from qorqut.composition.assembly import host_assembly, open_database
    from qorqut.composition.extension_tables import recorded
    from qorqut.migration import package_adoption
    from qorqut.migration.role_adoption import MAIN_AGENT_UNUSABLE
    from qorqut.service.changes import ChangeFeed
    from qorqut.service.runtime import build_runtime

    database = open_database(paths, host_assembly(ChangeFeed(), selection, tables=recorded(paths.database)))
    runtime = None
    closed = False
    try:
        # The extensions' code is loaded as the service loads it: moving an agent's role checks every setting its profile
        # holds, and a setting for an operation a contract extension provides (Ordubashy's ``whatsapp_send``) is unknown
        # without the code, so the step would refuse a profile the service accepts.
        runtime = build_runtime(workspace, paths=paths, database=database, extensions=selection, extension_code=True)
        runtime.ownership = owner
        with runtime.owned_preparation():
            try:
                wanted = package_adoption.plan(runtime, workspace, paths)
                if wanted['conflicts']:
                    raise Refused('adoption_conflict', 'Some agents could not be updated.')
                # The updater writes this program's stderr to ``.update-staging/carry-apply.log``.
                for agent in wanted['profiles']:
                    for note in agent['summary']:
                        print(f"agent {agent['name']}: {note}", file=sys.stderr)
                for line in wanted.get('assignments', ()):
                    print(line, file=sys.stderr)
                try:
                    result = package_adoption.adopt(runtime, owner_context(_owner_id(paths)), wanted)
                except DomainError as exc:
                    if exc.code != MAIN_AGENT_UNUSABLE:
                        raise
                    raise Refused(exc.code, exc.message) from exc   # the owner reads this sentence in the updater
                for line in result.get('named', ()):
                    print(line, file=sys.stderr)
            finally:
                try:
                    runtime.domains.shared_context.close()
                finally:
                    try:
                        database.close()
                    finally:
                        closed = True
        try:
            owner.acquire()
        except DomainError as exc:
            raise Refused('instance_in_use', "Another program is using Qorqbot's data.") from exc
        return result
    finally:
        if not closed:
            try:
                if runtime is not None:
                    runtime.domains.shared_context.close()
            finally:
                database.close()


def apply(prepared, instance):
    prepared, instance = Path(prepared), Path(instance)
    first = plan(prepared, instance)
    if not first['needed']:
        return {'needed': False}
    _, _, components = load_prepared(prepared)
    paths = InstancePaths(instance, components)
    selection = _selection(paths)
    owner = InstanceOwnership(paths).acquire()
    try:
        _step('database')
        database = _database(paths, selection, first['version'])
        if database['pending']:
            with closing(sqlite3.connect(paths.database, isolation_level=None, timeout=30)) as connection:
                upgrade.apply(connection, selection, paths, update=first['version'])

        _step('instructions')
        checkpointed = _checkpoint(paths)
        if checkpointed and not first['database']['pending'] and not plan(prepared, instance)['needed']:
            return {'needed': True}
        instruction_plan, instructions = _instructions(paths, prepared / 'src')
        if instructions['scan_first'] or instructions['commit_first']:
            from qorqut_agentic import AgenticLayer
            layer = AgenticLayer.open(paths.agentic_root, paths.agentic_runtime, attribution_source='host_installer')
            if instructions['scan_first']:
                layer.changes.scan()
            if instructions['commit_first']:
                layer.history.commit(f"Keep instruction edits made before the update to {first['version']}",
                                     paths=instructions['commit_first'],
                                     author={'name': 'Qorqbot update', 'email': 'qorqbot@localhost'})
            instruction_plan, _ = _instructions(paths, prepared / 'src')
        if not instruction_plan.get('complete') or instruction_plan.get('conflicts'):
            raise Refused('instructions_unsupported', 'The instruction files could not be updated.')
        apply_upgrade(paths, public_plan(instruction_plan), attribution={
            'actor_kind': 'human', 'actor_id': _owner_id(paths), 'reason': f"Update to Qorqbot {first['version']}"})

        _step('agents')
        _adopt(paths, prepared / 'src', selection, owner)

        _step('verify')
        from qorqut.agentic.installation import open_installation
        native_update_check.check_store(paths)
        open_installation(paths, selection.ids)
        checked = _database(paths, selection, first['version'])
        if checked['pending'] or checked['digest'] != checked['target_digest']:
            raise Refused('store_refused', 'The updated database could not be opened.')
        native_update_check.check(prepared, instance, recorded_store=True)
        return {'needed': True}
    finally:
        owner.release()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('plan', 'apply'))
    parser.add_argument('--prepared-root', required=True, type=Path)
    parser.add_argument('--instance-root', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = (plan if args.command == 'plan' else apply)(args.prepared_root, args.instance_root)
        response, status = {'ok': True, 'result': result}, 0
    except Refused as exc:
        if exc.__cause__ is not None:
            traceback.print_exception(exc.__cause__, file=sys.stderr)
        response, status = {'ok': False, 'error': {'code': exc.code, 'message': exc.message, 'details': exc.details}}, 1
    except Exception:
        traceback.print_exc(file=sys.stderr)
        response, status = {'ok': False, 'error': {'code': 'update_failed',
                            'message': 'The update could not be completed.', 'details': {}}}, 1
    print(json.dumps(response), flush=True)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
