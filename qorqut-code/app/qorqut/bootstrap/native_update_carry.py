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
from qorqut.instance_paths import InstancePaths
from qorqut.migration import upgrade
from qorqut.service.ownership import InstanceOwnership
from qorqut_operations.contracts import DomainError

# What the updater saves first: also the places the extensions' carry-overs move files from and to.
BACKUP_PATHS = (
    *(f'operations/.runtime/operations.sqlite3{suffix}' for suffix in ('', '-wal', '-shm')),
    'operations/agentic', 'operations/.runtime/agentic', 'operations/.runtime/agentic-verified', 'config',
    'operations/.runtime/artifacts', 'private/extensions/treg', 'private/extensions/mail', 'operations/context-graph',
    'operations/.runtime/context', 'private/mail-engine', 'private/slack', 'private/whatsapp',
    'private/whatsapp-personal-send.key', 'private/whatsapp-setup.json',
    *(f'private/extensions/{name}' for name in ('openrouter', 'slack', 'telegram', 'google', 'fastmail', 'imessage')),
    *(f'private/extensions/whatsapp/{name}' for name in ('binding.json', 'send.key', 'linking.json')),
)
WHATSAPP_OLD_DATA, WHATSAPP_DATA = 'private/whatsapp', 'private/extensions/whatsapp/data'
_NOT_OPENED = 'The existing database could not be opened.'
_NOT_UPDATED = 'The instruction files could not be updated.'
_NOT_CHECKED = 'The instruction files could not be checked.'


def backup_paths(instance):
    """WhatsApp's large data folder is touched, so saved, only while the old folder is still there to move."""
    moves = os.path.lexists(Path(instance) / WHATSAPP_OLD_DATA)
    return [*BACKUP_PATHS, *([WHATSAPP_DATA] if moves else [])]


class Refused(Exception):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def _unsupported(message):
    return Refused('instructions_unsupported', message)


def _version(prepared):
    data = json.loads((prepared / 'PAYLOAD.json').read_text())
    version = data.get('version') if isinstance(data, dict) else None
    if not isinstance(version, str) or not version:
        raise _unsupported('The new version could not be read.')
    return version


def _selection(paths):
    try:
        return native_update_check.instance_selection(paths)
    except (DomainError, OSError, ValueError, TypeError, KeyError) as exc:
        raise Refused('store_refused', _NOT_OPENED) from exc


def _inspect(uri, paths, selection, version):
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute('PRAGMA query_only=ON')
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
        if not (wal.exists() and wal.stat().st_size):
            return _inspect(database.as_uri() + '?immutable=1', paths, selection, version)
        with tempfile.TemporaryDirectory(prefix='qorqbot-update-', dir='/tmp') as directory:
            copy = Path(directory) / database.name
            shutil.copyfile(database, copy)
            shutil.copyfile(wal, copy.with_name(copy.name + '-wal'))
            return _inspect(copy.as_uri() + '?mode=ro', paths, selection, version)
    except DomainError as exc:
        if exc.code == 'invalid_database' and 'matches no state' in exc.message:
            raise Refused('database_unrecognised', 'The existing database is not supported by this update.') from exc
        raise Refused('store_refused', _NOT_OPENED) from exc
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise Refused('store_refused', _NOT_OPENED) from exc


def _dirty_paths(paths):
    from qorqut.native_paths import environment, executable
    from qorqut_system import programs
    env = environment({'PATH': programs.system_path(), 'HOME': '/nonexistent', 'GIT_CONFIG_NOSYSTEM': '1',
                       'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_SYSTEM': '/dev/null',
                       'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C'})
    options = ('--no-optional-locks', '-c', 'core.fsmonitor=false', '-c', 'core.untrackedCache=false',
               '-c', 'status.renames=false')
    try:
        output = subprocess.run(
            [executable('git'), *options, '-C', str(paths.agentic_root), 'status', '--porcelain=v1', '-z',
             '--untracked-files=all', '--no-renames'], check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, timeout=30).stdout
        return sorted({os.fsdecode(item[3:]) for item in output.split(b'\0') if item})
    except (OSError, subprocess.SubprocessError) as exc:
        raise _unsupported(_NOT_CHECKED) from exc


def _conflict(paths, *, external=True):
    names = sorted(set(paths))
    display = ', '.join(names[:5])
    message = (f'Some instruction files were changed outside Qorqbot: {display}. The update was not installed.'
               if external else
               f'These instruction files were changed both by you and in the update: {display}. '
               'The update was not installed.')
    raise Refused('instruction_conflict', message, {'paths': names})


def _instructions(paths, export):
    """``(upgrade plan, summary for the owner)``, or ``Refused``."""
    try:
        plan = prepare_upgrade(paths, export)
    except (DomainError, OSError, ValueError, TypeError, KeyError) as exc:
        raise _unsupported(_NOT_UPDATED) from exc
    if plan.get('kind') != 'agentic_managed_update_v2' or plan.get('state', {}).get('migration_required'):
        raise _unsupported('The instruction files need a separate update.')
    if any(item.get('state') == 'missing' for item in plan.get('provisioning', {}).get('items', ())):
        raise Refused('private_folder_missing', 'A private folder needed for the update is missing.')
    conflicts = plan.get('conflicts') or []
    codes = {item.get('code') for item in conflicts}

    def paths_of(*wanted):
        return [item.get('path') for item in conflicts
                if item.get('code') in wanted and isinstance(item.get('path'), str)]
    if content := paths_of('local_upstream_conflict', 'local_modification'):
        _conflict(content, external=False)
    dirty = _dirty_paths(paths) if 'dirty_git_worktree' in codes else []
    unobserved = paths_of('unobserved_inventory_divergence')
    from qorqut_agentic.layout import require_editable
    rejected = []
    for path in sorted(set(dirty) | set(unobserved)):
        try:
            require_editable([path])
        except Exception:
            rejected.append(path)
    if rejected:
        _conflict(rejected)
    if (codes - {'dirty_git_worktree', 'runtime_wal_present', 'unobserved_inventory_divergence'}
            or not plan.get('complete') and not conflicts):
        raise _unsupported(_NOT_UPDATED)
    return plan, {'changes': len(plan.get('changes') or []), 'commit_first': sorted(set(dirty)),
                  'scan_first': bool(unobserved), 'checkpoint_state': False}


