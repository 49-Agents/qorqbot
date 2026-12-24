"""The delegated assignments still open when durable delegation goes, handed to Ordubashy once, as Tasks.

The upgrade that takes delegation out drops ``operational_assignments``; a store may come to it with assignments still open. No
part of this release can read or continue one, so ``run`` ends each and gives the work to the configured coordinator (Ordubashy),
or to the agent that delegated it when none is configured, in the records that stay: a comment with the objective, plan,
checkpoint, next step and the rest of what the next worker would have been given, on the first Task the assignment names that is
still open, which is then assigned to Ordubashy too; an assignment that names no open Task gets a new one. One notice of that Task
announces it. The assignment's ``handed_over`` event names the Task and keeps the state and reason the assignment had.

``handed_over`` lists every assignment that was ever handed over, for ``HANDOVER.md`` and the dry run; that includes the ones an
earlier release ended the same way when its workers stopped, which ``run`` leaves alone because they are no longer open.

``run`` is one of the upgrade's own steps, run in the same transaction before the retire step (see ``upgrade.apply``), so that the
archive, ``HANDOVER.md`` and the dry run all show the work where it now is. It is data only and has no reverse. An ended assignment
is never handed over again, so running it twice adds nothing."""
from __future__ import annotations

import json

from qorqut_operations.contracts import new_id, utc_now
from qorqut_operations.project_lifecycle import in_active_project
from qorqut_operations.tasks.identity import new_task_id, register_public_id

EVENT = 'handed_over'
REASON = 'Delegated workers have ended; this work was handed over'
COMMENT = 19_900     # characters of one comment, which holds at most 20,000
PARTS = (('Next step', 'next_step'), ('Waiting until', 'wake_at'), ('Waiting for', 'wake_condition_json'), ('Plan', 'plan_json'),
         ('Checkpoint', 'checkpoint_json'), ('Result so far', 'result_json'), ('Linked records', 'links_json'), ('Scope', 'scope_json'),
         ('Constraints', 'constraints_json'), ('Evidence of completion', 'completion_evidence_json'),
         ('When to escalate', 'escalation_rules_json'), ('Internal recipients', 'internal_recipients_json'))


def _rows(connection, sql, parameters=()):
    cursor = connection.execute(sql, parameters)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def account(work) -> list[str]:
    """Everything needed to go on with the work, as the text of one comment, or of several when it is longer than one holds."""
    was = work['state'] + (f" ({work['dispatch_reason']})" if work['dispatch_reason'] else '')
    text = ['Delegated work handed over by the upgrade. Its worker has ended and nothing continues it until you do.',
            f"**Objective**\n{work['objective']}", f'**State until now**\n{was}']
    for title, column in PARTS:
        value = json.loads(work[column] or 'null') if column.endswith('_json') else work[column]
        if value:
            text.append(f'**{title}**\n' + (value if isinstance(value, str) else
                                            '```json\n' + json.dumps(value, indent=1, ensure_ascii=False) + '\n```'))
    text = '\n\n'.join(text)
    pieces = [text[start:start + COMMENT] for start in range(0, len(text), COMMENT)]
    return pieces if len(pieces) == 1 else [f'Part {number} of {len(pieces)}\n\n{piece}' for number, piece in enumerate(pieces, 1)]


def task_of(connection, work, taker, now):
    """``(project_id, id, new)`` of the Task that takes the work: the first one it names that is open, or a new one."""
    for named in json.loads(work['links_json']).get('tasks', ()):
        found = connection.execute("SELECT project_id,id FROM tasks WHERE id=? COLLATE NOCASE AND archived=0 AND "
            "status NOT IN ('done','cancelled') AND " + in_active_project('tasks.project_id'), (named,)).fetchone()
        if found:
            connection.execute('UPDATE tasks SET updated_at=?,revision=revision+1 WHERE id=?', (now, found[1]))
            return found[0], found[1], False
    project = connection.execute('SELECT id FROM projects WHERE id=? AND archived_at IS NULL', (work['project_id'],)).fetchone()
    project, identity = project[0] if project else None, new_task_id(connection)
    # It records no worker, which is true, and so stands under ``unowned`` on Ordubashy's Todo until it is taken or delegated.
    connection.execute("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) VALUES(?,?,?,'open',?,?,?)",
                       (project, identity, ' '.join(work['objective'].split())[:200], taker, now, now))
    register_public_id(connection, identity)
    return project, identity, True


