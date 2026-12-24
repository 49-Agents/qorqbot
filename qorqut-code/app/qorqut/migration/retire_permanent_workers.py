"""The upgrade's retire pre-step: hand the permanent workers' open work to the coordinator, archive them, retire them.

``run(connection, paths)`` is called by ``upgrade.apply`` immediately before the schema transforms that take the delegation and
viewbox tables away, inside the upgrade's transaction. It never decides alone: ``plan`` lists everything it would do and
``render`` prints it (``apply --dry-run`` runs the chain up to this point, prints the plan and rolls back, so the list is exact).

What ``run`` does, in this order, and why:

1. ``inspect``: select the profiles, the open work that would be orphaned and the rows to export. Nothing is written.
2. Archive (only when there is something to archive; otherwise "nothing to archive" is logged and the step continues):
   ``<instance root>/archive/permanent-workers-<YYYYMMDD>/`` is built as ``<name>.partial/`` and renamed only when complete:
   one JSON per agent, the delegation, link-board and terminal-control exports, ``HANDOVER.md``, ``README.md``,
   ``SHA256SUMS`` (also of the files of the folders that step 4 moves in) and ``moves.jsonl`` (the journal of folder moves,
   which changes after the rename and is not summed). With no ``paths`` the step REFUSES; if the archive cannot be
   written the upgrade stops before any change.
3. Database changes (all inside the caller's transaction, so a failed transform undoes them): open Tasks, open reminders and
   recurring messages move to the coordinator or end, deliveries to the retired agents are settled, removed-tool cards are
   closed, profiles become ``retired``, their native owners are ``stopped``, the terminal-control pin is removed, and one
   ``workers_retired`` notice tells the coordinator where ``HANDOVER.md`` is.
4. After the caller commits, ``Retirement.finish`` MOVES each worker folder into ``<archive>/folders/`` (journalled first). If
   the process dies, ``finish_moves`` completes the journal at the next upgrade; if the transaction fails, nothing was moved
   and ``Retirement.discard`` removes the archive that was built.

An update of the installed app can still fail after that commit, and its updater then puts back only what it saved before.
So with ``update`` (its version) the folders stay in place and the first start of the new version moves them
(``finish_moves_at_start``): an update that has started is never taken back. What the step creates is named after the version
and not after the day, so ``places`` can tell the updater every name before anything is written.

Not reversible without the backup: the moved folders (move them back by ``moves.jsonl``), the ended reminders and recurring
messages and the settled deliveries. Reverting the schema transforms does not undo this step.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat

from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import SUPPORTED_GLOBAL_ROLES
from qorqut_operations.storage import safe_io
from qorqut.migration import delegation_handover, terminal_control_removal

_LOGGER = logging.getLogger(__name__)
ARCHIVE_DIRECTORY = 'archive'
ARCHIVE_PREFIX = 'permanent-workers-'
JOURNAL = 'moves.jsonl'
REFUSAL = 'Run the offline upgrade command; this step needs the instance paths to archive the retired agents.'


def _rows(connection, sql, parameters=()):
    cursor = connection.execute(sql, parameters)
    names = [item[0] for item in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def _tables(connection):
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(connection, table):
    return {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}


def selected_profiles(connection):
    """Select by role and status; the current coordinator and protected roles are never selected."""
    installation = connection.execute("SELECT management_coordinator_id FROM installation WHERE id='service'").fetchone()
    coordinator = installation[0] if installation else None
    protected = {'session', 'watcher', 'learning-applier', 'expert'}
    selected = []
    for row in _rows(connection, 'SELECT agent_id, name, workspace, status, profile_json FROM agent_profiles ORDER BY name, agent_id'):
        try:
            profile = json.loads(row.pop('profile_json'))
        except (TypeError, ValueError):
            continue
        role = (profile.get('role') or {}).get('id') if isinstance(profile, dict) else None
        scope = (profile.get('scope') or {}).get('kind') if isinstance(profile, dict) else None
        if scope != 'ecosystem' or not isinstance(role, str) or not role:
            continue
        if row['agent_id'] == coordinator or role in protected:
            continue
        if role == 'global-worker' or (role == 'ordubashy' and row['status'] != 'active') or role not in SUPPORTED_GLOBAL_ROLES:
            row['role'] = role
            selected.append(row)
    return selected


GROUPS = {'delegation': ('operational_assignments', 'operational_assignment_events', 'operational_delegation_bindings',
                         'operational_action_receipts', 'operational_event_claims'),
          'viewbox': ('agent_viewbox_boards', 'agent_viewbox_items'),
          'terminal_control': ('terminal_commands', 'terminal_actions'),
          'current_work': ('agent_current_work',)}
OWNER_ANSWERS = ('response_submitted', 'action_outcome')


def _require_known_shapes(connection, present):
    """The hand-over knows the reminder and broadcast stores as they are before the unified scheduler takes them over."""
    if 'reminders' in present and 'state' not in _columns(connection, 'reminders'):
        raise DomainError('upgrade_refused', 'The retire step does not know this reminders store; it has to be taught the scheduler form first.')
    if 'broadcasts' in present and 'status' not in _columns(connection, 'broadcasts'):
        raise DomainError('upgrade_refused', 'The retire step does not know this broadcasts store; it has to be taught the scheduler form first.')


def _ids(profiles):
    return json.dumps([row['agent_id'] for row in profiles])


def inspect(connection, *, include_counts=False):
    """List the hand-over and export inputs without changing the store or filesystem."""
    present = _tables(connection)
    _require_known_shapes(connection, present)
    profiles = selected_profiles(connection)
    identities = _ids(profiles)
    installation = connection.execute("SELECT management_coordinator_id, owner_principal_id FROM installation WHERE id='service'").fetchone()
    coordinator, owner = installation if installation else (None, None)
    result = {'coordinator': coordinator, 'owner': owner, 'profiles': profiles, 'tasks': [], 'task_edges': [],
              'reminders': [], 'owner_answers': [], 'broadcasts': [], 'kept_schedules': [], 'native_owners': [],
              'pending_deliveries': 0, 'removed_tool_cards': 0, 'proposed_cards': [], 'terminal_pins': 0,
              'exports': {'per_agent': [row['agent_id'] for row in profiles], 'delegation': [], 'viewbox': [], 'terminal_control': [],
                          'current_work': []},
              'drops': [], 'delegated': delegation_handover.handed_over(connection, present)}
    if profiles and 'tasks' in present:
        result['tasks'] = _rows(connection, "SELECT t.* FROM tasks t WHERE t.archived=0 AND t.status NOT IN ('done','cancelled') "
            "AND (EXISTS (SELECT 1 FROM json_each(t.worker_ids_json) w JOIN json_each(?) a ON a.value=w.value) OR "
            "EXISTS (SELECT 1 FROM relationships r JOIN json_each(?) a ON a.value=r.to_id WHERE r.project_id IS t.project_id "
            "AND r.from_type='task' AND r.from_id=t.id AND r.to_type='agent' AND r.role='assigned_to')) "
            'ORDER BY t.project_id,t.id', (identities, identities))
        result['task_edges'] = _rows(connection, "SELECT r.* FROM relationships r JOIN tasks t ON t.project_id IS r.project_id "
            "AND t.id=r.from_id JOIN json_each(?) a ON a.value=r.to_id WHERE r.from_type='task' AND r.to_type='agent' "
            "AND r.role='assigned_to' AND t.archived=0 AND t.status NOT IN ('done','cancelled') ORDER BY r.project_id,r.id", (identities,))
    if profiles and 'reminders' in present:
        result['reminders'] = _rows(connection, "SELECT r.* FROM reminders r JOIN json_each(?) a ON a.value=r.recipient_id "
            "WHERE r.state IN ('scheduled','due') ORDER BY r.id", (identities,))
        enrollments = {row[0] for row in connection.execute('SELECT reminder_id FROM browser_cleanup_enrollments')} if 'browser_cleanup_enrollments' in present else set()
        for reminder in result['reminders']:
            reminder['browser_cleanup'] = (reminder['id'] in enrollments or reminder['text'].casefold().startswith('daily browser cleanup'))
    if profiles and {'inbox_events', 'inbox_deliveries'} <= present:
        result['pending_deliveries'] = connection.execute(
            'SELECT count(*) FROM inbox_deliveries d JOIN json_each(?) a ON a.value=d.agent_id WHERE d.acknowledged_at IS NULL',
            (identities,)).fetchone()[0]
        if 'signoffs' in present:
            result['owner_answers'] = _rows(connection, "SELECT e.id AS event_id,e.source_id AS signoff_id,e.event_type,e.summary, "
                "e.visibility_json,e.created_at,d.agent_id,s.operation_name,s.decision_json,s.execution_json FROM inbox_events e "
                "JOIN inbox_deliveries d ON d.event_id=e.id JOIN json_each(?) a ON a.value=d.agent_id "
                "JOIN signoffs s ON s.id=e.source_id WHERE d.acknowledged_at IS NULL AND e.source_type='signoffs' "
                "AND e.event_type IN ('response_submitted','action_outcome') ORDER BY e.id,d.agent_id", (identities,))
    if profiles and 'broadcasts' in present:
        gone = {row['agent_id'] for row in profiles}
        for row in _rows(connection, "SELECT b.* FROM broadcasts b WHERE b.status IN ('active','paused') AND "
                "(b.sender_id IN (SELECT value FROM json_each(?)) OR EXISTS "
                "(SELECT 1 FROM json_tree(b.recipients_json) r JOIN json_each(?) a ON a.value=r.value)) ORDER BY b.id", (identities, identities)):
            recipients = json.loads(row['recipients_json'])
            kept = [item for item in recipients if item.get('agent_id') not in gone]
            row['kept_recipients'] = kept
            row['outcome'] = 'ended' if row['sender_id'] in gone or not kept else 'trimmed'
            result['broadcasts'].append(row)
    if profiles and 'schedules' in present:
        # Session schedules made from worker-pinned workflow schedules (release 1) keep running as sessions: list them only.
        result['kept_schedules'] = _rows(connection, "SELECT s.id,s.name,s.status,s.action_kind FROM schedules s WHERE s.status IN ('active','paused') "
            "AND json_valid(s.legacy_ref) AND json_extract(s.legacy_ref,'$.agent_id') IN (SELECT value FROM json_each(?)) ORDER BY s.id", (identities,))
    if profiles and 'native_session_owners' in present:
        result['native_owners'] = _rows(connection, "SELECT n.agent_id,n.desired_state FROM native_session_owners n "
            'JOIN json_each(?) a ON a.value=n.agent_id ORDER BY n.agent_id', (identities,))
    if profiles and 'signoffs' in present:
        result['proposed_cards'] = _rows(connection, "SELECT s.id,s.operation_name FROM signoffs s WHERE s.state='pending' AND "
            "(s.proposer_agent_id IN (SELECT value FROM json_each(?)) OR s.proposer_principal_id IN (SELECT value FROM json_each(?))) ORDER BY s.id",
            (identities, identities))
    if 'signoffs' in present:
        from qorqut.migration.session_schedules import CLOSED_ON_UPGRADE
        result['removed_tool_cards'] = connection.execute(
            f"SELECT count(*) FROM signoffs WHERE state='pending' AND operation_name IN ({','.join('?' for _ in CLOSED_ON_UPGRADE)})",
            tuple(sorted(CLOSED_ON_UPGRADE))).fetchone()[0]
    if 'agent_profiles' in present:
        result['terminal_pins'] = connection.execute(
            "SELECT count(*) FROM agent_profiles WHERE EXISTS (SELECT 1 FROM json_each(json_extract(profile_json,'$.plugins')) p "
            "WHERE json_extract(p.value,'$.id')='agent-terminal-control')").fetchone()[0]
    for group, names in GROUPS.items():
        for table in names:
            if table in present:
                result['exports'][group].append({'table': table, 'rows': connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]})
                result['drops'].append(table)
    if include_counts:
        from qorqut.migration.permanent_worker_export import count_agent_rows
        result['exports']['per_agent'] = [{'agent_id': row['agent_id'], 'rows': count_agent_rows(connection, row['agent_id'])}
                                          for row in profiles]
    return result


def hand_over_tasks(connection, report, stamp):
    """Move open assignments, including edge-only assignments, to the coordinator."""
    retired = {row['agent_id'] for row in report['profiles']}
    coordinator = report['coordinator']
    for task in report['tasks']:
        assigned = [agent for agent in json.loads(task['worker_ids_json']) if agent not in retired]
        if coordinator not in assigned:
            assigned.append(coordinator)
        connection.execute('UPDATE tasks SET worker_ids_json=?,revision=revision+1,updated_at=? WHERE project_id IS ? AND id=?',
                           (json.dumps(assigned, separators=(',', ':')), stamp, task['project_id'], task['id']))
    for edge in report['task_edges']:
        existing = connection.execute("SELECT 1 FROM relationships WHERE project_id IS ? AND from_type='task' AND from_id=? "
                                      "AND to_type='agent' AND to_id=? AND role='assigned_to' LIMIT 1",
                                      (edge['project_id'], edge['from_id'], coordinator)).fetchone()
        if existing:
            connection.execute('DELETE FROM relationships WHERE id=?', (edge['id'],))
        else:
            connection.execute('UPDATE relationships SET to_id=?,revision=revision+1,updated_at=? WHERE id=?',
                               (coordinator, stamp, edge['id']))


def hand_over_reminders(connection, report, stamp):
    """Move open reminders to the coordinator; the workers' enrolled browser-cleanup reminders just end."""
    for row in report['reminders']:
        cleanup = row['browser_cleanup']
        occurrence = row.get('current_occurrence_id')
        if occurrence:
            connection.execute('UPDATE reminder_occurrences SET closed_at=?,close_reason=? WHERE id=? AND close_reason IS NULL',
                               (stamp, 'cancelled' if cleanup else 'recipient_changed', occurrence))
        if cleanup:
            connection.execute("UPDATE reminders SET state='cancelled',current_occurrence_id=NULL,snoozed_until=NULL,"
                               "defer_until=NULL,revision=revision+1,updated_at=? WHERE id=?", (stamp, row['id']))
            continue
        changes = {'recipient_id': report['coordinator'], 'authority_principal_id': report['owner'],
                   'generation': row['generation'] + 1, 'revision': row['revision'] + 1, 'updated_at': stamp}
        if row['state'] == 'due':
            changes.update(state='scheduled', current_occurrence_id=None, next_at=stamp)
        connection.execute('UPDATE reminders SET ' + ','.join(f'{key}=?' for key in changes) + ' WHERE id=?',
                           (*changes.values(), row['id']))


