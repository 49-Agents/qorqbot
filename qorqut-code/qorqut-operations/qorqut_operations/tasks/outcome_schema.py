"""Acceptance storage and guards that also fence generic/old Task writers.

Task IDs are globally unique. Reads authorize the owning Task before looking up
these rows; a scope relocation cannot orphan evidence. Legacy Tasks stay unchanged.
"""
from qorqut_operations.storage.specs import TableSpec

# Shared by the prepared-write check and the SQLite backstop. A container may
# reopen only while a named, authenticated reopen in its subtree is being applied.
# Its own acceptance items are never rewritten to get past this guard.
STALE_TASK_REOPEN = """WITH RECURSIVE descendants(id) AS (
    SELECT {task_id} UNION SELECT t.id FROM tasks t JOIN descendants d ON t.parent_id=d.id)
    SELECT count(*) FROM task_outcomes o JOIN descendants d ON o.task_id=d.id
    LEFT JOIN task_outcome_evidence e ON e.id=o.evidence_id
    HAVING count(*)>0 AND max(CASE WHEN o.state='open' AND e.label='owner_reopened'
      AND e.outcome_id=o.id AND e.evidence_key=o.evidence_key AND e.outcome_revision=o.revision-1
      THEN 1 ELSE 0 END)=0"""

# Project archiving removes an entire subtree from active scope and its tasks
# from boards. Check the complete current subtree, not a staged cascade list.
PROJECT_UNRESOLVED_OUTCOMES = """WITH RECURSIVE project_tree(id) AS (
    SELECT {project_id} UNION SELECT p.id FROM projects p JOIN project_tree a ON p.parent_id=a.id)
    SELECT 1 FROM project_tree a JOIN tasks t ON t.project_id=a.id
    JOIN task_outcomes o ON o.task_id=t.id WHERE o.state NOT IN ('satisfied','waived') LIMIT 1"""

HIDDEN_OUTCOME_PROJECT = """WITH RECURSIVE project_ancestors(id,parent_id,archived_at) AS (
    SELECT p.id,p.parent_id,p.archived_at FROM projects p JOIN tasks t ON t.project_id=p.id WHERE t.id={task_id}
    UNION SELECT p.id,p.parent_id,p.archived_at FROM projects p JOIN project_ancestors a ON p.id=a.parent_id)
    SELECT 1 FROM project_ancestors WHERE archived_at IS NOT NULL"""

