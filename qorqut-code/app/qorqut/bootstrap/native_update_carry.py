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
import tempfile

from qorqut.agentic.upgrade import prepare_upgrade
from qorqut.bootstrap import native_update_check
from qorqut.bootstrap.initialize import InitializationError, load_prepared
from qorqut.extensions import installed_selection
from qorqut.installation import extensions_configuration
from qorqut.instance_paths import InstancePaths
from qorqut.migration import upgrade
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
)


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
        return installed_selection(extensions_configuration(paths.instance_root / 'config/extensions.json'))
    except (DomainError, OSError, ValueError, TypeError, KeyError) as exc:
        raise Refused('store_refused', 'The existing database could not be opened.') from exc


def _database(paths, selection):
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
                    return upgrade.inspect(connection, selection)
        with closing(sqlite3.connect(database.as_uri() + '?immutable=1', uri=True)) as connection:
            connection.execute('PRAGMA query_only=ON')
            return upgrade.inspect(connection, selection)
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
               if external else f'These instruction files were changed both by you and in the update: {display}.')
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
    commit = sorted(set(dirty) | set(unobserved))
    from qorqut_agentic.layout import require_editable
    rejected = []
    for path in commit:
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
    database = _database(paths, selection)
    version = _version(prepared)
    wal = paths.agentic_runtime / 'state.sqlite3-wal'
    if wal.is_symlink():
        raise Refused('instructions_unsupported', 'The instruction files could not be checked.')
    if wal.exists() and wal.stat().st_size:
        return {'needed': True, 'version': version, 'database': {'store': database['store'],
                'pending': database['pending']}, 'instructions': {'changes': None, 'commit_first': [],
                'scan_first': False, 'checkpoint_state': True}, 'backup': list(BACKUP_PATHS)}
    instruction_plan, instructions = _instructions(paths, prepared / 'src')
    changes = instruction_plan.get('changes') or []
    admitted = native_update_check.admissible(instruction_plan) and (
        not changes or all(native_update_check.provenance_only(change, paths.agentic_root) for change in changes))
    if not database['pending'] and database['digest'] == database['target_digest'] and admitted:
        return {'needed': False}
    return {'needed': True, 'version': version, 'database': {'store': database['store'], 'pending': database['pending']},
            'instructions': instructions, 'backup': list(BACKUP_PATHS)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('plan',))
    parser.add_argument('--prepared-root', required=True, type=Path)
    parser.add_argument('--instance-root', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = plan(args.prepared_root, args.instance_root)
        response, status = {'ok': True, 'result': result}, 0
    except Refused as exc:
        response, status = {'ok': False, 'error': {'code': exc.code, 'message': exc.message, 'details': exc.details}}, 1
    except (InitializationError, DomainError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        response, status = {'ok': False, 'error': {'code': 'instructions_unsupported',
                            'message': 'The update could not be checked.', 'details': {}}}, 1
    print(json.dumps(response), flush=True)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