def hand_over_broadcasts(connection, report, stamp):
    """Remove only the retiring agents from a recurring message's recipients; end it when its sender retires or no
    recipient remains. Deliveries still waiting for a retired recipient are marked unavailable."""
    gone = {row['agent_id'] for row in report['profiles']}
    for row in report['broadcasts']:
        if row['outcome'] == 'ended':
            connection.execute("UPDATE broadcasts SET status='cancelled',next_due_at=NULL,revision=revision+1,updated_at=? WHERE id=?",
                               (stamp, row['id']))
        else:
            connection.execute('UPDATE broadcasts SET recipients_json=?,revision=revision+1,updated_at=? WHERE id=?',
                               (json.dumps(row['kept_recipients'], separators=(',', ':')), stamp, row['id']))
        if 'broadcast_deliveries' in _tables(connection):
            for agent in gone:
                connection.execute("UPDATE broadcast_deliveries SET state='unavailable',detail='recipient retired',finished_at=? "
                                   "WHERE broadcast_id=? AND recipient_id=? AND state='pending'", (stamp, row['id'], agent))


def settle_deliveries(connection, report, stamp):
    """Settle every inbox delivery a retired agent will never read; the owner answers among them are in HANDOVER.md."""
    if {'inbox_deliveries'} <= _tables(connection) and report['profiles']:
        connection.execute("UPDATE inbox_deliveries SET acknowledged_at=?,outcome=COALESCE(outcome,'agent retired') "
                           "WHERE acknowledged_at IS NULL AND agent_id IN (SELECT value FROM json_each(?))", (stamp, _ids(report['profiles'])))


