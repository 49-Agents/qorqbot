"""Owner's compact new-attention projection. Viewing never decides a Signoff."""
import hashlib
import json
import re
import threading
from datetime import date, timedelta
from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut_system import locks, private_files
from qorqut.agents.global_scope import active_global
from qorqut.extensions import Extension
from qorqut.management.identity import installation_owner
from qorqut.reply_notifications import (ATTENTION_TABLES, COMMUNICATION_TABLES, ITEM_TABLES, _hook_tables, hook_tables, replies,
                                        source_version)
from qorqut.domains.viewbox import BOARD_LIMIT, attention_key
from qorqut.service.changes import ATTENTION_KIND


# Every table ``queue`` reads itself, beside the ones the reply items it lists read (``reply_notifications.ITEM_TABLES``): who the
# owner is and what they may reach, the agents' boards and profiles, the Signoffs and the management routes that take some of
# them off the owner, and the reminders. A test runs the queue under SQLite's authorizer and fails when it reads a table that is
# in neither set.
TABLES = frozenset({
    'installation', 'principals', 'agent_profiles', 'projects',
    'agent_viewbox_items', 'signoffs', 'management_routing', 'reminders',
})


# Every table the Signoff detail (``GET /signoffs/{id}``) reads, for every kind of Signoff: the Signoff, its notes, attention flags,
# report Task (and the Task's title) and draft versions, the jobs an approval started (the execution state, and what an outcome
# callback shows of them), who the owner is and what the context may reach, with the profiles a browser request's tab names, and
# the public ids every record is shown under.
# A test runs the read on every kind of Signoff under SQLite's authorizer and fails when it reads a table that is not named here.
DETAIL_TABLES = frozenset({
    'signoffs', 'signoff_notes', 'signoff_attention', 'signoff_report_tasks', 'tasks', 'signoff_draft_revisions', 'jobs',
    'installation', 'principals', 'agent_profiles', 'projects', 'public_ids',
})


def _outcome_hook_tables(extensions):
    """The tables the ``signoff_outcomes`` callbacks of these extensions read; None when one has them and does not say which."""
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
    """The tables the selected extensions' Signoff outcome callbacks read, or None when one does not declare them."""
    return _outcome_hook_tables(runtime.selection.extensions)


def detail_version(runtime, changes):
    """The version of everything the Signoff detail reads from the database; read it before the detail is built."""
    hooks = outcome_hook_tables(runtime)
    return source_version(changes, None if hooks is None else DETAIL_TABLES | hooks)


def watch(changes, selection):
    """Count the writes of every table the queue, the reply notifications and the Signoff detail read, and of those the reply and
    outcome hooks of the selected extensions declare, one by one in the change feed, and have the reply sources raise ``attention``. The service does this at
    start, before it serves a request."""
    hooks = _hook_tables(selection.extensions)
    shared = TABLES | ITEM_TABLES | COMMUNICATION_TABLES
    changes.watch_tables(shared | DETAIL_TABLES | (hooks or frozenset()) | (_outcome_hook_tables(selection.extensions) or frozenset()))
    # A reply source raises the change kind ``attention``: the core ones, and the tables of a hook's own messages (a table of the
    # host that a hook also reads, such as the profiles, is not one of its replies).
    changes.watch_tables(ATTENTION_TABLES | ((hooks or frozenset()) - shared), kind=ATTENTION_KIND)


def queue_version(runtime, changes):
    """The version of everything ``queue`` reads from the database; read it before the queue is built."""
    hooks = hook_tables(runtime)
    return source_version(changes, None if hooks is None else TABLES | ITEM_TABLES | hooks)


def signoff_key(row):
    return f"signoff:{row['id']}:{row['proposal_revision']}:{row['payload_hash']}"


def reminder_key(row):
    return f"reminder:{row['reminder_id']}:{row['occurrence_id']}:{row['revision']}"


# A calendar event the owner discarded from the strip. The key leads with the event's local start date so old entries can be
# dropped without reading any provider; the rest names the connection, calendar, event and occurrence start.
CALENDAR_KEY = re.compile(r'^calendar:(\d{4}-\d{2}-\d{2}):')
CALENDAR_KEEP_DAYS = 30
CALENDAR_KEEP_MAX = 2000


def recent_calendar_key(key):
    found = CALENDAR_KEY.match(key)
    return bool(found) and found.group(1) >= (date.today() - timedelta(days=CALENDAR_KEEP_DAYS)).isoformat()


