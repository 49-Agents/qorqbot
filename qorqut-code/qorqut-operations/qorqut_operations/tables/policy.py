"""What the host's shared services ask about Tables: a ``before_override`` policy rule and a hook for record effects."""

from __future__ import annotations

from qorqut_operations.contracts import PolicyDecision
from qorqut_operations.roles import ORDUBASHY_ROLE

GLOBAL_TABLE_OPERATIONS = frozenset({
    "tables_list", "tables_get", "tables_rows_list", "tables_history", "tables_create", "tables_update", "tables_rows_write",
    "tables_history_retry", "tables_archive", "crm_entries_list", "crm_entries_add", "crm_entries_update", "crm_entries_remove",
    "tables_thread_get", "tables_comment", "tables_follow"})
ARCHIVAL = "global_table_archive_owner_approval"


def global_tables(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """In Global only Ordubashy has defaults; what another role may do in projects does not count there. An agent never archives a
    Global Table without the owner."""
    archival, own = name == "tables_archive", overrides.get(name)
    if name not in GLOBAL_TABLE_OPERATIONS or scope != "global":
        if not archival:
            return None
        return resolve("tables_update") if own is None else PolicyDecision(own, "agent_override")
    granted = role_id == ORDUBASHY_ROLE
    if archival:
        grants = {own, overrides.get("tables_update")}
        if "deny" in grants:
            return PolicyDecision("deny", ARCHIVAL)
        if granted or grants & {"allow", "signoff"}:
            return PolicyDecision("signoff", ARCHIVAL)
    elif own is not None:
        return PolicyDecision(own, "agent_override")
    elif granted:
        return PolicyDecision("allow", "global_table_role")
    return PolicyDecision("deny", "global_table_grant_required")


def force_table_revision(plan, change):
    """A Table takes a new revision, and with it a version, also when only its rows or entries change."""
    return change.resource.resource_type == "data_tables" and any(
        other.resource.resource_type in ("data_rows", "crm_entries") and other.action != "policy_effect" for other in plan.changes)
