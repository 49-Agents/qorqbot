import hashlib
import json
import re
import threading
from datetime import date, timedelta
from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut_system import locks, private_files
from qorqut.extensions import Extension
from qorqut.management.identity import installation_owner
from qorqut.reply_notifications import (ATTENTION_TABLES, COMMUNICATION_TABLES, ITEM_TABLES,
                                        _hook_tables, hook_tables, replies, source_version)
from qorqut.service.changes import ATTENTION_KIND

# tables `queue` reads beside ITEM_TABLES; a test checks the reads with SQLite's authorizer
TABLES = frozenset({'installation', 'principals', 'agent_profiles', 'projects', 'signoffs', 'management_routing',
                    'reminders', 'schedules', 'reminder_occurrences'})
# everything `GET /signoffs/{id}` reads, checked the same way
DETAIL_TABLES = frozenset({'signoffs', 'signoff_notes', 'signoff_attention', 'signoff_report_tasks', 'tasks',
                           'signoff_draft_revisions', 'jobs', 'installation', 'principals', 'agent_profiles',
                           'projects', 'public_ids'})
_SUFFIXES = ('.attention.json', '.calendar-discarded.json')
_FILES_LOCK = threading.Lock()
_FILES = {}  # path -> (stamp, ISO day, ids) as last read or written, so that polls neither parse nor lock


def _outcome_hook_tables(extensions):
    found = set()
    for extension in extensions:
        if type(extension).signoff_outcomes is Extension.signoff_outcomes:
            continue
        declared = getattr(extension, 'signoff_outcome_tables', None)
        if declared is None:
            return None
        found.update(declared)
    return frozenset(found)


def outcome_hook_tables(runtime):
    """None when an extension's outcome callback does not declare its tables."""
    return _outcome_hook_tables(runtime.selection.extensions)


def detail_version(runtime, changes):
    """Read it before the detail is built."""
    hooks = outcome_hook_tables(runtime)
    return source_version(changes, None if hooks is None else DETAIL_TABLES | hooks)


def watch(changes, selection):
    """Count writes of every table read here and raise `attention` for reply sources; run before serving."""
    hooks = _hook_tables(selection.extensions) or frozenset()
    shared = TABLES | ITEM_TABLES | COMMUNICATION_TABLES
    changes.watch_tables(shared | DETAIL_TABLES | hooks
                         | (_outcome_hook_tables(selection.extensions) or frozenset()))
    # a host table a reply hook also reads is not one of its replies
    changes.watch_tables(ATTENTION_TABLES | (hooks - shared), kind=ATTENTION_KIND)


def queue_version(runtime, changes):
    hooks = hook_tables(runtime)
    return source_version(changes, None if hooks is None else TABLES | ITEM_TABLES | hooks)


def signoff_key(row):
    return f"signoff:{row['id']}:{row['proposal_revision']}:{row['payload_hash']}"


def reminder_key(row):
    return f"reminder:{row['reminder_id']}:{row['occurrence_id']}:{row['revision']}"


# calendar:<local start date>:<the rest>, so old discards are dropped without asking a provider
CALENDAR_KEY = re.compile(r'^calendar:(\d{4}-\d{2}-\d{2}):')
CALENDAR_KEEP_DAYS = 30
CALENDAR_KEEP_MAX = 2000


def recent_calendar_key(key):
    found = CALENDAR_KEY.match(key)
    return bool(found) and found[1] >= (date.today() - timedelta(days=CALENDAR_KEEP_DAYS)).isoformat()


def _file(runtime_directory, owner, suffix):
    return Path(runtime_directory) / 'dashboard-preferences' / (hashlib.sha256(owner.encode()).hexdigest() + suffix)


def _stamp(path):
    try:
        found = path.stat()
    except FileNotFoundError:
        return None
    return [found.st_ino, found.st_mtime_ns, found.st_size]


def _merged(stored, ids, remove, keep, limit):
    saved = set(filter(keep, stored)) if keep else set(stored)
    saved.update(ids)
    saved.difference_update(remove)
    if limit and len(saved) > limit:
        saved = set(sorted(saved)[-limit:])
    return saved


def _remember(path, stamp, ids):
    with _FILES_LOCK:
        _FILES[path] = (stamp, date.today().isoformat(), frozenset(ids))


def _unchanged(path, keep, limit):
    """The ids if a read would leave the file as it is, found without its lock; else None."""
    day, before = date.today().isoformat(), _stamp(path)  # stat first: a file replaced meanwhile is read again
    if before is None:
        return set()
    with _FILES_LOCK:
        cached = _FILES.get(path)
    if cached and cached[:2] == (before, day):
        return set(cached[2])
    try:
        stored = set(json.loads(path.read_text()))
    except FileNotFoundError:
        return None
    if _merged(stored, (), (), keep, limit) != stored:
        return None
    if _stamp(path) == before:
        _remember(path, before, stored)
    return stored