# What the owner's files held when this process last read or wrote them: path -> (file stat, day, ids). A read of a file whose
# stat is the same (and, for the retention window, whose day is the same) answers from here, so a poll parses and locks nothing.
_FILES_LOCK = threading.Lock()
_FILES = {}


def _stamp(path):
    """The file's inode, modification time and size, or None when it is not there: what ``preferences_state`` also tags with."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (stat.st_ino, stat.st_mtime_ns, stat.st_size)


def _kept(stored, ids, keep, limit, remove):
    saved = {item for item in stored if keep(item)} if keep else set(stored)
    saved.update(ids)
    saved.difference_update(remove)
    if limit and len(saved) > limit:
        saved = set(sorted(saved)[-limit:])
    return saved


def _unchanged(path, keep, limit):
    """The ids of a file a read finds as they should stay, without a lock; None when the read has to take the lock because the
    file would change (an old calendar key to drop) or was just replaced. The stat is taken before the file is read, so a file
    replaced in between is read again next time, never remembered with the wrong stat."""
    day, before = date.today().isoformat(), _stamp(path)
    if before is None:
        return set()
    with _FILES_LOCK:
        found = _FILES.get(path)
    if found is not None and found[0] == before and found[1] == day:
        return set(found[2])
    try:
        stored = set(json.loads(path.read_text()))
    except FileNotFoundError:
        return None
    if _kept(stored, (), keep, limit, ()) != stored:
        return None
    if _stamp(path) == before:
        with _FILES_LOCK:
            _FILES[path] = (before, day, frozenset(stored))
    return stored


def _saved(runtime_directory, owner, suffix, ids=(), keep=None, limit=None, remove=()):
    directory = Path(runtime_directory) / 'dashboard-preferences'
    path = directory / (hashlib.sha256(owner.encode()).hexdigest() + suffix)
    if not ids and not remove:
        found = _unchanged(path, keep, limit)
        if found is not None:
            return found
    directory.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        with locks.held(lock):
            stored = set(json.loads(path.read_text())) if path.exists() else set()
            saved = _kept(stored, ids, keep, limit, remove)
            if saved != stored:
                private_files.replace_entry(directory, path.name, json.dumps(sorted(saved)).encode(), mode=0o600,
                                            prefix='.attention-', chmod=False)
                private_files.fsync_directory(directory)
            # Under the lock nobody else writes these files, so the stat taken here belongs to what was just stored.
            with _FILES_LOCK:
                _FILES[path] = (_stamp(path), date.today().isoformat(), frozenset(saved))
            return saved


def viewed(runtime_directory, owner, ids=(), unviewed=()):
    """The owner's viewed attention IDs; ``unviewed`` ones are forgotten, so they show as new again."""
    return _saved(runtime_directory, owner, '.attention.json', ids, remove=unviewed)


def discarded(runtime_directory, owner, ids=()):
    """The owner's discarded calendar events, older than the retention window dropped as they are read."""
    return _saved(runtime_directory, owner, '.calendar-discarded.json', ids, keep=recent_calendar_key, limit=CALENDAR_KEEP_MAX)


def preferences_state(runtime_directory, owner):
    """What the owner's viewed and discarded files are now (inode, modification time and size), without reading them.

    A saved change replaces the file (``_saved``), so every change shows here; the queue's revalidation tag includes it."""
    directory = Path(runtime_directory) / 'dashboard-preferences'
    name = hashlib.sha256(owner.encode()).hexdigest()
    found = []
    for suffix in ('.attention.json', '.calendar-discarded.json'):
        try:
            stat = (directory / (name + suffix)).stat()
            found.append([stat.st_ino, stat.st_mtime_ns, stat.st_size])
        except FileNotFoundError:
            found.append(None)
    return found


