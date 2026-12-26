from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3

from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import SUPPORTED_GLOBAL_ROLES
from qorqut_operations.storage import safe_io
from qorqut.migration import (_upgrade_archive, delegation_export, delegation_handover, delegation_tables, permanent_worker_export,
                              session_schedules, terminal_control_removal)
from qorqut.migration._upgrade_archive import rows, tables

_LOGGER = logging.getLogger(__name__)
_PREFIX = 'permanent-workers-'
_JOURNAL = 'moves.jsonl'
_REFUSAL = 'Run the offline upgrade command; this step needs the instance paths to archive the retired agents.'
_RECREATE = 'Recreate it as a session schedule (sessions_start with a schedule / schedules_session_set) if it is still wanted.'
_GROUPS = {'delegation': delegation_tables.TABLES, 'viewbox': ('agent_viewbox_boards', 'agent_viewbox_items'),
           'terminal_control': ('terminal_commands', 'terminal_actions'), 'current_work': ('agent_current_work',)}


def selected_profiles(connection):
    installation = connection.execute("SELECT management_coordinator_id FROM installation WHERE id='service'").fetchone()
    selected = []
    for row in rows(connection, 'SELECT agent_id, name, workspace, status, profile_json FROM agent_profiles ORDER BY name, agent_id'):
        try:
            profile = json.loads(row.pop('profile_json'))
        except (TypeError, ValueError):
            continue
        if not isinstance(profile, dict) or (profile.get('scope') or {}).get('kind') != 'ecosystem':
            continue
        role = (profile.get('role') or {}).get('id')
        if (not isinstance(role, str) or role in ('', 'session', 'watcher', 'learning-applier', 'expert')
                or (installation and row['agent_id'] == installation[0])):
            continue
        if role == 'global-worker' or role not in SUPPORTED_GLOBAL_ROLES or (role == 'ordubashy' and row['status'] != 'active'):
            selected.append({**row, 'role': role})
    return selected


def _ids(profiles):
    return json.dumps([row['agent_id'] for row in profiles])


