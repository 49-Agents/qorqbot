from datetime import datetime
import gzip
import os
from pathlib import Path
import shutil
import sqlite3
import time
from urllib.parse import urlsplit

import httpx

from qorqut_operations.application.plans import schema
from qorqut_operations.background.programs import ProgramResult
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

ENV = {'type': 'string', 'pattern': '^[A-Z][A-Z0-9_]{0,99}$'}
ARGUMENTS = schema({'endpoint_env': ENV, 'token_env': ENV, 'keep': {'type': 'integer', 'minimum': 1, 'maximum': 365}},
                   ('endpoint_env', 'token_env'))
DEFAULT_KEEP = 30
MAX_BYTES = 1024 ** 3
SUFFIX = '.sqlite3.gz'


class BackupDownloader:
    def __init__(self, environment):
        self.environment = environment  # project id -> that project's secrets

    def __call__(self, project_id, endpoint_env, token_env, stream, timeout):
        env = self.environment(project_id)
        endpoint, token = env.get(endpoint_env, ''), env.get(token_env, '')
        url = urlsplit(endpoint)
        if url.scheme != 'https' or not url.hostname or url.username or url.password or url.fragment:
            raise DomainError('invalid_configuration',
                              'Backup endpoint must be an HTTPS URL without embedded credentials')
        if not token:
            raise DomainError('invalid_configuration', 'Backup token is not configured')
        budget = max(1, min(timeout, 600))
        deadline, size = time.monotonic() + budget, 0
        try:
            with httpx.Client(timeout=min(budget, 60), follow_redirects=False, trust_env=False) as client:
                with client.stream('GET', endpoint, headers={'Authorization': 'Bearer ' + token}) as response:
                    if response.status_code != 200:
                        raise DomainError('collection_failed', f'Backup endpoint returned HTTP {response.status_code}')
                    for chunk in response.iter_bytes():
                        if time.monotonic() >= deadline:
                            raise DomainError('timeout', 'Backup download exceeded its time budget')
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise DomainError('result_too_large', 'Backup exceeds 1 GiB')
                        stream.write(chunk)
        except httpx.HTTPError:  # its text could carry the URL or token
            raise DomainError('collection_failed', 'Backup request failed') from None
        return size


def verify(path, scratch):
    ok = False
    try:
        with gzip.open(path, 'rb') as source, open(scratch, 'wb') as target:
            shutil.copyfileobj(source, target)
        # immutable: a WAL-mode copy must not grow -wal/-shm files beside the kept backups.
        with sqlite3.connect(f'file:{scratch}?mode=ro&immutable=1', uri=True) as connection:
            checked = connection.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
            tables = connection.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        ok = checked and bool(tables)
    except (OSError, EOFError, sqlite3.Error):
        pass
    finally:
        for suffix in ('', '-wal', '-shm', '-journal'):
            Path(str(scratch) + suffix).unlink(missing_ok=True)
    if not ok:
        raise DomainError('invalid_backup', 'Downloaded backup is not a readable SQLite database')


def private_folder(runtime_directory, project_id):
    folder = Path(runtime_directory) / 'project-backups' / project_id
    for path in (folder.parent.parent, folder.parent, folder):
        if path.is_symlink():
            raise DomainError('invalid_configuration', 'Project backups must not pass through a symlink')
        path.mkdir(mode=0o700, exist_ok=True)
    return folder


class BackupPullProgram:
    def __init__(self, downloader=None):
        self.downloader = downloader

    def run(self, control, args):
        control.check()
        if self.downloader is None:
            raise DomainError('operation_unavailable', 'Backup downloader is not configured')
        folder = private_folder(control.service.paths.runtime, control.project_id)
        job = control.job['id']
        created = datetime.fromisoformat(control.job['created_at'].replace('Z', '+00:00'))
        name = f"{created.strftime('%Y%m%dT%H%M%SZ')}-{job[:8]}{SUFFIX}"
        final = folder / name
        if not final.exists():  # a recovered job may have kept its copy already
            self._pull(control, args, folder, final)
        size = final.stat().st_size
        # Oldest first by write time; this job's copy is never removed.
        copies = sorted((path for path in folder.iterdir()
                         if path.name.endswith(SUFFIX) and not path.is_symlink() and path != final),
                        key=lambda path: (path.stat().st_mtime_ns, path.name))
        removed = copies[:max(0, len(copies) + 1 - args.get('keep', DEFAULT_KEEP))]
        for path in removed:
            path.unlink(missing_ok=True)
        return ProgramResult(data={'file': name, 'bytes': size, 'kept': len(copies) + 1 - len(removed),
                                   'removed': len(removed)})

    def _pull(self, control, args, folder, final):
        job = control.job['id']
        incoming = folder / f'.incoming-{job}'
        descriptor = private_files.open_entry(folder, incoming.name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode=0o600)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                self.downloader(control.project_id, args['endpoint_env'], args['token_env'], stream,
                                control.remaining_seconds())
                stream.flush()
                os.fsync(stream.fileno())
            control.check()
            verify(incoming, folder / f'.verify-{job}')
            private_files.rename_entry(folder, incoming.name, final.name)
            private_files.sync_folder(folder)
        finally:
            incoming.unlink(missing_ok=True)