def retire_profiles(connection, report, stamp):
    """Stop native owners and retain readable profiles as retired history."""
    for row in report['profiles']:
        if row['status'] != 'retired':
            # The persisted profile schema uses active/inactive; retirement is the
            # archival status of the surrounding agent_profiles row.
            connection.execute("UPDATE agent_profiles SET status='retired',"
                               "profile_json=json_set(profile_json,'$.status','inactive','$.profile_revision',revision+1),"
                               'revision=revision+1,updated_at=? WHERE agent_id=?', (stamp, row['agent_id']))
        if 'native_session_owners' in _tables(connection):
            connection.execute("UPDATE native_session_owners SET desired_state='stopped' "
                               "WHERE agent_id=? AND desired_state<>'stopped'", (row['agent_id'],))


# ---------------------------------------------------------------------------------------------------------------------
# Folders, archive, journal
# ---------------------------------------------------------------------------------------------------------------------

def _safe(text):
    return ''.join(ch if ch.isalnum() or ch in '._-' else '_' for ch in str(text))[:60] or 'agent'


def _tree(path):
    """The number of files and bytes below ``path`` (read-only)."""
    files = size = 0
    for root, _, names in os.walk(path):
        for name in names:
            files += 1
            try:
                size += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return files, size


def _folders(connection, paths, profiles, *, measure=False):
    """The workspace folder of every selected agent that exists. A folder shared with an agent that stays is never listed."""
    if paths is None:
        return []
    staying = set()
    for (identity,) in connection.execute('SELECT agent_id FROM agent_profiles'):
        if identity not in {row['agent_id'] for row in profiles}:
            try:
                staying.add(paths.agent_workspace(identity))
            except ValueError:
                pass
    found = []
    for row in profiles:
        try:
            folder = paths.agent_workspace(row['agent_id'])
        except ValueError:
            continue
        if folder in staying or not folder.is_dir():
            continue
        item = {'agent_id': row['agent_id'], 'name': row['name'], 'source': str(folder)}
        if measure:
            item['files'], item['bytes'] = _tree(folder)
        found.append(item)
    return found