def inspect(connection, *, include_counts=False):
    present = tables(connection)
    for table, column in (('reminders', 'state'), ('broadcasts', 'status')):
        if table in present and column not in {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}:
            raise DomainError('upgrade_refused', f'The retire step does not know this {table} store; '
                              'it has to be taught the scheduler form first.')
    profiles = selected_profiles(connection)
    retiring = _ids(profiles)

    def found(sql, *needed):
        return rows(connection, sql, (retiring,) * sql.count('?')) if profiles and present.issuperset(needed) else []

    def number(sql, parameters=()):
        return connection.execute(f'SELECT count(*) FROM {sql}', parameters).fetchone()[0]
    installation = connection.execute("SELECT management_coordinator_id, owner_principal_id FROM installation WHERE id='service'").fetchone()
    result = dict(zip(('coordinator', 'owner'), installation or (None, None)), profiles=profiles)
    result['tasks'] = found(
        "SELECT t.* FROM tasks t WHERE t.archived=0 AND t.status NOT IN ('done','cancelled') "
        'AND (EXISTS (SELECT 1 FROM json_each(t.worker_ids_json) w JOIN json_each(?) a ON a.value=w.value) OR '
        'EXISTS (SELECT 1 FROM relationships r JOIN json_each(?) a ON a.value=r.to_id WHERE r.project_id IS t.project_id '
        "AND r.from_type='task' AND r.from_id=t.id AND r.to_type='agent' AND r.role='assigned_to')) ORDER BY t.project_id,t.id", 'tasks')
    result['task_edges'] = found(
        'SELECT r.* FROM relationships r JOIN tasks t ON t.project_id IS r.project_id AND t.id=r.from_id '
        "JOIN json_each(?) a ON a.value=r.to_id WHERE r.from_type='task' AND r.to_type='agent' AND r.role='assigned_to' "
        "AND t.archived=0 AND t.status NOT IN ('done','cancelled') ORDER BY r.project_id,r.id", 'tasks')
    result['reminders'] = found("SELECT r.* FROM reminders r JOIN json_each(?) a ON a.value=r.recipient_id "
                                "WHERE r.state IN ('scheduled','due') ORDER BY r.id", 'reminders')
    enrolled = {row['reminder_id'] for row in found('SELECT reminder_id FROM browser_cleanup_enrollments',
                                                    'reminders', 'browser_cleanup_enrollments')}
    for row in result['reminders']:
        row['browser_cleanup'] = row['id'] in enrolled or row['text'].casefold().startswith('daily browser cleanup')
    inbox = ('inbox_events', 'inbox_deliveries')
    pending = found('SELECT count(*) FROM inbox_deliveries d JOIN json_each(?) a ON a.value=d.agent_id WHERE d.acknowledged_at IS NULL',
                    *inbox)
    result['owner_answers'] = found(
        'SELECT e.id AS event_id,e.source_id AS signoff_id,e.event_type,e.summary, e.visibility_json,e.created_at,d.agent_id,'
        's.operation_name,s.decision_json,s.execution_json FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id '
        'JOIN json_each(?) a ON a.value=d.agent_id JOIN signoffs s ON s.id=e.source_id WHERE d.acknowledged_at IS NULL '
        "AND e.source_type='signoffs' AND e.event_type IN ('response_submitted','action_outcome') ORDER BY e.id,d.agent_id",
        *inbox, 'signoffs')
    gone = {row['agent_id'] for row in profiles}
    result['broadcasts'] = found(
        "SELECT b.* FROM broadcasts b WHERE b.status IN ('active','paused') AND (b.sender_id IN (SELECT value FROM json_each(?)) "
        'OR EXISTS (SELECT 1 FROM json_tree(b.recipients_json) r JOIN json_each(?) a ON a.value=r.value)) ORDER BY b.id', 'broadcasts')
    for row in result['broadcasts']:
        row['kept_recipients'] = [item for item in json.loads(row['recipients_json']) if item.get('agent_id') not in gone]
        row['outcome'] = 'ended' if row['sender_id'] in gone or not row['kept_recipients'] else 'trimmed'
    # Schedules that were pinned to a worker run on as sessions, so they are only listed.
    result['kept_schedules'] = found(
        "SELECT s.id,s.name,s.status,s.action_kind FROM schedules s WHERE s.status IN ('active','paused') AND json_valid(s.legacy_ref) "
        "AND json_extract(s.legacy_ref,'$.agent_id') IN (SELECT value FROM json_each(?)) ORDER BY s.id", 'schedules')
    result['native_owners'] = found('SELECT n.agent_id,n.desired_state FROM native_session_owners n JOIN json_each(?) a '
                                    'ON a.value=n.agent_id ORDER BY n.agent_id', 'native_session_owners')
    result['pending_deliveries'] = pending[0]['count(*)'] if pending else 0
    proposed = found(
        "SELECT s.id,s.operation_name FROM signoffs s WHERE s.state='pending' AND (s.proposer_agent_id IN "
        '(SELECT value FROM json_each(?)) OR s.proposer_principal_id IN (SELECT value FROM json_each(?))) ORDER BY s.id', 'signoffs')
    removed = sorted(session_schedules.CLOSED_ON_UPGRADE)
    result['removed_tool_cards'] = number(f"signoffs WHERE state='pending' AND operation_name IN ({','.join('?' * len(removed))})",
                                          removed) if 'signoffs' in present else 0
    result['proposed_cards'] = proposed
    result['terminal_pins'] = number(
        "agent_profiles WHERE EXISTS (SELECT 1 FROM json_each(json_extract(profile_json,'$.plugins')) p "
        "WHERE json_extract(p.value,'$.id')='agent-terminal-control')") if 'agent_profiles' in present else 0
    result['exports'] = {'per_agent': [row['agent_id'] for row in profiles]}
    for group, names in _GROUPS.items():
        result['exports'][group] = [{'table': name, 'rows': number(f'"{name}"')} for name in names if name in present]
    if include_counts:
        result['exports']['per_agent'] = [
            {'agent_id': agent, 'rows': permanent_worker_export.count_agent_rows(connection, agent)} for agent in result['exports']['per_agent']]
    result['drops'] = [name for names in _GROUPS.values() for name in names if name in present]
    result['delegated'] = delegation_handover.handed_over(connection, present)
    return result


def hand_over_tasks(connection, report, stamp):
    retired, coordinator = {row['agent_id'] for row in report['profiles']}, report['coordinator']
    for task in report['tasks']:
        assigned = [agent for agent in json.loads(task['worker_ids_json']) if agent not in retired]
        if coordinator not in assigned:
            assigned.append(coordinator)
        connection.execute('UPDATE tasks SET worker_ids_json=?,revision=revision+1,updated_at=? WHERE project_id IS ? AND id=?',
                           (json.dumps(assigned, separators=(',', ':')), stamp, task['project_id'], task['id']))
    for edge in report['task_edges']:
        if connection.execute("SELECT 1 FROM relationships WHERE project_id IS ? AND from_type='task' AND from_id=? AND to_type='agent' "
                              "AND to_id=? AND role='assigned_to' LIMIT 1", (edge['project_id'], edge['from_id'], coordinator)).fetchone():
            connection.execute('DELETE FROM relationships WHERE id=?', (edge['id'],))
        else:
            connection.execute('UPDATE relationships SET to_id=?,revision=revision+1,updated_at=? WHERE id=?',
                               (coordinator, stamp, edge['id']))


