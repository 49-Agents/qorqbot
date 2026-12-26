"""What the exports and the archives of the upgrade share."""
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat

from qorqut_operations.contracts import DomainError


def tables(connection):
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def rows(connection, sql, parameters=()):
    cursor = connection.execute(sql, parameters)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def recoverable(row):
    """``row`` with every blob as ``{'$base64': ...}``."""
    return {name: {'$base64': base64.b64encode(value).decode('ascii')} if isinstance(value, bytes) else value
            for name, value in row.items()}


def write_json(path, value, **options):
    path.write_text(json.dumps(value, indent=1, sort_keys=True, **options) + '\n', encoding='utf-8')


def safe(text):
    return ''.join(letter if letter.isalnum() or letter in '._-' else '_' for letter in str(text))[:60]


def folder(paths, prefix, stamp, update=None):
    """The first free archive folder below the instance root, named after the day of ``stamp``, or after ``update``, the version
    that an update of the installed app brings."""
    base = Path(paths.instance_root) / 'archive' / (prefix + (safe(update) if update else stamp[:10].replace('-', '')))
    candidate, number = base, 1
    while candidate.exists() or Path(f'{candidate}.partial').exists():
        number += 1
        candidate = Path(f'{base}-{number}')
    return candidate


def places(paths, prefix, update):
    """What an archive of ``update`` can leave in the instance; none of it exists yet."""
    archive = folder(paths, prefix, None, update)
    return [archive, Path(f'{archive}.partial')]


def sums(directory, below=''):
    """``({place: checksum}, [places that cannot be read])`` of every file of ``directory``, with ``below`` before each place. A
    link, a socket or a pipe holds nothing of its own, so it is in neither."""
    found, unread = {}, []

    def place(path):
        return below + Path(path).relative_to(directory).as_posix()
    for root, _, names in os.walk(directory, onerror=lambda error: unread.append(place(error.filename))):
        for path in (Path(root, name) for name in names):
            try:
                if stat.S_ISREG(path.lstat().st_mode):
                    with open(path, 'rb') as stream:
                        found[place(path)] = hashlib.file_digest(stream, 'sha256').hexdigest()
            except OSError:
                unread.append(place(path))
    return found, sorted(unread)


def _write_sums(path, found):
    """The format of ``sha256sum``: a name with a line break or a backslash is escaped and its line starts with a backslash."""
    lines = []
    for name in sorted(found):
        escaped = name.replace('\\', '\\\\').replace('\n', '\\n')
        lines.append(('\\' if escaped != name else '') + f'{found[name]}  {escaped}\n')
    path.write_bytes(os.fsencode(''.join(lines)))


@contextmanager
def building(archive, what, unsummed=(), later=None):
    """Yields ``<archive>.partial`` to fill; it gets its checksums (not of ``unsummed``) and its final name at the end. The body
    puts the checksums of files that come into the archive afterwards into ``later``."""
    partial = Path(f'{archive}.partial')
    try:
        partial.mkdir(parents=True)
        yield partial
        found, unread = sums(partial)
        if unread:
            raise OSError(f'{unread[0]} cannot be read')
        _write_sums(partial / 'SHA256SUMS', {**{name: found[name] for name in found.keys() - set(unsummed)}, **(later or {})})
        os.rename(partial, archive)
    except BaseException as error:
        shutil.rmtree(partial, ignore_errors=True)
        if isinstance(error, (OSError, ValueError)):
            raise DomainError('upgrade_refused', f'The archive of the {what} could not be written ({error}); no changes made.') from error
        raise