def archive_path(paths, prefix, stamp, update=None):
    """The first free archive folder ``<prefix><day>``, or ``<prefix><version>`` for an update of the installed app."""
    base = Path(paths.instance_root) / ARCHIVE_DIRECTORY
    name = prefix + (_safe(update) if update else stamp[:10].replace('-', ''))
    candidate, number = base / name, 1
    while candidate.exists() or Path(str(candidate) + '.partial').exists():
        number += 1
        candidate = base / f'{name}-{number}'
    return candidate


def _needs_archive(report, folders):
    rows = sum(item['rows'] for group in GROUPS for item in report['exports'][group])
    return bool(report['profiles'] or folders or rows)


def _append(journal, record):
    with open(journal, 'a', encoding='utf-8') as stream:
        stream.write(json.dumps(record, sort_keys=True) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def _journal(path):
    plans, done = [], set()
    try:
        lines = Path(path).read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return plans, done
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get('op') == 'plan':
            plans.append(record)
        elif record.get('op') == 'done':
            done.add((record['source'], record['dest']))
    return plans, done


def _relative(path, base):
    """``path`` relative to ``base`` (posix) so the journal and the archive survive a rename of either folder."""
    return Path(path).relative_to(base).as_posix()


def _resolve(entry, base):
    """A journal path: relative entries are under ``base``; an absolute entry (an older journal) is used as written."""
    path = Path(entry)
    return path if path.is_absolute() else Path(base) / path


def _perform(archive, root, only=None):
    """Finish the moves the journal of ``archive`` plans (sources are relative to the instance ``root``, destinations to the
    archive folder, wherever it now is). Idempotent: a move whose destination exists and whose source is gone
    is done; one whose source is gone and destination missing is recorded as lost. Returns the problems found."""
    journal = Path(archive) / JOURNAL
    plans, done = _journal(journal)
    problems = []
    for plan in plans:
        key = (plan['source'], plan['dest'])
        if key in done or (only is not None and plan['agent_id'] not in only):
            continue
        source, dest = _resolve(plan['source'], root), _resolve(plan['dest'], archive)
        try:
            if source.exists() and not os.path.lexists(dest):
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(dest))
            elif source.exists():
                problems.append(f'{source} and {dest} both exist; nothing moved')
                continue
            _append(journal, {'op': 'done', 'source': plan['source'], 'dest': plan['dest'],
                              **({} if os.path.lexists(dest) else {'note': 'source and destination both absent'})})
        except OSError as error:
            problems.append(f'{source}: {error}')
    return problems


def finish_moves(connection, paths):
    """Complete any journal whose upgrade committed but whose folder moves did not finish. Only the folders of agents that are
    ``retired`` in the store are moved, so the journal of an upgrade that never committed does nothing."""
    if paths is None:
        return []
    base = Path(paths.instance_root) / ARCHIVE_DIRECTORY
    if not base.is_dir():
        return []
    retired = {row[0] for row in connection.execute("SELECT agent_id FROM agent_profiles WHERE status='retired'")}
    problems = []
    for archive in sorted(base.glob(ARCHIVE_PREFIX + '*')):
        if archive.is_dir() and not archive.name.endswith('.partial'):
            problems += _perform(archive, paths.instance_root, retired)
    return problems


def finish_moves_at_start(database, paths):
    """The service start's hook: run ``finish_moves`` only when a moves journal exists. After an update of the installed
    app this is where the folders move; otherwise it completes an upgrade that died before its moves. Idempotent; a finished journal
    does nothing; folders that could not be moved are logged, never raised. ``database`` provides ``read()``."""
    if paths is None or not any((Path(paths.instance_root) / ARCHIVE_DIRECTORY).glob(f'{ARCHIVE_PREFIX}*/{JOURNAL}')):
        return []
    with database.read() as uow:
        problems = finish_moves(uow.connection, paths)
    for problem in problems:
        logging.getLogger(__name__).warning('Retired agent folder not moved: %s', problem)
    return problems


class Retirement:
    """What ``run`` left to do after the caller's commit, and how to undo the archive if the caller's transaction fails."""

    def __init__(self, archive=None, summary=None, handover_copy=None, root=None):
        self.archive, self.summary, self.root = archive, summary or {}, root
        self.handover_copy = handover_copy

    def finish(self):
        """Move the worker folders (after the commit). Problems are returned, not raised: the journal finishes at the next upgrade."""
        return _perform(self.archive, self.root) if self.archive else []

    def discard(self):
        """The upgrade failed before its commit: nothing was moved, so the archive built for it is removed."""
        _discard_handover(self.handover_copy)
        if self.archive:
            shutil.rmtree(self.archive, ignore_errors=True)


def _sums(directory, below=''):
    """``({place: checksum}, [places that cannot be read])`` of every file of ``directory``, with ``below`` before each place. A
    link, a socket or a pipe holds nothing of its own, so it is in neither."""
    sums, unread = {}, []

    def place(path):
        return below + Path(path).relative_to(directory).as_posix()
    for root, _, names in os.walk(directory, onerror=lambda error: unread.append(place(error.filename))):
        for name in names:
            path = Path(root) / name
            try:
                if stat.S_ISREG(path.lstat().st_mode):
                    with open(path, 'rb') as stream:
                        sums[place(path)] = hashlib.file_digest(stream, 'sha256').hexdigest()
            except OSError:
                unread.append(place(path))
    return sums, sorted(unread)


def _write_sums(path, sums):
    """The format of ``sha256sum``: a name with a line break or a backslash is escaped and its line starts with a backslash."""
    lines = []
    for name in sorted(sums):
        escaped = name.replace('\\', '\\\\').replace('\n', '\\n')
        lines.append(('\\' if escaped != name else '') + f'{sums[name]}  {escaped}\n')
    path.write_bytes(os.fsencode(''.join(lines)))


