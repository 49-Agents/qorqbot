"""The delegated assignments still open when their workers end, handed to Ordubashy once, as Tasks.

A durable assignment was driven by the separate supervisor process: its dispatcher claimed the assignment, ran a worker for each
turn and renewed the lease. This release has no such process and no tool that reads or controls an assignment, so an open one
would stay open for good: its notices unseen, the events its worker had claimed held back, and every Task it names unable to
move. Nothing can drive it any further, so ``run`` ends it and gives the work to the configured coordinator (Ordubashy), or to
the agent that delegated it when none is configured.

The work goes where every later release keeps it: a comment with the objective, plan, checkpoint, next step and the rest of what
the next worker would have been given, on the first Task the assignment names that is still open, which is then assigned to
Ordubashy too; an assignment that names no open Task gets a new one. One inbox notice says which Task. The row itself stays as it
was apart from its state, and its ``handed_over`` event keeps the state and reason it had. Earlier notices stay unread. The
credentials of its workers are revoked and the events they had claimed go back to the parent.

It is one of the upgrade's own steps, run in the same transaction (see ``upgrade.apply``) when a store passes from the last state
in which assignments ran. It is data only and has no reverse. An ended assignment is never handed over again, and none is made
after that, so running it twice adds nothing."""
from __future__ import annotations

import json

from qorqut_operations.contracts import new_id, utc_now
from qorqut_operations.project_lifecycle import in_active_project
from qorqut_operations.tasks.identity import new_task_id, register_public_id

SOURCE, EVENT = 'operational_assignments', 'handed_over'
REASON = 'Delegated workers have ended; this work was handed over'
COMMENT = 19_900     # characters of one comment, which holds at most 20,000
PARTS = (('Next step', 'next_step'), ('Waiting until', 'wake_at'), ('Waiting for', 'wake_condition_json'), ('Plan', 'plan_json'),
         ('Checkpoint', 'checkpoint_json'), ('Result so far', 'result_json'), ('Linked records', 'links_json'), ('Scope', 'scope_json'),
         ('Constraints', 'constraints_json'), ('Evidence of completion', 'completion_evidence_json'),
         ('When to escalate', 'escalation_rules_json'), ('Internal recipients', 'internal_recipients_json'))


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
    """``(project_id, id)`` of the Task that takes the work: the first one it names that is open, or a new one."""
    for named in json.loads(work['links_json']).get('tasks', ()):
        found = connection.execute("SELECT project_id,id FROM tasks WHERE id=? COLLATE NOCASE AND archived=0 AND "
            "status NOT IN ('done','cancelled') AND " + in_active_project('tasks.project_id'), (named,)).fetchone()
        if found:
            connection.execute('UPDATE tasks SET updated_at=?,revision=revision+1 WHERE id=?', (now, found[1]))
            return tuple(found)
    project = connection.execute('SELECT id FROM projects WHERE id=? AND archived_at IS NULL', (work['project_id'],)).fetchone()
    project, identity = project[0] if project else None, new_task_id(connection)
    # It records no worker, which is true, and so stands under ``unowned`` on Ordubashy's Todo until it is taken or delegated.
    connection.execute("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) VALUES(?,?,?,'open',?,?,?)",
                       (project, identity, ' '.join(work['objective'].split())[:200], taker, now, now))
    register_public_id(connection, identity)
    return project, identity


def hand_over(connection, work, taker, now) -> str:
    """Put the work on its Task, assigned to ``taker``; the Task's id."""
    project, task = task_of(connection, work, taker, now)
    if not connection.execute("SELECT 1 FROM relationships WHERE project_id IS ? AND from_type='task' AND from_id=? AND role='assigned_to' "
                              'AND to_id=?', (project, task, taker)).fetchone():
        connection.execute("INSERT INTO relationships(project_id,id,from_type,from_id,to_type,to_id,role,created_by,created_at,updated_at) "
            "VALUES(?,?,'task',?,'agent',?,'assigned_to',?,?,?)", (project, new_id(), task, taker, taker, now, now))
    pieces, parent = account(work), work['parent_principal_id']
    for identity, piece in zip(sorted(new_id() for _ in pieces), pieces):     # a discussion orders comments of one time by id
        connection.execute("INSERT INTO thread_messages(project_id,id,item_type,item_id,body,author_id,recorder_id,attribution_json,"
            "created_at) VALUES(?,?,'task',?,?,?,?,'{\"kind\":\"self\"}',?)", (project, identity, task, piece, parent, parent, now))
    return task


def run(connection) -> int:
    """End every open assignment and hand each to the agent that takes it over; the number handed over."""
    installation = connection.execute("SELECT management_coordinator_id FROM installation WHERE id='service'").fetchone()
    coordinator = installation[0] if installation else None
    found = connection.execute("SELECT * FROM operational_assignments WHERE state NOT IN ('completed','cancelled') ORDER BY created_at,id")
    names = [column[0] for column in found.description]
    works = [dict(zip(names, row)) for row in found.fetchall()]
    captured = connection.execute('SELECT COALESCE(MAX(id),0) FROM inbox_changes').fetchone()[0]
    for work in works:
        now, identity, parent = utc_now(), work['id'], work['parent_principal_id']
        generation, taker = work['execution_generation'] + 1, coordinator or parent
        connection.execute("UPDATE operational_assignments SET state='cancelled',dispatch_reason=?,execution_generation=?,lease_id=NULL,"
            'lease_until=NULL,execution_started_at=NULL,updated_at=?,revision=revision+1 WHERE id=?', (REASON, generation, now, identity))
        connection.execute('UPDATE operational_delegation_bindings SET revoked_at=?,updated_at=?,revision=revision+1 '
            'WHERE assignment_id=? AND revoked_at IS NULL', (now, now, identity))
        connection.execute("UPDATE operational_event_claims SET state='released',lease_until=NULL,updated_at=?,revision=revision+1 "
            "WHERE assignment_id=? AND state='claimed'", (now, identity))
        task = hand_over(connection, work, taker, now)
        connection.execute('INSERT INTO operational_assignment_events(id,assignment_id,sequence,execution_generation,actor_principal_id,'
            'event_type,payload_json,created_at) SELECT ?,?,COALESCE(MAX(sequence),0)+1,?,?,?,?,? FROM operational_assignment_events '
            'WHERE assignment_id=?', (new_id(), identity, generation, parent, EVENT,
                                      json.dumps({'state': work['state'], 'dispatch_reason': work['dispatch_reason'], 'task_id': task}),
                                      now, identity))
        # An inbox list may show only the first 200 characters, so where the work is comes first.
        event = connection.execute('INSERT INTO inbox_events(project_id,source_type,source_id,event_type,summary,created_at) '
            'VALUES(?,?,?,?,?,?)', (work['project_id'], SOURCE, identity, EVENT,
                                    'Delegated work is yours now; no worker continues it. Its plan, checkpoint and next step are in a '
                                    f"comment on Task {task}: {work['objective'][:300]}", now)).lastrowid
        connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (taker, event))
    # The notice above is the one announcement; the rows the capture triggers wrote would announce every record again.
    connection.execute('DELETE FROM inbox_changes WHERE id>?', (captured,))
    return len(works)