def _saved(runtime_directory, owner, suffix, ids=(), keep=None, limit=None, remove=()):
    path = _file(runtime_directory, owner, suffix)
    if not ids and not remove and (found := _unchanged(path, keep, limit)) is not None:
        return found
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock, locks.held(lock):
        stored = set(json.loads(path.read_text())) if path.exists() else set()
        saved = _merged(stored, ids, remove, keep, limit)
        if saved != stored:
            private_files.replace_entry(path.parent, path.name, json.dumps(sorted(saved)).encode(), mode=0o600,
                                        prefix='.attention-', chmod=False)
            private_files.fsync_directory(path.parent)
        _remember(path, _stamp(path), saved)
    return saved


def viewed(runtime_directory, owner, ids=(), unviewed=()):
    return _saved(runtime_directory, owner, _SUFFIXES[0], ids, remove=unviewed)


def discarded(runtime_directory, owner, ids=()):
    return _saved(runtime_directory, owner, _SUFFIXES[1], ids, recent_calendar_key, CALENDAR_KEEP_MAX)


def preferences_state(runtime_directory, owner):
    """[inode, mtime_ns, size] or None of both files, for the queue's revalidation tag."""
    return [_stamp(_file(runtime_directory, owner, suffix)) for suffix in _SUFFIXES]


def _valid(change):
    return (isinstance(change, dict) and bool(change) and set(change) <= {'viewed', 'unviewed', 'discarded'}
            and all(isinstance(ids, list) and len(ids) <= 200
                    and all(isinstance(item, str) and 1 <= len(item) <= 500 for item in ids)
                    for ids in change.values())
            and all(map(recent_calendar_key, change.get('discarded', []))))


def _signoff_item(row):
    wanted = row.get('input_kind')
    item = {'id': signoff_key(row), 'kind': 'signoff',
            'signoff_id': row['id'], 'title': row['title'], 'text': row['title'], 'category': row['category'],
            'project_id': row['review_project_id'], 'project': row['project_slug'], 'created_at': row['created_at']}
    if wanted == 'acknowledge':
        item['to_read'] = True
    if wanted in ('question', 'request', 'browser_action'):
        item['asks'] = wanted
    return item


def _group(item):
    if item['kind'] in ('reminder', 'signoff'):
        return item['kind'], item[item['kind'] + '_id']
    source = item.get('source', {})
    return (item['kind'], item.get('agent_id'), bool(item.get('chat')),
            source.get('type'), source.get('project_id'), source.get('id'))


def queue(runtime, ctx, change=None, *, owner=None):
    """`owner` is the installation owner when the request already resolved it."""
    if owner is None:
        with runtime.database.read() as uow:
            owner = installation_owner(uow)
    if ctx.principal_kind != 'human' or ctx.principal_id != owner:
        raise DomainError('forbidden', 'Attention queue is owner-only')
    if change is not None and not _valid(change):
        raise DomainError('validation_error',
                          'Supply viewed or unviewed attention IDs or recent discarded calendar keys')
    change = change or {}
    items = list(replies(runtime, ctx, owner=owner)['items'])
    with runtime.database.read() as uow:
        agents = sorted({item['agent_id'] for item in items if item.get('agent_id')})
        profiles = {row[0]: json.loads(row[1]) for row in uow.connection.execute(
            'SELECT agent_id, profile_json FROM agent_profiles WHERE agent_id IN (SELECT value FROM json_each(?))',
            (json.dumps(agents),))} if agents else {}
        for item in items:
            profile = profiles.get(item.get('agent_id'))
            if profile is not None:
                item['presentation'] = {key: profile[key] for key in ('role', 'icon', 'name', 'scope') if key in profile}
        signoffs = runtime.signoffs.notifications.queue_rows(ctx, uow)
        # the reminder reader's own scope and recipient checks; each recurrence and edit has its own marker
        runtime.application.authorize(ctx, runtime.application.registry.get('schedules_list'), (), uow,
                                      namespace='global')
        items += [{'id': reminder_key(row),
                   'kind': 'reminder', 'reminder_id': row['reminder_id'], 'title': row['text'], 'text': row['text'],
                   'created_at': row['updated_at']} for row in runtime.reminders.due_for_queue(ctx, uow)]
    items += map(_signoff_item, signoffs)
    # only versions the owner could see are marked, so a newer reply stays new
    visible = {item['id'] for item in items}
    seen = viewed(runtime.paths.runtime, ctx.principal_id,
                  *([item for item in change.get(key, []) if item in visible] for key in ('viewed', 'unviewed')))
    gone = discarded(runtime.paths.runtime, ctx.principal_id, change.get('discarded', []))

    def age(item):
        return item['created_at'] or '', item['id']

    groups = {}
    for item in sorted(items, key=age):
        if item['id'] in seen or item.get('unread') is False:
            continue
        key = _group(item)
        earlier = groups[key]['viewed_ids'] if key in groups else []
        groups[key] = {**item, 'viewed_ids': [*earlier, item['id']]}
    return {'items': sorted(groups.values(), key=age, reverse=True), 'discarded': sorted(gone)}