def _export_terminal(connection, directory):
    """Export terminal-control records before the removal transform."""
    return terminal_control_removal.export_terminal_control(connection, directory)


RECREATE = ('Recreate it as a session schedule (sessions_start with a schedule / schedules_session_set) '
            'if it is still wanted.')


def _timing(row):
    """The cron expression and timezone of a recurring message; other timing kinds are shown as their compact JSON."""
    timing = json.loads(row['timing_json'] or '{}')
    if timing.get('kind') == 'cron':
        return str(timing.get('schedule') or ''), str(timing.get('timezone') or '')
    return json.dumps(timing, sort_keys=True), str(timing.get('timezone') or '')


def _ended(report):
    return [row for row in report['broadcasts'] if row['outcome'] == 'ended']


def _recreates(row):
    """An ended recurring message is recreated as a session schedule only when it was active and recurring, not a paused
    message or a one-off."""
    return row['status'] == 'active' and json.loads(row['timing_json'] or '{}').get('kind') != 'once'


def _recreate_first(report):
    ended = _ended(report)
    return [row for row in ended if _recreates(row)] + [row for row in ended if not _recreates(row)]


def _recreate_lines(report, names):
    """Each ended recurring message to recreate in full (id, text, cron, timezone, former sender and recipients) for HANDOVER.md."""
    lines = []
    for row in _ended(report):
        if not _recreates(row):
            continue
        cron, zone = _timing(row)
        recipients = ', '.join(f"{names.get(i.get('agent_id'), i.get('agent_id'))}" for i in json.loads(row['recipients_json'])) or 'none'
        sender = names.get(row['sender_id'], row['sender_id'])
        lines += [f"- id {row['id']} ({row['name']}, was {row['status']})",
                  f"  - message: {json.dumps(row['message'], ensure_ascii=False)}",
                  f"  - cron: {cron}", f"  - timezone: {zone or 'none'}",
                  f"  - former sender: {sender}; former recipients: {recipients}"]
    return lines


def _handover_text(report, folders, stamp):
    names = {row['agent_id']: row['name'] for row in report['profiles']}
    lines = [f'# Hand-over of the retired permanent workers ({stamp[:10]})', '',
             'The upgrade retired these agents; their records are in this archive. This list is every open thing the upgrade moved, '
             'ended or left alone. Nothing here needs an answer unless a line says so.', '', '## Retired agents', '']
    lines += [f"- {row['name']} ({row['agent_id'][:8]}, role {row['role']}, was {row['status']})" for row in report['profiles']] or ['- none']
    lines += ['', f"## Open Tasks now assigned to you ({len(report['tasks'])})", '']
    lines += [f"- {task['title']} (task {task['id']}, project {task['project_id'] or 'global'}, {task['status']})" for task in report['tasks']] or ['- none']
    lines += ['', f"## Delegated jobs now yours ({len(report['delegated'])})",
              'No worker continues them. The plan, checkpoint and next step of each are in a comment on its Task.', '']
    lines += [f"- {' '.join(job['objective'].split())[:200]} (task {job['task_id']}, project {job['project_id'] or 'global'}, "
              f"{job['status'] or 'gone'}; handed over {job['day']})" for job in report['delegated']] or ['- none']
    lines += ['', f"## Reminders now yours ({sum(1 for r in report['reminders'] if not r['browser_cleanup'])})", '']
    lines += [f"- {row['text']} (reminder {row['id'][:8]}, was for {names.get(row['recipient_id'], row['recipient_id'])[:8]}, {row['state']})"
              for row in report['reminders'] if not row['browser_cleanup']] or ['- none']
    cleanups = [row for row in report['reminders'] if row['browser_cleanup']]
    lines += ['', f'## Browser-cleanup reminders ended ({len(cleanups)})', '']
    lines += [f"- {row['text']} (reminder {row['id'][:8]})" for row in cleanups] or ['- none']
    lines += ['', f"## Owner answers to the workers' cards that nobody read ({len(report['owner_answers'])})",
              'Read each one and act on it if it is still wanted.', '']
    for row in report['owner_answers']:
        lines.append(f"- card {row['signoff_id']} ({row['operation_name']}), for {names.get(row['agent_id'], row['agent_id'])[:8]}: "
                     f"{row['summary']} [{row['event_type']}] ({row['created_at']})")
    lines += ([] if report['owner_answers'] else ['- none'])
    lines += ['', f"## Recurring messages ended or changed ({len(report['broadcasts'])})", '']
    for row in report['broadcasts']:
        what = 'ended' if row['outcome'] == 'ended' else f"retired recipients removed, {len(row['kept_recipients'])} recipient(s) keep it"
        lines.append(f"- {row['name']} ({row['id'][:8]}, {row['status']}): {what}")
    lines += ([] if report['broadcasts'] else ['- none'])
    ended = [row for row in _ended(report) if _recreates(row)]
    lines += ['', f'## Recurring messages to recreate as session schedules ({len(ended)})', RECREATE, '']
    lines += _recreate_lines(report, names) or ['- none']
    dropped = [row for row in _ended(report) if not _recreates(row)]
    lines += ['', f'## Recurring messages ended, not to recreate (paused or one-off) ({len(dropped)})',
              'Each was paused or a one-off, so it is not offered for recreation. Its full text is here in case the owner wants it.', '']
    for row in dropped:
        cron, zone = _timing(row)
        recipients = ', '.join(f"{names.get(i.get('agent_id'), i.get('agent_id'))}" for i in json.loads(row['recipients_json'])) or 'none'
        lines += [f"- id {row['id']} ({row['name']}, was {row['status']}); timing: {cron}; timezone: {zone or 'none'}; "
                  f"former sender: {names.get(row['sender_id'], row['sender_id'])}; former recipients: {recipients}",
                  f"  - message: {json.dumps(row['message'], ensure_ascii=False)}"]
    lines += [] if dropped else ['- none']
    lines += ['', f"## Schedules kept ({len(report['kept_schedules'])})",
              'Workflow schedules that were pinned to a worker became session schedules in the same upgrade and keep running.', '']
    lines += [f"- {row['name'] or row['id']} ({row['id'][:8]}, {row['status']})" for row in report['kept_schedules']] or ['- none']
    lines += ['', f"## Cards the retired agents proposed that are still waiting ({len(report['proposed_cards'])})", '']
    lines += [f"- card {row['id']} ({row['operation_name']})" for row in report['proposed_cards']] or ['- none']
    lines += ['', '## Folders moved into this archive', '']
    lines += [f"- {row['name']}: {row['source']} -> folders/{Path(row['source']).name}" for row in folders] or ['- none']
    lines += ['', 'Archive: this folder (every path above that points into it is relative to it).', '']
    return '\n'.join(lines)


