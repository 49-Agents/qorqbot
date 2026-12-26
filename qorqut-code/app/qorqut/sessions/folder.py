"""The workspace is ``operations/agents/<session uuid>/``; ``row['folder']`` is only the owner's relative link to it,
``agents/<type>/sessions/<name>``. Nothing is deleted when a session ends."""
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
    return re.sub(r'[^a-z0-9]+', '-', text).strip('-')[:SLUG_LENGTH].strip('-') or 'session'


def name_of(created_at: str, title: str, session_id: str) -> str:
    """``created_at`` is ISO time."""
    stamp = re.sub(r'\D', '', created_at)[:12]
    return f'{stamp[:8]}-{stamp[8:12]}-{slug(title)}-{session_id.replace("-", "")[:8]}'


def relative(agent_type: str, name: str) -> str:
    return f'agents/{agent_type}/sessions/{name}'


def valid(folder) -> bool:
    if not isinstance(folder, str):
        return False
    path = PurePosixPath(folder)
    parts = path.parts
    return (not path.is_absolute() and len(parts) == 4 and parts[0] == 'agents' and parts[2] == 'sessions'
            and all(SEGMENT.fullmatch(part) for part in (parts[1], parts[3])))


def real(paths, row: dict) -> Path:
    from qorqut.composition.locations import agent_workspace
    return agent_workspace(paths, row['id'])


def link_path(paths, row: dict) -> Path:
    if not valid(row['folder']):
        raise DomainError('invalid_configuration', 'Invalid registered session folder')
    return paths.operations / row['folder']


def _link(link: Path, session_id) -> bool:
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.exists():
        return False
    private_files.make_link(f'../../{session_id}', link)
    return True


def create(paths, row: dict, brief: str) -> Path:
    path = real(paths, row)
    path.mkdir(parents=True, exist_ok=True)
    target = path / BRIEF_FILE
    if not target.exists():
        atomic_write(target, brief.encode(), mode=0o600)
    write_record(paths, row)
    _link(link_path(paths, row), row['id'])
    return path


def ensure_links(paths, rows) -> int:
    """A restore does not bring links back; returns how many were made."""
    made = 0
    for row in rows:
        try:
            if real(paths, row).is_dir():
                made += _link(link_path(paths, row), row['id'])
        except (OSError, DomainError):
            continue
    return made


def write_record(paths, row: dict) -> None:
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
