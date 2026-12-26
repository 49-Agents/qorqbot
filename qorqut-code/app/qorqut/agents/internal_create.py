from __future__ import annotations

import hashlib

from qorqut_operations.contracts import DomainError, new_id, plain, utc_now
from qorqut_operations.document_history.files import seed_document
from qorqut_operations.storage import safe_io

from qorqut.composition.locations import agent_workspace, document_root
from qorqut.management.identity import configured_ordubashy
from . import roles
from .global_scope import active_global
from .models import AgentProfile

PLAN_BYTES = b"# Plan\n\n## Goal\nUnknown: first working goal has not been recorded.\n\n## Now\nNo tasks selected yet.\n"


def _default_runtime(role_id, uow) -> str:
    if role_id == roles.ORDUBASHY_ROLE:
        return "codex"
    coordinator = active_global(uow.connection, configured_ordubashy(uow))
    return coordinator["runtime"] if coordinator and role_id == roles.WATCHER_ROLE else "claude-code"


def _existing(connection, role_id, name):
    """The active holder of a singleton role, or the active agent of that name."""
    for row in connection.execute("SELECT * FROM agent_profiles WHERE status='active' ORDER BY agent_id"):
        same_role = roles.profile_role(row) == role_id
        if same_role and (row["name"] == name or role_id not in roles.REPEATABLE_GLOBAL_ROLES):
            return row["agent_id"]
        if row["name"] == name:
            raise DomainError("duplicate_agent_name", "An active agent already uses this name")
    return None


def ensure_agent(runtime, *, name, display_name, role, scope, assignment_brief, plugins=(), agent_runtime=None) -> str:
    """The id of the active agent, created when there is none; each call completes missing workspace files, so an
    interrupted creation is finished by the next one."""
    role = plain(role)
    if role["id"] not in roles.SUPPORTED_GLOBAL_ROLES:
        raise DomainError("unsupported_role", "Only the supported global roles operate")
    resolver = runtime.resolver
    with runtime.database.transaction() as uow:
        identity = _existing(uow.connection, role["id"], name)
        if identity is None:
            identity, created_at = new_id(), utc_now()
            profile = AgentProfile.from_dict({
                "schema_version": 2, "agent_id": identity, "profile_revision": 1, "name": name,
                "display_name": display_name, "status": "active",
                "runtime": agent_runtime or _default_runtime(role["id"], uow), "role": role, "scope": plain(scope),
                "assignment_brief": assignment_brief, "plugins": plain(list(plugins)),
                "tool_policy": {"overrides": {}}, "presentation": {}, "created_at": created_at}, resolver.registry)
            resolver.packages_for_profile(profile, connection=uow.connection)
            uow.repository("principals").insert({"id": identity, "kind": "agent", "display_name": display_name,
                                                 "active": True, "created_at": created_at})
            uow.repository("agent_profiles").insert({
                "agent_id": identity, "principal_id": identity, "name": name, "status": "active",
                "workspace": str(agent_workspace(resolver.paths, identity)), "profile_json": profile.to_dict(),
                "revision": profile.revision, "created_at": created_at})
    _ensure_plan(runtime, identity)
    return identity


def _ensure_plan(runtime, identity) -> None:
    """The file comes first, so that its record never points at nothing."""
    path = f"agents/{identity}/PLAN.md"
    target = document_root(runtime.resolver.paths, None, path) / path
    if safe_io.file_hash(target) is not None:
        content = safe_io.read_bytes(target)
    else:
        content = PLAN_BYTES
        safe_io.parent(target, create=True)
        safe_io.atomic_write(target, content, expected_hash=None)
    with runtime.database.transaction() as uow:
        if uow.connection.execute("SELECT 1 FROM documents WHERE project_id IS NULL AND owning_agent_id=? AND path=?",
                                  (identity, path)).fetchone():
            return
        row = uow.repository("documents", project_id=None).insert({
            "id": new_id(), "project_id": None, "namespace": "ecosystem", "owning_agent_id": identity, "kind": "plan",
            "path": path, "content_hash": hashlib.sha256(content).hexdigest(), "metadata_json": {"authored": True}})
        seed_document(uow.connection, row, content, author="system:agent_create", operation="agent_create")
