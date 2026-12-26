"""Saved session types, ``operations/agents/<type>/type.yaml``; ``general`` is built in and has no file."""
import re

from qorqut_operations.contracts import DomainError
from qorqut_system.atomic import atomic_write
import yaml

TYPE_FILE = 'type.yaml'
GENERAL = 'general'
ID = re.compile(r'^[a-z0-9][a-z0-9-]{1,39}$')
FIELDS = ('id', 'title', 'description', 'instructions', 'toolkits', 'client', 'model', 'effort', 'workflow')
BUILTIN = {'id': GENERAL, 'title': 'General', 'description': 'A session with a clear brief and the toolkits Ordubashy names.',
           'instructions': '', 'toolkits': [], 'builtin': True}
CLIENTS = ('claude', 'codex')
EFFORTS = ('minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
SESSIONS_FOLDER = 'sessions'


def agents_root(paths):
    return paths.operations / 'agents'


def _require(holds, message):
    if not holds:
        raise DomainError('validation_error', message)


def validate(data) -> dict:
    _require(isinstance(data, dict) and not set(data) - set(FIELDS), 'A type has only: ' + ', '.join(FIELDS))
    _require(isinstance(data.get('id'), str) and ID.fullmatch(data['id']),
             'A type id is 2-40 characters: lowercase letters, digits and dashes')
    _require(data['id'] != GENERAL, 'general is built in and cannot be saved')
    for key, limit in (('title', 200), ('description', 2000), ('instructions', 20000)):
        _require(isinstance(data.get(key), str) and data[key].strip() and len(data[key]) <= limit,
                 f'{key} is text of 1-{limit} characters')
    toolkits = data.get('toolkits', [])
    _require(isinstance(toolkits, list) and len(toolkits) <= 30
             and all(isinstance(item, str) and 1 <= len(item) <= 100 for item in toolkits),
             'toolkits is a list of up to 30 plugin or extension ids')
    value = {key: data[key] for key in ('id', 'title', 'description', 'instructions')}
    value['toolkits'] = list(dict.fromkeys(toolkits))
    checks = (
        ('client', lambda given: given in CLIENTS, 'client is claude or codex'),
        ('model', lambda given: isinstance(given, str) and 1 <= len(given) <= 100, 'model names an entry of the model list'),
        ('effort', lambda given: given in EFFORTS, 'effort is one of ' + ', '.join(EFFORTS)),
        ('workflow', lambda given: isinstance(given, str) and '/' in given and len(given) <= 200,
         'workflow is package-id/entry-id'))
    for key, holds, message in checks:
        if data.get(key) is not None:
            _require(holds(data[key]), message)
            value[key] = data[key]
    return value


def _read(path, type_id):
    try:
        value = validate(yaml.safe_load(path.read_text(encoding='utf-8')))
    except (OSError, yaml.YAMLError, DomainError):
        return None
    return value if value['id'] == type_id else None


def listing(paths) -> list[dict]:
    found = [dict(BUILTIN)]
    try:
        folders = sorted(path for path in agents_root(paths).iterdir() if path.is_dir() and not path.is_symlink())
    except OSError:
        return found
    for folder in folders:
        path = folder / TYPE_FILE
        value = _read(path, folder.name) if path.is_file() else None
        if value is not None:
            found.append(value)
    return found


def get(paths, type_id) -> dict | None:
    if type_id == GENERAL:
        return dict(BUILTIN)
    if not isinstance(type_id, str) or not ID.fullmatch(type_id):
        return None
    path = agents_root(paths) / type_id / TYPE_FILE
    return _read(path, type_id) if path.is_file() and not path.is_symlink() else None


def conflicts(paths, type_id) -> bool:
    """Whether another agent has this folder: one with no ``type.yaml`` holding more than a ``sessions`` folder."""
    folder = agents_root(paths) / type_id
    if not folder.exists() and not folder.is_symlink():
        return False
    if folder.is_symlink() or not folder.is_dir():
        return True
    if (folder / TYPE_FILE).is_file():
        return False
    return any(item.name != SESSIONS_FOLDER for item in folder.iterdir())


def save(paths, data) -> dict:
    value = validate(data)
    _require(not conflicts(paths, value['id']),
             f'{value["id"]} is the folder of an agent that exists; choose another type id')
    atomic_write(agents_root(paths) / value['id'] / TYPE_FILE, yaml.safe_dump(value, sort_keys=False, allow_unicode=True).encode(),
                 mode=0o600)
    return value