def hand_over_reminders(connection, report, stamp):
    for row in report['reminders']:
        cleanup, occurrence = row['browser_cleanup'], row.get('current_occurrence_id')
        if occurrence:
            connection.execute('UPDATE reminder_occurrences SET closed_at=?,close_reason=? WHERE id=? AND close_reason IS NULL',
                               (stamp, 'cancelled' if cleanup else 'recipient_changed', occurrence))
        if cleanup:
            connection.execute("UPDATE reminders SET state='cancelled',current_occurrence_id=NULL,snoozed_until=NULL,defer_until=NULL,"
                               'revision=revision+1,updated_at=? WHERE id=?', (stamp, row['id']))
        else:
            changes = {'recipient_id': report['coordinator'], 'authority_principal_id': report['owner'],
                       'generation': row['generation'] + 1, 'revision': row['revision'] + 1, 'updated_at': stamp}
            if row['state'] == 'due':
                changes |= {'state': 'scheduled', 'current_occurrence_id': None, 'next_at': stamp}
            connection.execute(f"UPDATE reminders SET {','.join(f'{column}=?' for column in changes)} WHERE id=?",
                               (*changes.values(), row['id']))


def _hand_over_broadcasts(connection, report, stamp):
    gone = {profile['agent_id'] for profile in report['profiles']}
    for row in report['broadcasts']:
        if row['outcome'] == 'ended':
            connection.execute("UPDATE broadcasts SET status='cancelled',next_due_at=NULL,revision=revision+1,updated_at=? WHERE id=?",
                               (stamp, row['id']))
        else:
            connection.execute('UPDATE broadcasts SET recipients_json=?,revision=revision+1,updated_at=? WHERE id=?',
                               (json.dumps(row['kept_recipients'], separators=(',', ':')), stamp, row['id']))
        for agent in gone if 'broadcast_deliveries' in tables(connection) else ():
            connection.execute("UPDATE broadcast_deliveries SET state='unavailable',detail='recipient retired',finished_at=? "
                               "WHERE broadcast_id=? AND recipient_id=? AND state='pending'", (stamp, row['id'], agent))


def _settle_deliveries(connection, report, stamp):
    if 'inbox_deliveries' in tables(connection):
        connection.execute("UPDATE inbox_deliveries SET acknowledged_at=?,outcome=COALESCE(outcome,'agent retired') "
                           'WHERE acknowledged_at IS NULL AND agent_id IN (SELECT value FROM json_each(?))', (stamp, _ids(report['profiles'])))


def retire_profiles(connection, report, stamp):
    for row in report['profiles']:
        if row['status'] != 'retired':
            # The schema of the profile itself knows only active and inactive.
            connection.execute("UPDATE agent_profiles SET status='retired',"
                               "profile_json=json_set(profile_json,'$.status','inactive','$.profile_revision',revision+1),"
                               'revision=revision+1,updated_at=? WHERE agent_id=?', (stamp, row['agent_id']))
        if 'native_session_owners' in tables(connection):
            connection.execute("UPDATE native_session_owners SET desired_state='stopped' WHERE agent_id=? AND desired_state<>'stopped'",
                               (row['agent_id'],))


def _measured(folder):
    """The number of files below ``folder`` and their bytes."""
    files = size = 0
    for root, _, names in os.walk(folder):
        for name in names:
            files += 1
            try:
                size += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return {'files': files, 'bytes': size}


def _folders(connection, paths, profiles, *, measure=False):
    """The existing workspace folders of ``profiles``, without any that an agent who stays uses too."""
    if paths is None:
        return []

    def workspace(agent):
        try:
            return paths.agent_workspace(agent)
        except ValueError:
            return None
    retiring = {row['agent_id'] for row in profiles}
    staying = {workspace(agent) for (agent,) in connection.execute('SELECT agent_id FROM agent_profiles') if agent not in retiring}
    found = [(row, workspace(row['agent_id'])) for row in profiles]
    return [{'agent_id': row['agent_id'], 'name': row['name'], 'source': str(folder), **(_measured(folder) if measure else {})}
            for row, folder in found if folder is not None and folder not in staying and folder.is_dir()]


def _needs_archive(report, folders):
    return bool(report['profiles'] or folders or any(item['rows'] for group in _GROUPS for item in report['exports'][group]))