def queue(runtime, ctx, change=None, *, owner=None):
    """The owner's attention queue. ``owner`` is the installation owner the request already resolved; when it is not given, it is
    looked up here, once."""
    if owner is None:
        with runtime.database.read() as uow:
            owner = installation_owner(uow)
    if ctx.principal_kind != 'human' or ctx.principal_id != owner:
        raise DomainError('forbidden', 'Attention queue is owner-only')
    if change is not None:
        if (not isinstance(change, dict) or not change or not set(change) <= {'viewed', 'unviewed', 'discarded'}
                or any(not isinstance(ids, list) or len(ids) > 200 or any(not isinstance(x, str) or not 1 <= len(x) <= 500 for x in ids)
                       for ids in change.values())
                or not all(recent_calendar_key(x) for x in change.get('discarded', []))):
            raise DomainError('validation_error', 'Supply viewed or unviewed attention IDs or recent discarded calendar keys')
    candidates = list(replies(runtime, ctx, owner=owner)['items'])
    with runtime.database.read() as uow:
        # Match the visible history of each current supported global; listing a board does not mark it read. Boards of
        # other registrations stay readable to the owner but raise no attention.
        placements = uow.connection.execute("""SELECT * FROM (
            SELECT v.*, a.profile_json, ROW_NUMBER() OVER (
                PARTITION BY v.agent_id ORDER BY v.placement_sequence DESC) AS board_rank
            FROM agent_viewbox_items v JOIN agent_profiles a ON a.agent_id=v.agent_id
            WHERE a.status='active'
        ) WHERE board_rank<=?""", (BOARD_LIMIT,)).fetchall()
        current = {agent: active_global(uow.connection, agent) is not None for agent in {row['agent_id'] for row in placements}}
        for row in (row for row in placements if current[row['agent_id']]):
            profile = json.loads(row['profile_json'])
            candidates.append({'id': attention_key(row), 'kind': 'viewbox', 'agent_id': row['agent_id'],
                'agent_name': profile.get('display_name') or profile.get('name') or 'Agent',
                'viewbox_item_id': row['id'], 'title': row['title'], 'text': row['title'],
                'created_at': row['placed_at'], 'placement_sequence': row['placement_sequence'], 'unread': True})
        # One read of every candidate agent's profile; a candidate with no agent, or whose agent has no profile, gets none.
        agent_ids = sorted({item['agent_id'] for item in candidates if item.get('agent_id')})
        profiles = {row[0]: json.loads(row[1]) for row in uow.connection.execute(
            'SELECT agent_id, profile_json FROM agent_profiles WHERE agent_id IN (SELECT value FROM json_each(?))',
            (json.dumps(agent_ids),))} if agent_ids else {}
        for item in candidates:
            data = profiles.get(item.get('agent_id'))
            if data is not None:
                item['presentation'] = {k: data[k] for k in ('role', 'icon', 'name', 'scope') if k in data}
        signoffs = runtime.signoffs.notifications.queue_rows(ctx, uow)
        # Reuse the reminder reader's scope and recipient checks. Each recurrence
        # and edit gets its own read marker; viewing never dismisses the reminder.
        runtime.application.authorize(ctx, runtime.application.registry.get('reminders_list'), (), uow, namespace='global')
        for row in runtime.reminders.due_for_queue(ctx, uow):
            candidates.append({'id': reminder_key(row), 'kind': 'reminder', 'reminder_id': row['reminder_id'],
                'title': row['text'], 'text': row['text'], 'created_at': row['updated_at']})
    for row in signoffs:
        candidates.append({'id': signoff_key(row), 'kind': 'signoff', 'signoff_id': row['id'],
            'title': row['title'], 'text': row['title'], 'category': row['category'],
            'project_id': row['review_project_id'], 'project': row['project_slug'],
            'created_at': row['created_at'],
            # Something to read and acknowledge, not a decision; a question for the owner, or something to do in a browser tab,
            # shows as one.
            **({'to_read': True} if row.get('input_kind') == 'acknowledge' else {}),
            **({'asks': row['input_kind']} if row.get('input_kind') in ('question', 'request', 'browser_action') else {})})
    # Only acknowledge exact versions the owner could see; a newer reply remains new.
    allowed = {item['id'] for item in candidates}
    seen = viewed(runtime.paths.runtime, ctx.principal_id, [x for x in (change or {}).get('viewed', []) if x in allowed],
                  [x for x in (change or {}).get('unviewed', []) if x in allowed])
    gone = discarded(runtime.paths.runtime, ctx.principal_id, (change or {}).get('discarded', []))
    groups = {}
    order = lambda item: (item['created_at'] or '', item.get('placement_sequence', 0), item['id'])
    for item in sorted(candidates, key=order):
        if item['id'] in seen or item.get('unread') is False:
            continue
        source = item.get('source', {})
        if item['kind'] == 'viewbox':
            group = ('viewbox', item['viewbox_item_id'])
        elif item['kind'] == 'reminder':
            group = ('reminder', item['reminder_id'])
        else:
            group = (item['kind'], item.get('agent_id'), bool(item.get('chat')), source.get('type'), source.get('project_id'), source.get('id')) if item['kind'] != 'signoff' else ('signoff', item['signoff_id'])
        previous = groups.get(group)
        groups[group] = {**item, 'viewed_ids': (previous['viewed_ids'] if previous else []) + [item['id']]}
    return {'items': sorted(groups.values(), key=order, reverse=True), 'discarded': sorted(gone)}
