"""A session's folder.

The real workspace is today's agent folder, ``operations/agents/<session uuid>/``: the transcript capture, the Trace and the
instance paths work on it unchanged. It holds ``BRIEF.md`` (what Ordubashy asked for), ``session.json`` (a copy of the record,
rewritten on each state change), the session's scratch files and the transcript archive. Nothing in it is deleted when the
session ends.

The owner's view is a relative link ``operations/agents/<type>/sessions/<YYYYMMDD-HHMM>-<slug>-<short id>`` ->
``../../<session uuid>``. ``sessions.folder`` keeps the link's path (``agents/<type>/sessions/<name>``); nothing reads the
workspace through it."""

import json
from pathlib import Path, PurePosixPath
import re
import unicodedata

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files
from qorqut_system.atomic import atomic_write

from qorqut.instance_paths import SEGMENT

BRIEF_FILE = 'BRIEF.md'
RECORD_FILE = 'session.json'
SLUG_LENGTH = 40


def slug(title: str) -> str:
    text = unicodedata.normalize('NFKD', title).encode('ascii', 'ignore').decode().lower()
    text = re.sub(r'[^a-z0-9]+', '-', text).strip('-')[:SLUG_LENGTH].strip('-')
    return text or 'session'


def name_of(created_at: str, title: str, session_id: str) -> str:
    """``YYYYMMDD-HHMM-slug-shortid`` from the ISO time the row is made at."""
    stamp = re.sub(r'\D', '', created_at)[:12]
    return f'{stamp[:8]}-{stamp[8:12]}-{slug(title)}-{session_id.replace("-", "")[:8]}'


def relative(agent_type: str, name: str) -> str:
    return f'agents/{agent_type}/sessions/{name}'


def valid(folder) -> bool:
    path = PurePosixPath(folder) if isinstance(folder, str) else None
    return not (path is None or path.is_absolute() or len(path.parts) != 4 or path.parts[0] != 'agents'
                or path.parts[2] != 'sessions' or any(SEGMENT.fullmatch(part) is None for part in (path.parts[1], path.parts[3])))


def real(paths, row: dict) -> Path:
    """The workspace: the agent folder of the session's identity."""
    from qorqut.composition.locations import agent_workspace
    return agent_workspace(paths, row['id'])


def link_path(paths, row: dict) -> Path:
    if not valid(row['folder']):
        raise DomainError('invalid_configuration', 'Invalid registered session folder')
    return paths.operations / row['folder']


def create(paths, row: dict, brief: str) -> Path:
    """Make the workspace, write the brief, and make the owner's link. Safe to repeat: an existing brief is never replaced."""
    path = real(paths, row)
    path.mkdir(parents=True, exist_ok=True)
    target = path / BRIEF_FILE
    if not target.exists():
        atomic_write(target, brief.encode(), mode=0o600)
    write_record(paths, row)
    link = link_path(paths, row)
    link.parent.mkdir(parents=True, exist_ok=True)
    if not link.is_symlink() and not link.exists():
        private_files.make_link(f'../../{row["id"]}', link, target_is_directory=True)
    return path


def ensure_links(paths, rows) -> int:
    """Make the owner's link of every session whose link is missing (a restore does not bring them back). Idempotent; a path that
    is taken by something else is left alone. Returns how many were made."""
    made = 0
    for row in rows:
        try:
            link = link_path(paths, row)
            if link.is_symlink() or link.exists() or not real(paths, row).is_dir():
                continue
            link.parent.mkdir(parents=True, exist_ok=True)
            private_files.make_link(f'../../{row["id"]}', link, target_is_directory=True)
            made += 1
        except (OSError, DomainError):
            continue
    return made


def write_record(paths, row: dict) -> None:
    """Rewrite ``session.json``: the record as it is now."""
    path = real(paths, row)
    if not path.is_dir():
        return
    data = {key: (json.loads(value) if key.endswith('_json') and isinstance(value, str) else value) for key, value in row.items()}
    atomic_write(path / RECORD_FILE, (json.dumps(data, indent=2, sort_keys=True) + '\n').encode(), mode=0o600)


def read_brief(paths, row: dict) -> str | None:
    try:
        return (real(paths, row) / BRIEF_FILE).read_text(encoding='utf-8')
    except (OSError, DomainError):
        return None