def _append(journal, record):
    with open(journal, 'a', encoding='utf-8') as stream:
        stream.write(json.dumps(record, sort_keys=True) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def _journal(path):
    """``(planned moves, {(source, dest) of each finished one})``; a torn line counts as not written."""
    plans, done = [], set()
    try:
        lines = Path(path).read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        lines = []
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


def _perform(archive, root, only=None):
    """Finish the planned moves of ``archive`` (``only``: of these agents) and return the problems. Sources are relative to the
    instance ``root`` and destinations to ``archive``; the absolute paths of an older journal win over both when joined."""
    journal, problems = Path(archive) / _JOURNAL, []
    plans, done = _journal(journal)
    for plan in plans:
        move = {'source': plan['source'], 'dest': plan['dest']}
        if tuple(move.values()) in done or (only is not None and plan['agent_id'] not in only):
            continue
        source, dest = Path(plan['source']), Path(archive) / plan['dest']
        if not source.is_absolute():
            source = Path(root) / source
        try:
            if source.exists():
                if os.path.lexists(dest):
                    problems.append(f'{source} and {dest} both exist; nothing moved')
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(dest))
            if not os.path.lexists(dest):
                move['note'] = 'source and destination both absent'
            _append(journal, {'op': 'done', **move})
        except OSError as error:
            problems.append(f'{source}: {error}')
    return problems


def finish_moves(connection, paths):
    """Complete the moves that an interrupted upgrade left. Only agents retired in the store count: the journal of an upgrade
    that never committed moves nothing."""
    if paths is None or not (base := Path(paths.instance_root) / 'archive').is_dir():
        return []
    retired = {row[0] for row in connection.execute("SELECT agent_id FROM agent_profiles WHERE status='retired'")}
    return [problem for archive in sorted(base.glob(_PREFIX + '*'))
            if archive.is_dir() and archive.suffix != '.partial' for problem in _perform(archive, paths.instance_root, retired)]


def finish_moves_at_start(database, paths):
    """For the start of the service: logs and returns the problems, and opens no connection when there is no journal. After an
    update of the installed app the folders move here."""
    if paths is None or not any((Path(paths.instance_root) / 'archive').glob(f'{_PREFIX}*/{_JOURNAL}')):
        return []
    with database.read() as uow:
        problems = finish_moves(uow.connection, paths)
    for problem in problems:
        _LOGGER.warning('Retired agent folder not moved: %s', problem)
    return problems


class Retirement:
    """What is left after the caller's transaction: ``finish`` after its commit, ``discard`` after its failure."""

    def __init__(self, archive=None, summary=None, handover_copy=None, root=None):
        self.archive, self.summary, self.root, self.handover_copy = archive, summary or {}, root, handover_copy

    def finish(self):
        """Move the folders and return the problems; the journal lets the next upgrade finish them."""
        return _perform(self.archive, self.root) if self.archive else []

    def discard(self):
        if self.handover_copy is not None:
            target, digest = self.handover_copy
            try:
                safe_io.unlink(target, expected_hash=digest, missing_ok=True)
            except (DomainError, OSError):
                _LOGGER.exception('Could not remove the uncommitted handover copy %s', target)
        if self.archive:
            shutil.rmtree(self.archive, ignore_errors=True)


def _timing(row, brief=False):
    """``(cron, timezone)`` of a recurring message; another kind of timing gives its JSON, or with ``brief`` its kind and time."""
    timing = json.loads(row['timing_json'] or '{}')
    if timing.get('kind') == 'cron':
        shown = str(timing.get('schedule') or '')
    elif brief:
        shown = f"{timing.get('kind') or 'timing'} {timing.get('at') or timing.get('next') or ''}".strip()
    else:
        shown = json.dumps(timing, sort_keys=True)
    return shown, str(timing.get('timezone') or '')


def _ended(report):
    """The ended recurring messages: those to recreate (active and not one-off) and the others."""
    recreate, dropped = [], []
    for row in report['broadcasts']:
        if row['outcome'] == 'ended':
            wanted = row['status'] == 'active' and json.loads(row['timing_json'] or '{}').get('kind') != 'once'
            (recreate if wanted else dropped).append(row)
    return recreate, dropped


def _reminders(report):
    """The reminders that move and the browser-cleanup ones that end."""
    return ([row for row in report['reminders'] if not row['browser_cleanup']],
            [row for row in report['reminders'] if row['browser_cleanup']])


def _names(report):
    return {row['agent_id']: row['name'] for row in report['profiles']}


def _objective(job):
    return ' '.join(job['objective'].split())[:200]


def _section(title, lines, *notes, empty='- none'):
    return ['', f'## {title}', *notes, '', *(lines or ([empty] if empty else []))]