def hand_over(connection, work, taker, now) -> dict:
    """Put the work on its Task, assigned to ``taker``, and announce that; what the assignment's event says about the Task."""
    project, task, new = task_of(connection, work, taker, now)
    if not connection.execute("SELECT 1 FROM relationships WHERE project_id IS ? AND from_type='task' AND from_id=? AND role='assigned_to' "
                              'AND to_id=?', (project, task, taker)).fetchone():
        connection.execute("INSERT INTO relationships(project_id,id,from_type,from_id,to_type,to_id,role,created_by,created_at,updated_at) "
            "VALUES(?,?,'task',?,'agent',?,'assigned_to',?,?,?)", (project, new_id(), task, taker, taker, now, now))
    # The Task's own notice: the notices of assignments are settled in this same upgrade, because nothing can show them.
    event = connection.execute("INSERT INTO inbox_events(project_id,source_type,source_id,source_revision,event_type,summary,created_at) "
        "SELECT project_id,'tasks',id,revision,?,?,? FROM tasks WHERE id=?",
        ('created,note_added' if new else 'assignment_changed,note_added',
         'Delegated work is yours now; no worker continues it. Its plan, checkpoint and next step are in the comment on this Task: '
         + work['objective'][:300], now, task)).lastrowid
    connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (taker, event))
    pieces, parent = account(work), work['parent_principal_id']
    for identity, piece in zip(sorted(new_id() for _ in pieces), pieces):     # a discussion orders comments of one time by id
        connection.execute("INSERT INTO thread_messages(project_id,id,item_type,item_id,body,author_id,recorder_id,attribution_json,"
            "event_id,created_at) VALUES(?,?,'task',?,?,?,?,'{\"kind\":\"self\"}',?,?)",
            (project, identity, task, piece, parent, parent, event, now))
    return {'task_id': task, 'new_task': new}


def run(connection) -> int:
    """End every open assignment and hand each to the agent that takes it over; the number handed over."""
    installation = connection.execute("SELECT management_coordinator_id FROM installation WHERE id='service'").fetchone()
    coordinator = installation[0] if installation else None
    works = _rows(connection, "SELECT * FROM operational_assignments WHERE state NOT IN ('completed','cancelled') ORDER BY created_at,id")
    captured = connection.execute('SELECT COALESCE(MAX(id),0) FROM inbox_changes').fetchone()[0]
    for work in works:
        now, identity, parent, generation = utc_now(), work['id'], work['parent_principal_id'], work['execution_generation'] + 1
        connection.execute("UPDATE operational_assignments SET state='cancelled',dispatch_reason=?,execution_generation=?,lease_id=NULL,"
            'lease_until=NULL,execution_started_at=NULL,updated_at=?,revision=revision+1 WHERE id=?', (REASON, generation, now, identity))
        place = hand_over(connection, work, coordinator or parent, now)
        connection.execute('INSERT INTO operational_assignment_events(id,assignment_id,sequence,execution_generation,actor_principal_id,'
            'event_type,payload_json,created_at) SELECT ?,?,COALESCE(MAX(sequence),0)+1,?,?,?,?,? FROM operational_assignment_events '
            'WHERE assignment_id=?', (new_id(), identity, generation, parent, EVENT,
                                      json.dumps({'state': work['state'], 'dispatch_reason': work['dispatch_reason'], **place}), now, identity))
    # The notice of each Task is the one announcement; the rows the capture triggers wrote would announce every record again.
    connection.execute('DELETE FROM inbox_changes WHERE id>?', (captured,))
    return len(works)


def handed_over(connection, tables) -> list[dict]:
    """Every assignment handed over, now or by an earlier release: its objective, its Task and how that Task stands."""
    if 'operational_assignment_events' not in tables:
        return []
    return _rows(connection, "SELECT a.objective,substr(e.created_at,1,10) AS day,json_extract(e.payload_json,'$.task_id') AS task_id,"
        "coalesce(json_extract(e.payload_json,'$.new_task'),0) AS new_task,t.project_id,t.status FROM operational_assignment_events e "
        'JOIN operational_assignments a ON a.id=e.assignment_id LEFT JOIN tasks t '
        "ON t.id=json_extract(e.payload_json,'$.task_id') WHERE e.event_type=? ORDER BY e.created_at,a.id", (EVENT,))
