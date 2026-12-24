"""Create a registered agent from inside the application. There is no operation, no tool and no Signoff for it.

Three callers use it: the fresh-install bootstrap (Ordubashy and the Learning Applier), ``ensure_watcher`` (a fresh
install and the release adoption step of an upgrade) and ``prepare_learning_applier``. The owner never creates an agent
by tool; a session is started by its own path.

``ensure_agent`` is create-if-missing and is re-run by every caller, so an interrupted create is completed by the next
run. There is no ApplyReceipt: the principal and the profile row are inserted in one database transaction, then the
workspace's PLAN.md and its document record are completed if missing. A singleton role (Ordubashy, Learning Applier,
Watcher) is found by its role; a repeatable one (session) by its name.
"""

from __future__ import annotations

import hashlib
import json

from qorqut_operations.contracts import DomainError, new_id, plain, utc_now
from qorqut_operations.document_history.files import seed_document
from qorqut_operations.storage import safe_io

from qorqut.composition.locations import agent_workspace, document_root
from qorqut.management.identity import configured_ordubashy
from . import roles
from .global_scope import active_global
from .models import AgentProfile

PLAN_BYTES = b"# Plan\n\n## Goal\nUnknown: first working goal has not been recorded.\n\n## Now\nNo tasks selected yet.\n"
NAMESPACE = "ecosystem"


def default_runtime(role_id, uow) -> str:
    """Ordubashy defaults to Codex; the Watcher inherits the coordinator's saved runtime."""
    if role_id == roles.ORDUBASHY_ROLE:
        return "codex"
    manager = active_global(uow.connection, configured_ordubashy(uow))
    return (manager["runtime"] if role_id == roles.WATCHER_ROLE and manager
            else "claude-code")


def _existing(connection, role_id, name):
    """The active profile row this create is for: the role's holder (singleton) or the name's holder."""
    for row in connection.execute("SELECT * FROM agent_profiles WHERE status='active' ORDER BY agent_id"):
        if role_id not in roles.REPEATABLE_GLOBAL_ROLES and roles.profile_role(row) == role_id:
            return row
        if row["name"] == name:
            if roles.profile_role(row) != role_id:
                raise DomainError("duplicate_agent_name", "An active agent already uses this name")
            return row
    return None


def ensure_agent(runtime, *, name, display_name, role, scope, assignment_brief, plugins=(), agent_runtime=None,
                 tool_policy=None, presentation=None) -> str:
    """The agent id of the active holder, created first when there is none; its workspace files are completed either way."""
    role = plain(role)
    if role["id"] not in roles.SUPPORTED_GLOBAL_ROLES:
        raise DomainError("unsupported_role", "Only the supported global roles operate")
    resolver = runtime.resolver
    with runtime.database.transaction() as uow:
        row = _existing(uow.connection, role["id"], name)
        if row is not None:
            identity = row["agent_id"]
        else:
            identity = new_id()
            profile = AgentProfile.from_dict(
                {"schema_version": 2, "agent_id": identity, "profile_revision": 1, "name": name,
                 "display_name": display_name, "status": "active",
                 "runtime": agent_runtime or default_runtime(role["id"], uow), "role": role, "scope": plain(scope),
                 "assignment_brief": assignment_brief, "plugins": plain(list(plugins)),
                 "tool_policy": tool_policy or {"overrides": {}}, "presentation": dict(presentation or {}),
                 "created_at": utc_now()}, resolver.registry)
            resolver.packages_for_profile(profile, connection=uow.connection)
            uow.repository("principals").insert({"id": identity, "kind": "agent", "created_at": profile.data["created_at"],
                                                 "display_name": display_name, "active": True})
            uow.repository("agent_profiles").insert(
                {"agent_id": identity, "principal_id": identity, "name": name,
                 "workspace": str(agent_workspace(resolver.paths, identity)), "status": "active",
                 "profile_json": profile.to_dict(), "revision": profile.revision, "created_at": profile.data["created_at"]})
    _ensure_plan(runtime, identity)
    return identity


def _ensure_plan(runtime, identity) -> None:
    """PLAN.md and its document record, each created only if missing. The file is written first, so a record never
    points at nothing; a file without a record gets its record with the bytes that are there."""
    relative = f"agents/{identity}/PLAN.md"
    target = document_root(runtime.resolver.paths, None, relative) / relative
    content = safe_io.read_bytes(target) if safe_io.file_hash(target) is not None else None
    if content is None:
        content = PLAN_BYTES
        safe_io.parent(target, create=True)
        safe_io.atomic_write(target, content, expected_hash=None)
    with runtime.database.transaction() as uow:
        plans = uow.repository("documents", project_id=None)
        if any(row["path"] == relative for row in uow.connection.execute(
                "SELECT path FROM documents WHERE project_id IS NULL AND owning_agent_id=?", (identity,))):
            return
        row = plans.insert({"id": new_id(), "project_id": None, "namespace": NAMESPACE, "owning_agent_id": identity,
                            "kind": "plan", "path": relative, "content_hash": hashlib.sha256(content).hexdigest(),
                            "metadata_json": {"authored": True}})
        seed_document(uow.connection, row, content, author="system:agent_create", operation="agent_create")