def _handover_text(report, folders, stamp):
    names = _names(report)
    named = lambda agent: names.get(agent, agent)
    (moved, cleanups), (recreate, dropped) = _reminders(report), _ended(report)

    def ended(row):
        cron, zone = _timing(row)
        recipients = ', '.join(str(named(item.get('agent_id'))) for item in json.loads(row['recipients_json'])) or 'none'
        return (f"- id {row['id']} ({row['name']}, was {row['status']})", f"  - message: {json.dumps(row['message'], ensure_ascii=False)}",
                cron, zone or 'none', f"former sender: {named(row['sender_id'])}; former recipients: {recipients}")
    recreated, other = [], []
    for title, message, cron, zone, people in map(ended, recreate):
        recreated += [title, message, f'  - cron: {cron}', f'  - timezone: {zone}', f'  - {people}']
    for title, message, cron, zone, people in map(ended, dropped):
        other += [f'{title}; timing: {cron}; timezone: {zone}; {people}', message]
    changed = [f"- {row['name']} ({row['id'][:8]}, {row['status']}): " + (
        'ended' if row['outcome'] == 'ended' else f"retired recipients removed, {len(row['kept_recipients'])} recipient(s) keep it")
        for row in report['broadcasts']]
    return '\n'.join([
        f'# Hand-over of the retired permanent workers ({stamp[:10]})', '',
        'The upgrade retired these agents; their records are in this archive. This list is every open thing the upgrade moved, '
        'ended or left alone. Nothing here needs an answer unless a line says so.',
        *_section('Retired agents', [f"- {row['name']} ({row['agent_id'][:8]}, role {row['role']}, was {row['status']})"
                                     for row in report['profiles']]),
        *_section(f"Open Tasks now assigned to you ({len(report['tasks'])})", [
            f"- {task['title']} (task {task['id']}, project {task['project_id'] or 'global'}, {task['status']})" for task in report['tasks']]),
        *_section(f"Delegated jobs now yours ({len(report['delegated'])})", [
            f"- {_objective(job)} (task {job['task_id']}, project {job['project_id'] or 'global'}, {job['status'] or 'gone'}; "
            f"handed over {job['day']})" for job in report['delegated']],
            'No worker continues them. The plan, checkpoint and next step of each are in a comment on its Task.'),
        *_section(f'Reminders now yours ({len(moved)})', [
            f"- {row['text']} (reminder {row['id'][:8]}, was for {named(row['recipient_id'])[:8]}, {row['state']})" for row in moved]),
        *_section(f'Browser-cleanup reminders ended ({len(cleanups)})', [f"- {row['text']} (reminder {row['id'][:8]})" for row in cleanups]),
        *_section(f"Owner answers to the workers' cards that nobody read ({len(report['owner_answers'])})", [
            f"- card {row['signoff_id']} ({row['operation_name']}), for {named(row['agent_id'])[:8]}: {row['summary']} "
            f"[{row['event_type']}] ({row['created_at']})" for row in report['owner_answers']],
            'Read each one and act on it if it is still wanted.'),
        *_section(f"Recurring messages ended or changed ({len(changed)})", changed),
        *_section(f'Recurring messages to recreate as session schedules ({len(recreate)})', recreated, _RECREATE),
        *_section(f'Recurring messages ended, not to recreate (paused or one-off) ({len(dropped)})', other,
                  'Each was paused or a one-off, so it is not offered for recreation. Its full text is here in case the owner wants it.'),
        *_section(f"Schedules kept ({len(report['kept_schedules'])})", [
            f"- {row['name'] or row['id']} ({row['id'][:8]}, {row['status']})" for row in report['kept_schedules']],
            'Workflow schedules that were pinned to a worker became session schedules in the same upgrade and keep running.'),
        *_section(f"Cards the retired agents proposed that are still waiting ({len(report['proposed_cards'])})", [
            f"- card {row['id']} ({row['operation_name']})" for row in report['proposed_cards']]),
        *_section('Folders moved into this archive', [
            f"- {row['name']}: {row['source']} -> folders/{Path(row['source']).name}" for row in folders]),
        '', 'Archive: this folder (every path above that points into it is relative to it).', ''])