def _readme(report, counts, unread=()):
    lines = ['# Permanent workers archive', '',
             'Written by the Qorqbot upgrade that retired the permanent workers. Nothing in it is needed to run Qorqbot.', '',
             '- `agents/<name>-<id>.json`: one file per retired agent (profile, messages, conversations, reminders, recurring items, Task links, cards).',
             '- `delegation/`, `viewbox/`, `terminal-control/`, `current-work/`: the removed features\' rows, every owner.',
             '- `folders/`: the agents\' workspace folders, moved here, not copied.',
             '- `HANDOVER.md`: what was handed to the coordinator or ended. `moves.jsonl`: the journal of folder moves (source relative to the instance root, destination relative to this folder).',
             '- `SHA256SUMS`: the checksum of every file here, also of each file in `folders/` as it was when the upgrade retired its agent. '
             'Without one: itself, `moves.jsonl`, which changes as moves finish, links, and the files listed below, if any. '
             '`sha256sum -c SHA256SUMS` in this folder checks them once every move in `moves.jsonl` is done.', '', '## Counts', '']
    for name, value in counts.items():
        lines.append(f'- {name}: {value}')
    if unread:
        lines += ['', '## Files and folders without a checksum', '', 'The upgrade could not read them. They are moved like the others.', '']
        lines += [f'- {json.dumps(name)}' for name in unread]
    return '\n'.join(lines) + '\n'


def _build_archive(connection, paths, report, folders, stamp, update=None):
    archive = archive_path(paths, ARCHIVE_PREFIX, stamp, update)
    partial = Path(str(archive) + '.partial')
    try:
        partial.mkdir(parents=True)
        counts = {}
        from qorqut.migration.permanent_worker_export import export_agent, export_current_work, export_viewbox
        from qorqut.migration.delegation_export import export_delegation
        for row in report['profiles']:
            counts[f"agent {row['name']}"] = sum(export_agent(connection, row['agent_id'],
                                                          partial / 'agents' / f"{_safe(row['name'])}-{row['agent_id'][:8]}.json").values())
        counts['delegation'] = export_delegation(connection, partial / 'delegation')
        counts['viewbox'] = export_viewbox(connection, partial / 'viewbox')
        counts['terminal-control'] = _export_terminal(connection, partial / 'terminal-control')
        counts['current-work'] = export_current_work(connection, partial / 'current-work')
        (partial / 'folders').mkdir()
        sums, unread = {}, []
        for item in folders:
            dest = f"folders/{Path(item['source']).name}"
            _append(partial / JOURNAL, {'op': 'plan', 'agent_id': item['agent_id'], 'source': _relative(item['source'], paths.instance_root),
                                        'dest': dest})
            moved, unreadable = _sums(item['source'], dest + '/')   # nothing works in the folder any more: the instance is offline
            sums.update(moved)
            unread += unreadable
        (partial / JOURNAL).touch()
        (partial / 'HANDOVER.md').write_text(_handover_text(report, folders, stamp), encoding='utf-8')
        (partial / 'README.md').write_text(_readme(report, counts, unread), encoding='utf-8')
        own, unreadable = _sums(partial)
        if unreadable:
            raise OSError(f'{unreadable[0]} cannot be read')
        del own[JOURNAL]
        _write_sums(partial / 'SHA256SUMS', {**own, **sums})
        os.rename(partial, archive)
    except BaseException as error:
        shutil.rmtree(partial, ignore_errors=True)
        if isinstance(error, (OSError, ValueError)):
            raise DomainError('upgrade_refused', f'The archive of the retired agents could not be written ({error}); no changes made.') from error
        raise
    return archive, counts


# ---------------------------------------------------------------------------------------------------------------------
# The step
# ---------------------------------------------------------------------------------------------------------------------

class _Unit:
    """The few things the inbox's event writer asks of a unit of work, over the upgrade's own connection."""

    def __init__(self, connection):
        self.connection = connection

    def require_write(self):
        return None

    def repository(self, name):
        connection = self.connection

        class Repository:
            def get(self, key):
                cursor = connection.execute(f'SELECT * FROM "{name}" WHERE id=?', (key,))
                row = cursor.fetchone()
                return dict(zip([item[0] for item in cursor.description], row)) if row else None
        return Repository()


def _notice_timing(row):
    """Cron and timezone for the notice; a one-off is shown as 'once <time>' (its raw JSON is long)."""
    timing = json.loads(row['timing_json'] or '{}')
    if timing.get('kind') == 'cron':
        return str(timing.get('schedule') or ''), str(timing.get('timezone') or '')
    return f"{timing.get('kind') or 'timing'} {timing.get('at') or timing.get('next') or ''}".strip(), str(timing.get('timezone') or '')


def _notice_items(report, room):
    """One entry per ended recurring message, each with at least its id, cron and timezone, within ``room`` characters.

    The cut text of an active message (the ones to recreate) is shortened first, down to nothing; only then are ids cut to
    eight characters. A paused or one-off message is marked '[not active]' and carries no text. Every cut text ends '…'."""
    ended = _recreate_first(report)

    def build(limit, idlen):
        entries = []
        for row in ended:
            cron, zone = _notice_timing(row)
            entry = f'{row["id"][:idlen]} {cron} {zone}'.strip()
            if not _recreates(row):
                entry += ' [not active]'
            elif limit:
                text = ' '.join(str(row['message'] or '').split())
                entry += ' "' + (text if len(text) <= limit else text[:limit - 1].rstrip() + '…') + '"'
            entries.append(entry)
        return '; '.join(entries)

    for idlen in (len(ended[0]['id']) if ended else 0, 8):
        for limit in (*range(160, 0, -5), 0):
            text = build(limit, idlen)
            if len(text) <= room:
                return text
    return build(0, 8)[:max(room, 0)]