SCHEMA = (
    """CREATE TABLE task_outcomes (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    outcome_key TEXT NOT NULL,
    description TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    evidence_key TEXT NOT NULL,
    evidence_requirement TEXT NOT NULL,
    due TEXT,
    state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','blocked','satisfied','waived')),
    evidence_id TEXT,
    next_actor_id TEXT NOT NULL REFERENCES principals(id),
    next_check_at TEXT,
    check_attempts INTEGER NOT NULL DEFAULT 0 CHECK(check_attempts BETWEEN 0 AND 5),
    blocker TEXT,
    last_event_id INTEGER,
    revision INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL REFERENCES principals(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(task_id,outcome_key),
    CHECK(state IN ('satisfied','waived') OR next_check_at IS NOT NULL OR blocker IS NOT NULL)
    )""",
    "CREATE INDEX task_outcomes_check ON task_outcomes(next_check_at) WHERE state IN ('open','blocked')",
    """CREATE TABLE task_outcome_evidence (
    id TEXT PRIMARY KEY,
    outcome_id TEXT NOT NULL REFERENCES task_outcomes(id),
    outcome_revision INTEGER NOT NULL,
    evidence_key TEXT NOT NULL,
    label TEXT NOT NULL CHECK(label IN ('verified','owner_confirmed','worker_reported','unverified','owner_waived','owner_reopened')),
    reference TEXT NOT NULL CHECK(length(trim(reference))>0),
    recorded_by TEXT NOT NULL REFERENCES principals(id),
    created_at TEXT NOT NULL
    )""",
    "CREATE INDEX task_outcome_evidence_item ON task_outcome_evidence(outcome_id,created_at,id)",
    """CREATE TRIGGER task_outcome_evidence_immutable_update BEFORE UPDATE ON task_outcome_evidence
    BEGIN SELECT RAISE(ABORT,'Outcome evidence is immutable'); END""",
    """CREATE TRIGGER task_outcome_evidence_immutable_delete BEFORE DELETE ON task_outcome_evidence
    BEGIN SELECT RAISE(ABORT,'Outcome evidence is retained'); END""",
    """CREATE TRIGGER task_outcome_evidence_owner BEFORE INSERT ON task_outcome_evidence
    WHEN NEW.label IN ('owner_confirmed','owner_waived','owner_reopened') AND NOT EXISTS (
      SELECT 1 FROM installation i JOIN principals p ON p.id=i.owner_principal_id
      WHERE i.id='service' AND p.id=NEW.recorded_by AND p.kind='human' AND p.active=1)
    BEGIN SELECT RAISE(ABORT,'Outcome decision requires the authenticated owner'); END""",
    """CREATE TRIGGER task_outcomes_identity BEFORE UPDATE ON task_outcomes
    WHEN NEW.id IS NOT OLD.id OR NEW.task_id IS NOT OLD.task_id OR NEW.outcome_key IS NOT OLD.outcome_key
      OR NEW.description IS NOT OLD.description OR NEW.source_ref IS NOT OLD.source_ref
      OR NEW.evidence_key IS NOT OLD.evidence_key OR NEW.evidence_requirement IS NOT OLD.evidence_requirement
      OR NEW.due IS NOT OLD.due OR NEW.created_by IS NOT OLD.created_by OR NEW.created_at IS NOT OLD.created_at
    BEGIN SELECT RAISE(ABORT,'An acceptance item keeps its source, identity and evidence policy'); END""",
    """CREATE TRIGGER task_outcomes_keep BEFORE DELETE ON task_outcomes
    BEGIN SELECT RAISE(ABORT,'Required outcomes are retained; an owner may waive a named outcome'); END""",
    f"""CREATE TRIGGER task_outcomes_open_insert BEFORE INSERT ON task_outcomes
    WHEN NEW.state!='open' OR NEW.evidence_id IS NOT NULL OR EXISTS ({HIDDEN_OUTCOME_PROJECT.format(task_id='NEW.task_id')}) OR EXISTS (
      WITH RECURSIVE ancestors(id,parent_id,status,archived) AS (
        SELECT id,parent_id,status,archived FROM tasks WHERE id=NEW.task_id
        UNION SELECT t.id,t.parent_id,t.status,t.archived FROM tasks t JOIN ancestors a ON t.id=a.parent_id)
      SELECT 1 FROM ancestors WHERE status IN ('done','cancelled') OR archived=1)
    BEGIN SELECT RAISE(ABORT,'New outcomes belong to visible open work and start unverified'); END""",
    """CREATE TRIGGER task_outcomes_settle BEFORE UPDATE OF state,evidence_id ON task_outcomes
    WHEN (NEW.state IN ('satisfied','waived') AND (NEW.state IS NOT OLD.state OR NEW.evidence_id IS NOT OLD.evidence_id))
      AND NOT EXISTS (SELECT 1 FROM task_outcome_evidence e WHERE e.id=NEW.evidence_id AND e.outcome_id=OLD.id
        AND e.outcome_revision=OLD.revision AND e.evidence_key=OLD.evidence_key
        AND ((NEW.state='satisfied' AND e.label IN ('verified','owner_confirmed')) OR (NEW.state='waived' AND e.label='owner_waived')))
    BEGIN SELECT RAISE(ABORT,'Outcome closure needs matching proof or a linked owner waiver'); END""",
    """CREATE TRIGGER task_outcomes_reopen BEFORE UPDATE OF state ON task_outcomes
    WHEN OLD.state IN ('satisfied','waived') AND NEW.state IS NOT OLD.state AND NOT EXISTS (
      SELECT 1 FROM task_outcome_evidence e WHERE e.id=NEW.evidence_id AND e.outcome_id=OLD.id
        AND e.outcome_revision=OLD.revision AND e.evidence_key=OLD.evidence_key AND e.label='owner_reopened')
    BEGIN SELECT RAISE(ABORT,'Settled outcomes require new authenticated owner direction to reopen'); END""",
    f"""CREATE TRIGGER task_outcomes_archived_project_reopen BEFORE UPDATE OF state ON task_outcomes
    WHEN OLD.state IN ('satisfied','waived') AND NEW.state NOT IN ('satisfied','waived')
      AND EXISTS ({HIDDEN_OUTCOME_PROJECT.format(task_id='NEW.task_id')})
    BEGIN SELECT RAISE(ABORT,'Restore the archived project before reopening a named outcome'); END""",
    f"""CREATE TRIGGER projects_required_outcomes_archive BEFORE UPDATE OF archived_at ON projects
    WHEN OLD.archived_at IS NULL AND NEW.archived_at IS NOT NULL
      AND EXISTS ({PROJECT_UNRESOLVED_OUTCOMES.format(project_id='OLD.id')})
    BEGIN SELECT RAISE(ABORT,'The project subtree has unresolved required outcomes'); END""",
    """CREATE TRIGGER tasks_required_outcomes_update BEFORE UPDATE ON tasks
    WHEN (NEW.status IN ('done','cancelled') OR NEW.archived=1 OR NEW.parent_id IS NOT OLD.parent_id
      OR coalesce(json_extract(NEW.fields_json,'$."$task".task_type'),'task') IS NOT coalesce(json_extract(OLD.fields_json,'$."$task".task_type'),'task')
      OR json_extract(NEW.fields_json,'$."$task".record_type') IS NOT json_extract(OLD.fields_json,'$."$task".record_type'))
      AND EXISTS (WITH RECURSIVE descendants(id) AS (
        SELECT OLD.id UNION SELECT t.id FROM tasks t JOIN descendants d ON t.parent_id=d.id)
        SELECT 1 FROM task_outcomes o JOIN descendants d ON o.task_id=d.id WHERE o.state NOT IN ('satisfied','waived'))
    BEGIN SELECT RAISE(ABORT,'Required outcomes remain unresolved; record proof or an owner waiver first'); END""",
    """CREATE TRIGGER tasks_required_outcomes_delete BEFORE DELETE ON tasks
    WHEN EXISTS (WITH RECURSIVE descendants(id) AS (SELECT OLD.id UNION SELECT t.id FROM tasks t JOIN descendants d ON t.parent_id=d.id)
      SELECT 1 FROM task_outcomes o JOIN descendants d ON o.task_id=d.id)
    BEGIN SELECT RAISE(ABORT,'A Task with acceptance items is retained'); END""",
    f"""CREATE TRIGGER tasks_settled_outcomes_reopen BEFORE UPDATE OF status ON tasks
    WHEN OLD.status IN ('done','cancelled') AND NEW.status NOT IN ('done','cancelled')
      AND EXISTS ({STALE_TASK_REOPEN.format(task_id='OLD.id')})
    BEGIN SELECT RAISE(ABORT,'Reopen a named outcome with new owner direction, not a stale Task summary'); END""",
)
TABLES = {
    'task_outcomes': TableSpec(('id',)),
    'task_outcome_evidence': TableSpec(('id',), mutable=False, revision_column=None),
}