_README = '''# Permanent workers archive

Written by the Qorqbot upgrade that retired the permanent workers. Nothing in it is needed to run Qorqbot.

- `agents/<name>-<id>.json`: one file per retired agent (profile, messages, conversations, reminders, recurring items, Task links, cards).
- `delegation/`, `viewbox/`, `terminal-control/`, `current-work/`: the removed features' rows, every owner.
- `folders/`: the agents' workspace folders, moved here, not copied.
- `HANDOVER.md`: what was handed to the coordinator or ended. `moves.jsonl`: the journal of folder moves (source relative to the instance root, destination relative to this folder).
- `SHA256SUMS`: the checksum of every file here, also of each file in `folders/` as it was when the upgrade retired its agent. Without one: itself, `moves.jsonl`, which changes as moves finish, links, and the files listed below, if any. `sha256sum -c SHA256SUMS` in this folder checks them once every move in `moves.jsonl` is done.

## Counts

'''


def _build_archive(connection, paths, report, folders, stamp, update):
    archive, counts, moved, unread = _upgrade_archive.folder(paths, _PREFIX, stamp, update), {}, {}, []
    with _upgrade_archive.building(archive, 'retired agents', unsummed=(_JOURNAL,), later=moved) as partial:
        for row in report['profiles']:
            name = _upgrade_archive.safe(row['name']) or 'agent'
            counts[f"agent {row['name']}"] = sum(permanent_worker_export.export_agent(
                connection, row['agent_id'], partial / 'agents' / f"{name}-{row['agent_id'][:8]}.json").values())
        for name, export in (('delegation', delegation_export.export_delegation), ('viewbox', permanent_worker_export.export_viewbox),
                             ('terminal-control', terminal_control_removal.export_terminal_control),
                             ('current-work', permanent_worker_export.export_current_work)):
            counts[name] = export(connection, partial / name)
        (partial / 'folders').mkdir()
        (partial / _JOURNAL).touch()
        for item in folders:
            source = Path(item['source'])
            _append(partial / _JOURNAL, {'op': 'plan', 'agent_id': item['agent_id'], 'dest': f'folders/{source.name}',
                                         'source': source.relative_to(paths.instance_root).as_posix()})
            found, unreadable = _upgrade_archive.sums(source, f'folders/{source.name}/')    # offline: nothing writes there any more
            moved.update(found)
            unread += unreadable
        (partial / 'HANDOVER.md').write_text(_handover_text(report, folders, stamp), encoding='utf-8')
        readme = _README + ''.join(f'- {name}: {value}\n' for name, value in counts.items())
        if unread:
            readme += '\n'.join(_section('Files and folders without a checksum', [f'- {json.dumps(name)}' for name in unread],
                                         '', 'The upgrade could not read them. They are moved like the others.')) + '\n'
        (partial / 'README.md').write_text(readme, encoding='utf-8')
    return archive, counts


class _Unit:
    """As much of a unit of work as the event writer of the inbox uses."""

    def __init__(self, connection, table=None):
        self.connection, self._table = connection, table

    def require_write(self):
        return None

    def repository(self, name):
        return _Unit(self.connection, name)

    def get(self, key):
        return next(iter(rows(self.connection, f'SELECT * FROM "{self._table}" WHERE id=?', (key,))), None)


def _notice_items(report, room):
    """One entry for each ended recurring message within ``room`` characters. The texts of the messages to recreate give way
    first, then the ids are cut to eight characters."""
    recreate, dropped = _ended(report)

    def entry(row, active, limit, width):
        start = f"{row['id'][:width]} {' '.join(_timing(row, brief=True))}".strip()
        if not active:
            return start + ' [not active]'
        words = ' '.join(str(row['message'] or '').split())
        if len(words) > limit:
            words = words[:max(limit - 1, 0)].rstrip() + '…'
        return f'{start} "{words}"' if limit else start

    def joined(limit, width):
        return '; '.join([entry(row, True, limit, width) for row in recreate] + [entry(row, False, limit, width) for row in dropped])
    full = len((recreate + dropped)[0]['id']) if recreate or dropped else 0
    for width in (full, 8):
        for limit in (*range(160, 0, -5), 0):
            if len(text := joined(limit, width)) <= room:
                return text
    return text[:max(room, 0)]


def _notice(connection, report, archive):
    from qorqut.workflow_runs import inbox
    pointer = Path(report.get('handover_path') or Path(archive) / 'HANDOVER.md')
    text = f'Full handover: {pointer}. '
    if any(_ended(report)):
        text += f'{_RECREATE} Ended: '
        text += _notice_items(report, inbox.SUMMARY_LIMIT - len(text))
    else:
        text += (f"{len(report['profiles'])} permanent worker(s) were retired by the upgrade. Handed to you: {len(report['tasks'])} open "
                 f"Task(s), {len(_reminders(report)[0])} reminder(s), {len(report['owner_answers'])} unanswered owner answer(s); "
                 f"{len(report['broadcasts'])} recurring message(s) changed.")
    previous, connection.row_factory = connection.row_factory, sqlite3.Row       # the inbox reads columns by name
    try:
        return inbox.tell_coordinator(_Unit(connection), inbox.WORKERS_RETIRED, Path(archive).name, text)
    finally:
        connection.row_factory = previous


