import logging
import time
from uuid import UUID

from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import current_global_row
from qorqut_operations.roles import LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from qorqut.agents.roles import SESSION_ROLE, is_watcher
from qorqut.management.identity import is_active_installation_owner
from . import timing
from .service import savepoint

LOG = logging.getLogger(__name__)
TABLE = "browser_cleanup_enrollments"
BATCH = 10
SECONDS = 0.25
LEGACY_TITLE = "Daily browser tab cleanup for all agents"
TEXT = ("Daily browser cleanup: close only your completed-work tabs; keep owner/pinned/active/unsaved/uncertain tabs. "
        "Use authorized controls; skip stopped/busy browsers. Save safe URLs, log results, dismiss this occurrence. Honor opt-outs.")
COORDINATOR_TEXT = ("Daily browser cleanup: close only your completed-work tabs; keep owner/pinned/active/unsaved/uncertain tabs; "
                    "skip stopped/busy browsers. Then do the daily reconcile of open work and daily report (core rules), "
                    "then dismiss. Honor opt-outs.")
SCHEMA = (
    """CREATE TABLE browser_cleanup_enrollments (
        agent_id TEXT PRIMARY KEY REFERENCES agent_profiles(agent_id),
        reminder_id TEXT NOT NULL UNIQUE REFERENCES reminders(id),
        created_at TEXT NOT NULL
    )""",
    """CREATE TRIGGER browser_cleanup_enrollments_no_update BEFORE UPDATE ON browser_cleanup_enrollments
    BEGIN SELECT RAISE(ABORT,'Default reminder enrollment is retained'); END""",
    """CREATE TRIGGER browser_cleanup_enrollments_no_delete BEFORE DELETE ON browser_cleanup_enrollments
    BEGIN SELECT RAISE(ABORT,'Default reminder enrollment is retained'); END""",
)


def storage_contribution():
    return StorageContribution("host-browser-cleanup-defaults",
                               {TABLE: TableSpec(("agent_id",), None, mutable=False, revision_column=None)},
                               {TABLE: frozenset({"agent_id", "reminder_id", "created_at"})}, SCHEMA)


class BrowserCleanupDefaults:
    def __init__(self, reminders):
        self.reminders = reminders
        self.after = ""  # cursor over agent ids, so a failing registration cannot starve the later ones

    def reconcile(self, uow):
        uow.require_write()
        started = time.monotonic()
        installation = uow.repository("installation").get("service")
        owner = installation and installation["owner_principal_id"]
        if not owner or not is_active_installation_owner(uow, owner, "human"):
            return 0
        rows = uow.connection.execute(
            "SELECT a.agent_id, a.status, a.profile_json, p.kind, p.active "
            "FROM agent_profiles a JOIN principals p ON p.id=a.agent_id "
            "LEFT JOIN browser_cleanup_enrollments e ON e.agent_id=a.agent_id "
            "WHERE e.agent_id IS NULL AND a.status='active' "
            "AND p.kind='agent' AND p.active=1 AND a.agent_id>? ORDER BY a.agent_id LIMIT ?",
            (self.after, BATCH)).fetchall()
        enrolled = 0
        for row in rows:
            if time.monotonic() - started >= SECONDS:
                break
            agent = self.after = row["agent_id"]
            profile = current_global_row(row)
            if profile is None:
                continue
            role = (profile.get("role") or {}).get("id")
            # These have no daily browser work, and the Watcher refuses reminders.
            if role == LEARNING_APPLIER_ROLE or is_watcher(uow.connection, agent) or role == SESSION_ROLE:
                continue
            try:
                with savepoint(uow, "browser_cleanup_default"):
                    self.enroll(uow, installation, agent, coordinator=role == ORDUBASHY_ROLE)
                enrolled += 1
            except DomainError as error:
                if error.code in {"authority_invalid", "maintenance"}:
                    raise
                LOG.warning("Browser cleanup enrollment deferred for %s: %s", agent, error.code)
            except Exception:
                LOG.exception("Browser cleanup enrollment deferred for %s", agent)
        if not rows or (self.after == rows[-1]["agent_id"] and len(rows) < BATCH):
            self.after = ""
        return enrolled

    def enroll(self, uow, installation, agent_id, *, coordinator=False):
        service = self.reminders
        owner = installation["owner_principal_id"]
        ctx = service.app.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow)
        # A series the owner set up earlier is adopted as it is, cancelled or snoozed ones included.
        existing = uow.connection.execute(
            "SELECT r.id FROM reminders r JOIN tasks t "
            "ON t.id=json_extract(r.linked_item_json,'$.id') AND t.project_id IS NULL "
            "WHERE r.project_id IS NULL AND r.recipient_id=? AND r.creator_id=? "
            "AND json_extract(r.linked_item_json,'$.type')='task' "
            "AND json_extract(r.linked_item_json,'$.project_id') IS NULL "
            "AND t.title=? AND t.created_by=? AND r.text LIKE 'Daily browser cleanup:%' "
            "ORDER BY r.created_at,r.id LIMIT 2", (agent_id, owner, LEGACY_TITLE, owner)).fetchall()
        if len(existing) > 1:
            raise DomainError("ambiguous_cleanup_reminder", "Resolve duplicate browser cleanup reminders before enrollment")
        now = service.clock()
        if existing:
            identity = existing[0]["id"]
        else:
            payload = {"recipient_id": agent_id, "text": COORDINATOR_TEXT if coordinator else TEXT}
            # A stable per-agent minute spreads the load and keeps a true 24 hour interval.
            when = {"kind": "cron", "cron": f"{UUID(agent_id).int % 60} 4 * * *", "timezone": "UTC"}
            tasks = uow.connection.execute(
                "SELECT id FROM tasks WHERE project_id IS NULL AND title=? AND created_by=? "
                "AND archived=0 AND status NOT IN ('done','cancelled') ORDER BY created_at,id LIMIT 2",
                (LEGACY_TITLE, owner)).fetchall()
            if len(tasks) == 1:
                link = {"type": "task", "id": tasks[0]["id"], "project_id": None}
                peer = service.principal_context(uow, agent_id)
                if (peer is not None and service.read_link(ctx, link, uow) is not None
                        and service.read_link(peer, link, uow) is not None):
                    payload["linked_item"] = link
            identity = service.create(uow, ctx, payload, when)
        uow.connection.execute("INSERT INTO browser_cleanup_enrollments(agent_id,reminder_id,created_at) VALUES(?,?,?)",
                               (agent_id, identity, timing.stamp(now)))
