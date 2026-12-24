"""Agent types: ``operations/agents/<type>/type.yaml``.

A type is a saved setup a session can start from: ``id``, ``title``, ``description``, ``instructions`` (text added to the
brief), ``toolkits``, and optional ``client``, ``model``, ``effort`` and ``workflow``. ``general`` is built in and has no file.
A type id may not equal the folder name of an existing agent. ``sessions_start`` with a type takes the type's values as
defaults; what Ordubashy passes wins, within what he holds himself."""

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


def validate(data) -> dict:
    """The type as stored, or ``DomainError(validation_error)``."""
    if not isinstance(data, dict) or set(data) - set(FIELDS):
        raise DomainError('validation_error', 'A type has only: ' + ', '.join(FIELDS))
    if not isinstance(data.get('id'), str) or not ID.fullmatch(data['id']):
        raise DomainError('validation_error', 'A type id is 2-40 characters: lowercase letters, digits and dashes')
    if data['id'] == GENERAL:
        raise DomainError('validation_error', 'general is built in and cannot be saved')
    for key, limit in (('title', 200), ('description', 2000), ('instructions', 20000)):
        if not isinstance(data.get(key), str) or not data[key].strip() or len(data[key]) > limit:
            raise DomainError('validation_error', f'{key} is text of 1-{limit} characters')
    toolkits = data.get('toolkits', [])
    if not isinstance(toolkits, list) or len(toolkits) > 30 or any(not isinstance(item, str) or not 1 <= len(item) <= 100 for item in toolkits):
        raise DomainError('validation_error', 'toolkits is a list of up to 30 plugin or extension ids')
    value = {key: data[key] for key in ('id', 'title', 'description', 'instructions') if key in data}
    value['toolkits'] = list(dict.fromkeys(toolkits))
    if data.get('client') is not None:
        if data['client'] not in CLIENTS:
            raise DomainError('validation_error', 'client is claude or codex')
        value['client'] = data['client']
    if data.get('model') is not None:
        if not isinstance(data['model'], str) or not 1 <= len(data['model']) <= 100:
            raise DomainError('validation_error', 'model names an entry of the model list')
        value['model'] = data['model']
    if data.get('effort') is not None:
        if data['effort'] not in EFFORTS:
            raise DomainError('validation_error', 'effort is one of ' + ', '.join(EFFORTS))
        value['effort'] = data['effort']
    if data.get('workflow') is not None:
        if not isinstance(data['workflow'], str) or '/' not in data['workflow'] or len(data['workflow']) > 200:
            raise DomainError('validation_error', 'workflow is package-id/entry-id')
        value['workflow'] = data['workflow']
    return value


def _read(path):
    try:
        loaded = yaml.safe_load(path.read_text(encoding='utf-8'))
        return validate(loaded)
    except (OSError, yaml.YAMLError, DomainError):
        return None


def listing(paths) -> list[dict]:
    found = [dict(BUILTIN)]
    root = agents_root(paths)
    try:
        folders = sorted(path for path in root.iterdir() if path.is_dir() and not path.is_symlink())
    except OSError:
        return found
    for folder in folders:
        value = _read(folder / TYPE_FILE) if (folder / TYPE_FILE).is_file() else None
        if value is not None and value['id'] == folder.name:
            found.append(value)
    return found


def get(paths, type_id) -> dict | None:
    if type_id == GENERAL:
        return dict(BUILTIN)
    if not isinstance(type_id, str) or not ID.fullmatch(type_id):
        return None
    path = agents_root(paths) / type_id / TYPE_FILE
    value = _read(path) if path.is_file() and not path.is_symlink() else None
    return value if value is not None and value['id'] == type_id else None


def conflicts(paths, type_id) -> bool:
    """Whether the id equals the folder of an agent that is not this type: any existing folder with no ``type.yaml`` that holds
    more than this type's own ``sessions`` folder is another agent's."""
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
    if conflicts(paths, value['id']):
        raise DomainError('validation_error', f'{value["id"]} is the folder of an agent that exists; choose another type id')
    atomic_write(agents_root(paths) / value['id'] / TYPE_FILE, yaml.safe_dump(value, sort_keys=False, allow_unicode=True).encode(),
                 mode=0o600)
    return value