def _handover_copy(paths, coordinator, archive):
    return paths.agent_workspace(coordinator) / 'work' / f'{archive.name}-HANDOVER.md'


def places(connection, paths, update):
    """What ``run(update=update)`` can leave in the instance."""
    found = _upgrade_archive.places(paths, _PREFIX, update)
    row = connection.execute("SELECT management_coordinator_id FROM installation WHERE id='service'").fetchone()
    return [*found, _handover_copy(paths, row[0], found[0])] if row and row[0] else found


def _copy_handover(paths, coordinator, archive):
    """Write the hand-over, with the place of the archive as its last line, into the workspace of the coordinator."""
    content = (archive / 'HANDOVER.md').read_bytes().rstrip(b'\n') + f'\n\nArchive: {archive.absolute()}\n'.encode()
    target = _handover_copy(paths, coordinator, archive)
    safe_io.atomic_write(target, content, expected_hash=None)
    return target, hashlib.sha256(content).hexdigest()


def run(connection, paths, *, now=None, update=None):
    """The caller owns the transaction, and calls ``finish`` on the result after its commit or ``discard`` after a failure. With
    ``update``, as for ``upgrade.apply``, it leaves ``finish`` to the next start."""
    from qorqut_operations.contracts import utc_now     # bound here: a replaced clock has to reach every run
    stamp, report = now or utc_now(), inspect(connection)
    profiles, folders = report['profiles'], _folders(connection, paths, report['profiles'])
    result = Retirement(root=Path(paths.instance_root) if paths is not None else None)
    counts = {}
    if _needs_archive(report, folders):
        if paths is None:
            raise DomainError('upgrade_refused', _REFUSAL)
        if profiles and not report['coordinator']:
            raise DomainError('upgrade_refused', "The install has no coordinator to hand the retired agents' work to; "
                              'set one, then upgrade again.')
        result.archive, counts = _build_archive(connection, paths, report, folders, stamp, update)
    else:
        _LOGGER.info('Retire step: nothing to archive')
    # A run that only archives profiles which were retired before tells nobody.
    news = any(row['status'] != 'retired' for row in profiles)
    try:
        if news:
            result.handover_copy = _copy_handover(paths, report['coordinator'], result.archive)
            report['handover_path'] = str(result.handover_copy[0])
        if profiles:
            hand_over_tasks(connection, report, stamp)
            hand_over_reminders(connection, report, stamp)
            _hand_over_broadcasts(connection, report, stamp)
            _settle_deliveries(connection, report, stamp)
            retire_profiles(connection, report, stamp)
        session_schedules._close_removed_cards(connection)
        terminal_control_removal.unpin_terminal_control(connection)
        if news:
            _notice(connection, report, result.archive)
    except BaseException:
        result.discard()
        raise
    archive = result.archive
    result.summary = {'archived': archive is not None, 'archive': str(archive) if archive else None, 'counts': counts,
                      'agents': len(profiles), 'folders': len(folders)}
    return result


def plan(connection, paths):
    """The report of ``inspect`` with what ``run`` would archive; writes nothing."""
    report = inspect(connection, include_counts=True)
    folders = _folders(connection, paths, report['profiles'], measure=True)
    archive = None if paths is None else str(_upgrade_archive.folder(paths, _PREFIX, datetime.now(timezone.utc).isoformat()))
    return {**report, 'folders': folders, 'needs_archive': _needs_archive(report, folders), 'archive': archive}


def _human(size):
    if size < 1024:
        return f'{size:.0f} B'
    for unit in ('KB', 'MB', 'GB'):
        size /= 1024
        if size < 1024 or unit == 'GB':
            return f'{size:.1f} {unit}'