def _notice(connection, report, archive):
    from qorqut.workflow_runs import inbox
    counts = {'tasks': len(report['tasks']), 'reminders': sum(1 for r in report['reminders'] if not r['browser_cleanup']),
              'answers': len(report['owner_answers']), 'recurring': len(report['broadcasts'])}
    from qorqut.workflow_runs.inbox import SUMMARY_LIMIT
    pointer = Path(report.get('handover_path') or Path(archive) / 'HANDOVER.md')
    if _ended(report):
        head = f"Full handover: {pointer}. {RECREATE} Ended: "
        text = head + _notice_items(report, SUMMARY_LIMIT - len(head))
    else:
        text = (f"Full handover: {pointer}. {len(report['profiles'])} permanent worker(s) were retired by the upgrade. Handed to you: {counts['tasks']} open Task(s), "
                f"{counts['reminders']} reminder(s), {counts['answers']} unanswered owner answer(s); {counts['recurring']} recurring message(s) "
                f"changed.")
    previous = connection.row_factory
    connection.row_factory = sqlite3.Row          # the inbox's readers index rows by column name
    try:
        return inbox.tell_coordinator(_Unit(connection), inbox.WORKERS_RETIRED, Path(archive).name, text)
    finally:
        connection.row_factory = previous


def _remove_obsolete_pins(connection):
    return terminal_control_removal.unpin_terminal_control(connection)


ARCHIVE_LINE_PREFIX = 'Archive: '


def _handover_copy(paths, coordinator, archive):
    return paths.agent_workspace(coordinator) / 'work' / f'{Path(archive).name}-HANDOVER.md'


def places(connection, paths, update):
    """Every file and folder that ``run(update=update)`` can leave in the instance; none of them exists yet."""
    archive = archive_path(paths, ARCHIVE_PREFIX, None, update)
    found = [archive, Path(str(archive) + '.partial')]
    row = connection.execute("SELECT management_coordinator_id FROM installation WHERE id='service'").fetchone()
    if row and row[0]:
        found.append(_handover_copy(paths, row[0], archive))
    return found


def _copy_handover(paths, coordinator, archive):
    """Put the archive's handover inside the coordinator's own readable workspace."""
    content = (Path(archive) / 'HANDOVER.md').read_bytes()
    # The coordinator's copy lives outside the archive: its last line says where the archive is (a script may replace it later).
    content = content.rstrip(b'\n') + f'\n\n{ARCHIVE_LINE_PREFIX}{Path(archive).absolute()}\n'.encode('utf-8')
    target = _handover_copy(paths, coordinator, archive)
    safe_io.atomic_write(target, content, expected_hash=None)
    return target, hashlib.sha256(content).hexdigest()


def _discard_handover(copy):
    if copy is not None:
        try:
            safe_io.unlink(copy[0], expected_hash=copy[1], missing_ok=True)
        except (DomainError, OSError):
            _LOGGER.exception('Could not remove the uncommitted handover copy %s', copy[0])


def run(connection, paths, *, now=None, update=None):
    """The pre-step. The caller owns the transaction and calls ``finish`` on the result after its commit, ``discard`` if it fails.
    With ``update`` the caller leaves ``finish`` to the next start."""
    from qorqut_operations.contracts import utc_now
    from qorqut.migration import session_schedules
    stamp = now or utc_now()
    report = inspect(connection)
    folders = _folders(connection, paths, report['profiles'])
    archive, counts = None, {}
    if _needs_archive(report, folders):
        if paths is None:
            raise DomainError('upgrade_refused', REFUSAL)
        if report['profiles'] and not report['coordinator']:
            raise DomainError('upgrade_refused', 'The install has no coordinator to hand the retired agents\' work to; set one, then upgrade again.')
        archive, counts = _build_archive(connection, paths, report, folders, stamp, update)
    else:
        _LOGGER.info('Retire step: nothing to archive')
    handover_copy = None
    try:
        if any(row['status'] != 'retired' for row in report['profiles']):
            handover_copy = _copy_handover(paths, report['coordinator'], archive)
            report['handover_path'] = str(handover_copy[0])
        if report['profiles']:
            hand_over_tasks(connection, report, stamp)
            hand_over_reminders(connection, report, stamp)
            hand_over_broadcasts(connection, report, stamp)
            settle_deliveries(connection, report, stamp)
            retire_profiles(connection, report, stamp)
        session_schedules._close_removed_cards(connection)
        _remove_obsolete_pins(connection)
        if any(row['status'] != 'retired' for row in report['profiles']):
            _notice(connection, report, archive)     # a rerun that only archives already retired profiles tells nobody
    except BaseException:
        _discard_handover(handover_copy)
        if archive:
            shutil.rmtree(archive, ignore_errors=True)
        raise
    return Retirement(archive, {'archived': archive is not None, 'archive': str(archive) if archive else None, 'counts': counts,
                                'agents': len(report['profiles']), 'folders': len(folders)}, handover_copy,
                      Path(paths.instance_root) if paths is not None else None)


# ---------------------------------------------------------------------------------------------------------------------
# Dry run
# ---------------------------------------------------------------------------------------------------------------------

def plan(connection, paths):
    """Everything ``run`` would do, without writing a thing (the folders are measured, not touched)."""
    report = inspect(connection, include_counts=True)
    report['folders'] = _folders(connection, paths, report['profiles'], measure=True)
    report['needs_archive'] = _needs_archive(report, report['folders'])
    report['archive'] = str(archive_path(paths, ARCHIVE_PREFIX, datetime.now(timezone.utc).isoformat())) if paths is not None else None
    return report