def plan(prepared, instance):
    prepared, instance = Path(prepared), Path(instance)
    _, _, components = load_prepared(prepared)
    paths = InstancePaths(instance, components)
    selection = _selection(paths)
    version = _version(prepared)
    database = _database(paths, selection, version)

    def needed(instructions):
        return {'needed': True, 'version': version,
                'database': {'store': database['store'], 'pending': database['pending']},
                'instructions': instructions, 'backup': [*backup_paths(instance), *database['new_places']]}
    wal = paths.agentic_runtime / 'state.sqlite3-wal'
    if wal.is_symlink():
        raise _unsupported(_NOT_CHECKED)
    if wal.exists() and wal.stat().st_size:
        return needed({'changes': None, 'commit_first': [], 'scan_first': False, 'checkpoint_state': True})
    instruction_plan, instructions = _instructions(paths, prepared / 'src')
    admitted = native_update_check.admissible(instruction_plan) and all(
        native_update_check.provenance_only(change, paths.agentic_root)
        for change in instruction_plan.get('changes') or [])
    if not database['pending'] and database['digest'] == database['target_digest'] and admitted:
        return {'needed': False, 'backup': backup_paths(instance)}
    return needed(instructions)


def _step(name):
    print(json.dumps({'step': name}), flush=True)


def _checkpoint(paths):
    """Fold the agentic runtime's write-ahead log into its store; False when there was none."""
    database = paths.agentic_runtime / 'state.sqlite3'
    wal = database.with_name(database.name + '-wal')
    if wal.is_symlink():
        raise _unsupported(_NOT_CHECKED)
    if not wal.exists() or not wal.stat().st_size:
        return False
    with closing(sqlite3.connect(database.as_uri() + '?mode=rw', uri=True, timeout=20)) as connection:
        busy, _, _ = connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        check = connection.execute('PRAGMA quick_check').fetchone()[0]
    if busy or (wal.exists() and wal.stat().st_size) or check != 'ok':
        raise _unsupported('The instruction files could not be saved for the update.')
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
    runtime, closed = None, False

    def close():
        try:
            if runtime is not None:
                runtime.domains.shared_context.close()
        finally:
            database.close()
    try:
        # With extension code, as the service: moving a role checks settings of operations that extensions provide.
        runtime = build_runtime(workspace, paths=paths, database=database, extensions=selection, extension_code=True)
        runtime.ownership = owner
        with runtime.owned_preparation():
            try:
                wanted = package_adoption.plan(runtime, workspace, paths)
                if wanted['conflicts']:
                    raise Refused('adoption_conflict', 'Some agents could not be updated.')
                for agent in wanted['profiles']:  # the updater logs this program's stderr
                    for note in agent['summary']:
                        print(f"agent {agent['name']}: {note}", file=sys.stderr)
                for line in wanted.get('assignments', ()):
                    print(line, file=sys.stderr)
                try:
                    result = package_adoption.adopt(runtime, owner_context(_owner_id(paths)), wanted)
                except DomainError as exc:
                    if exc.code != MAIN_AGENT_UNUSABLE:
                        raise
                    raise Refused(exc.code, exc.message) from exc  # the owner reads this sentence
                for line in result.get('named', ()):
                    print(line, file=sys.stderr)
            finally:
                closed = True
                close()
        try:
            owner.acquire()
        except DomainError as exc:
            raise Refused('instance_in_use', "Another program is using Qorqbot's data.") from exc
        return result
    finally:
        if not closed:
            close()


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
        if _database(paths, selection, first['version'])['pending']:
            with closing(sqlite3.connect(paths.database, isolation_level=None, timeout=30)) as connection:
                upgrade.apply(connection, selection, paths, update=first['version'])

        _step('instructions')
        if _checkpoint(paths) and not first['database']['pending'] and not plan(prepared, instance)['needed']:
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
            raise _unsupported(_NOT_UPDATED)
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
    for option in ('--prepared-root', '--instance-root'):
        parser.add_argument(option, required=True, type=Path)
    args = parser.parse_args(argv)
    status = 1
    try:
        result = (plan if args.command == 'plan' else apply)(args.prepared_root, args.instance_root)
        response, status = {'ok': True, 'result': result}, 0
    except Refused as exc:
        if exc.__cause__ is not None:
            traceback.print_exception(exc.__cause__, file=sys.stderr)
        response = {'ok': False, 'error': {'code': exc.code, 'message': exc.message, 'details': exc.details}}
    except Exception:
        traceback.print_exc(file=sys.stderr)
        response = {'ok': False, 'error': {'code': 'update_failed', 'message': 'The update could not be completed.',
                                           'details': {}}}
    print(json.dumps(response), flush=True)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