def render(report):
    """The report of ``plan`` as markdown."""
    out = ['# Retire step: dry run', '']
    if not report['needs_archive']:
        return '\n'.join([*out, 'Nothing to archive: no agent is selected and no removed feature holds rows. The step does nothing.', ''])
    names = _names(report)
    known = lambda agent: names.get(agent, '?')
    (moved, cleanups), (recreate, dropped) = _reminders(report), _ended(report)
    trimmed = [row for row in report['broadcasts'] if row['outcome'] == 'trimmed']
    edges = {}
    for edge in report['task_edges']:
        edges.setdefault((edge['project_id'], edge['from_id']), []).append(edge['to_id'])

    def assigned(task):
        agents = [*json.loads(task['worker_ids_json']), *edges.get((task['project_id'], task['id']), [])]
        return ', '.join(dict.fromkeys(names.get(agent, agent[:8]) for agent in agents)) or 'nobody'

    def recreated(row):
        cron, zone = _timing(row)
        words = json.dumps(' '.join(str(row['message'] or '').split())[:200], ensure_ascii=False)
        return f"- {row['id'][:8]} ({row['status']}): {row['name']}; cron {cron}, timezone {zone or 'none'}, text: {words}"
    exports = [f"- per agent `agents/<name>-<id>.json`: {sum(item['rows'].values())} rows for {names.get(item['agent_id'])}"
               for item in report['exports']['per_agent']]
    exports += [f"- {group.replace('_', '-')}/{item['table']}: {item['rows']} rows" for group in _GROUPS for item in report['exports'][group]]
    return '\n'.join([
        *out, f"Archive folder: `{report['archive']}`  (built as `.partial`, renamed when complete)",
        f"Coordinator who receives the work: `{report['coordinator']}`",
        *_section(f"Profiles retired ({len(report['profiles'])})", [
            '| name | id | role | status now |', '|---|---|---|---|',
            *(f"| {row['name']} | {row['agent_id'][:8]} | {row['role']} | {row['status']} → retired |" for row in report['profiles'])]),
        *_section('Folders moved (not copied) into `<archive>/folders/`', [
            f"- {row['name']}: `{row['source']}` ({row['files']} files, {_human(row['bytes'])})" for row in report['folders']]),
        *_section(f"Open Tasks moved to the coordinator ({len(report['tasks'])}; {len(report['task_edges'])} assigned_to edge(s))", [
            f"- `{(task['project_id'] or 'global')[:8]}` / {task['id'][:8]}: {task['title']} ({task['status']}; assigned to {assigned(task)})"
            for task in report['tasks']]),
        *_section(f"Delegated jobs handed to the coordinator ({len(report['delegated'])})", [
            f"- {_objective(job)} (on {'a new Task' if job['new_task'] else 'Task ' + str(job['task_id'])})" for job in report['delegated']]),
        *_section(f'Reminders moved to the coordinator ({len(moved)})', [
            f"- {row['id'][:8]} {row['state']}: {row['text']} (for {known(row['recipient_id'])})" for row in moved]),
        *_section(f'Browser-cleanup reminders ended ({len(cleanups)})', [
            f"- {row['id'][:8]}: {row['text']} (for {known(row['recipient_id'])})" for row in cleanups]),
        *_section(f"Unanswered owner answers listed for the coordinator ({len(report['owner_answers'])})", [
            f"- card {row['signoff_id']} ({row['operation_name']}) to {known(row['agent_id'])}: {row['summary']} [{row['event_type']}]"
            for row in report['owner_answers']]),
        '', f"Inbox deliveries to the retired agents settled as 'agent retired': {report['pending_deliveries']}",
        *_section(f'Becomes a session schedule (Ordubashy recreates it) ({len(recreate)})', [*map(recreated, recreate)], empty=None),
        *_section(f'Recurring messages ended, not recreated: paused or one-off (text in HANDOVER.md) ({len(dropped)})', [
            f"- {row['id'][:8]} ({row['status']}): {row['name']}" for row in dropped]),
        *_section(f'Recurring messages trimmed ({len(trimmed)})', [
            f"- {row['id'][:8]} ({row['status']}): {row['name']}; "
            f"{len(json.loads(row['recipients_json'])) - len(row['kept_recipients'])} recipient(s) removed, {len(row['kept_recipients'])} keep it"
            for row in trimmed], empty=None if report['broadcasts'] else '- none'),
        *_section(f"Schedules kept running ({len(report['kept_schedules'])})", [
            f"- {row['id'][:8]} {row['status']}: {row['name']}" for row in report['kept_schedules']]),
        '', f"Pending cards of removed tools closed 'the tool was replaced; ask again': {report['removed_tool_cards']}",
        f"Pending cards the retired agents proposed (left as they are, listed in HANDOVER.md): {len(report['proposed_cards'])}",
        f"Native session owners set to stopped: {sum(row['desired_state'] != 'stopped' for row in report['native_owners'])} "
        f"of {len(report['native_owners'])}",
        f"Profiles losing the terminal-control pin: {report['terminal_pins']}",
        *_section('Exported (rows)', exports, empty=None),
        *_section('Tables dropped by the schema transforms after this step', [f'- {name}' for name in report['drops']]),
        '', 'The coordinator gets one `workers_retired` inbox notice naming `<archive>/HANDOVER.md`. Nothing above is written by the dry run.',
        ''])