def _human(size):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            return f'{size:.0f} {unit}' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024


def render(report):
    """The dry run as one readable document (markdown): moves, ends, exports, drops."""
    names = {row['agent_id']: row['name'] for row in report['profiles']}
    out = ['# Retire step: dry run', '']
    if not report['needs_archive']:
        return '\n'.join(out + ['Nothing to archive: no agent is selected and no removed feature holds rows. The step does nothing.', ''])
    out += [f"Archive folder: `{report['archive']}`  (built as `.partial`, renamed when complete)",
            f"Coordinator who receives the work: `{report['coordinator']}`", '', f"## Profiles retired ({len(report['profiles'])})", '',
            '| name | id | role | status now |', '|---|---|---|---|']
    out += [f"| {r['name']} | {r['agent_id'][:8]} | {r['role']} | {r['status']} → retired |" for r in report['profiles']]
    out += ['', '## Folders moved (not copied) into `<archive>/folders/`', '']
    out += [f"- {r['name']}: `{r['source']}` ({r['files']} files, {_human(r['bytes'])})" for r in report['folders']] or ['- none']
    out += ['', f"## Open Tasks moved to the coordinator ({len(report['tasks'])}; {len(report['task_edges'])} assigned_to edge(s))", '']
    edges = {}
    for edge in report['task_edges']:
        edges.setdefault((edge['project_id'], edge['from_id']), []).append(edge['to_id'])
    label = lambda identity: names.get(identity, identity[:8])
    out += [f"- `{(t['project_id'] or 'global')[:8]}` / {t['id'][:8]}: {t['title']} ({t['status']}; assigned to "
            f"{', '.join(dict.fromkeys(label(i) for i in [*json.loads(t['worker_ids_json']), *edges.get((t['project_id'], t['id']), [])])) or 'nobody'})"
            for t in report['tasks']] or ['- none']
    out += ['', f"## Delegated jobs handed to the coordinator ({len(report['delegated'])})", '']
    out += [f"- {' '.join(job['objective'].split())[:200]} (on {'a new Task' if job['new_task'] else 'Task ' + str(job['task_id'])})"
            for job in report['delegated']] or ['- none']
    keep = [r for r in report['reminders'] if not r['browser_cleanup']]
    clean = [r for r in report['reminders'] if r['browser_cleanup']]
    out += ['', f'## Reminders moved to the coordinator ({len(keep)})', '']
    out += [f"- {r['id'][:8]} {r['state']}: {r['text']} (for {names.get(r['recipient_id'], '?')})" for r in keep] or ['- none']
    out += ['', f'## Browser-cleanup reminders ended ({len(clean)})', '']
    out += [f"- {r['id'][:8]}: {r['text']} (for {names.get(r['recipient_id'], '?')})" for r in clean] or ['- none']
    out += ['', f"## Unanswered owner answers listed for the coordinator ({len(report['owner_answers'])})", '']
    out += [f"- card {r['signoff_id']} ({r['operation_name']}) to {names.get(r['agent_id'], '?')}: {r['summary']} [{r['event_type']}]" for r in report['owner_answers']] or ['- none']
    out += [f"", f"Inbox deliveries to the retired agents settled as 'agent retired': {report['pending_deliveries']}", '']
    ended = [r for r in report['broadcasts'] if r['outcome'] == 'ended']
    trimmed = [r for r in report['broadcasts'] if r['outcome'] == 'trimmed']
    recreate = [r for r in ended if _recreates(r)]
    out += [f'## Becomes a session schedule (Ordubashy recreates it) ({len(recreate)})', '']
    for r in recreate:
        cron, zone = _timing(r)
        out.append(f"- {r['id'][:8]} ({r['status']}): {r['name']}; cron {cron}, timezone {zone or 'none'}, text: "
                   f"{json.dumps(' '.join(str(r['message'] or '').split())[:200], ensure_ascii=False)}")
    gone = [r for r in ended if not _recreates(r)]
    out += ['', f'## Recurring messages ended, not recreated: paused or one-off (text in HANDOVER.md) ({len(gone)})', '']
    out += [f"- {r['id'][:8]} ({r['status']}): {r['name']}" for r in gone] or ['- none']
    out += ['', f'## Recurring messages trimmed ({len(trimmed)})', '']
    out += [f"- {r['id'][:8]} ({r['status']}): {r['name']}; {len(json.loads(r['recipients_json'])) - len(r['kept_recipients'])} recipient(s) removed, "
            f"{len(r['kept_recipients'])} keep it" for r in trimmed]
    out += [] if report['broadcasts'] else ['- none']
    out += ['', f"## Schedules kept running ({len(report['kept_schedules'])})", '']
    out += [f"- {r['id'][:8]} {r['status']}: {r['name']}" for r in report['kept_schedules']] or ['- none']
    out += ['', f"Pending cards of removed tools closed 'the tool was replaced; ask again': {report['removed_tool_cards']}",
            f"Pending cards the retired agents proposed (left as they are, listed in HANDOVER.md): {len(report['proposed_cards'])}",
            f"Native session owners set to stopped: {sum(1 for r in report['native_owners'] if r['desired_state'] != 'stopped')} of {len(report['native_owners'])}",
            f"Profiles losing the terminal-control pin: {report['terminal_pins']}", '', '## Exported (rows)', '']
    out += [f"- per agent `agents/<name>-<id>.json`: {sum(v for v in item['rows'].values())} rows for {names.get(item['agent_id'])}"
            for item in report['exports']['per_agent']]
    for group in ('delegation', 'viewbox', 'terminal_control', 'current_work'):
        out += [f"- {group.replace('_', '-')}/{item['table']}: {item['rows']} rows" for item in report['exports'][group]]
    out += ['', '## Tables dropped by the schema transforms after this step', '']
    out += [f'- {name}' for name in report['drops']] or ['- none']
    out += ['', 'The coordinator gets one `workers_retired` inbox notice naming `<archive>/HANDOVER.md`. '
            'Nothing above is written by the dry run.', '']
    return '\n'.join(out)
