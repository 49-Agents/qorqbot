from __future__ import annotations

from qorqut_operations.contracts import PolicyDecision
from qorqut_operations.history_exports import (PRIVATE_EXCLUDED, SEPARATE_HISTORY, TECHNICAL_EXCLUDED, HistoryContribution,
                                               Integer, TableClassification, TableExport, Text)

from . import action_digest, filing, graph_edits, queue, usage
from .filing import operations as filing_operations, source_operations
from .graph_edits import personal_edit
from .questions import operations as question_operations
from .reading import operations as reading_operations


def storage_contributions():
    """In dependency order."""
    return tuple(owner.storage_contribution() for owner in (queue, filing, graph_edits, usage, action_digest))


CONTEXT_ENTRIES = (*queue.QUEUE_ENTRIES, *reading_operations.ENTRIES, *source_operations.ENTRIES, *question_operations.ENTRIES,
                   *filing_operations.ENTRIES)
PERSONAL_EDIT = personal_edit.NAME
SHARED_CONTEXT_READS = frozenset(reading_operations.AGENT_READS)
CONTEXT_QUESTION_OPERATIONS = frozenset({question_operations.READ, question_operations.EDIT})


def _follows_context_edit(name, defaults, overrides, reason, permitted, scope, resolve):
    """``permitted`` is whether the caller's role may hold ``name`` at all; an explicit deny of ``name`` wins too."""
    if not permitted:
        return PolicyDecision("deny", f"{reason}_role")
    if "deny" in (overrides.get(name), defaults.get(name)):
        return PolicyDecision("deny", f"{reason}_denied")
    allowed = resolve("context_edit", scope=scope).mode == "allow"
    return PolicyDecision("allow" if allowed else "deny", "context_edit_authority")


def question_rule(name, defaults, overrides, registry, *, role_id, scope, resolve, learning_applier_role):
    """``None``, here and in the rules below, leaves the operation to the host's other rules."""
    if name in CONTEXT_QUESTION_OPERATIONS:
        return _follows_context_edit(name, defaults, overrides, "context_questions", role_id == learning_applier_role,
                                     scope, resolve)


def personal_rule(name, defaults, overrides, registry, *, role_id, scope, resolve, coordinator_role):
    if name == PERSONAL_EDIT:
        return _follows_context_edit(name, defaults, overrides, "personal_record", role_id == coordinator_role, scope,
                                     resolve)


def shared_read_decision(name):
    return PolicyDecision("allow", "core_default") if name in SHARED_CONTEXT_READS else None


_INTEGERS = {"sequence", "attempt", "revision", "source_revision", "retracts_revision", "program_version"}
_NULLABLE = {"project_id", "retracts_revision", "initiated_by", "context_event_id", "published_commit", "resolved_at",
             "item_id"}


def _export(table, columns, key=("id",), nullable=_NULLABLE):
    return TableExport(table, {name: (Integer if name in _INTEGERS else Text)(nullable=name in nullable)
                               for name in columns.split()}, key)


# The names and texts below are part of exported data.
FILING_HISTORY = HistoryContribution("host.context_filing", exports=(
    _export("context_source_versions", "id project_id source_kind source_id source_revision operation source_path "
            "source_digest retracts_revision created_by created_at"),
    _export("context_source_bindings", "source_kind source_key project_id bound_by_input bound_at",
            ("source_kind", "source_key")),
    _export("context_filings", "id project_id source_version_id request_id job_id program_id program_version "
            "definition_digest worker_id initiated_by input_id created_at"),
    _export("context_completions", "id project_id filing_id job_id input_id source_version_id outcome context_event_id "
            "published_commit outcome_digest state revision created_at resolved_at"),
    _export("context_inputs", "sequence id project_id input_kind item_id revision operation submitted_by created_at state "
            "context_event_id attempt", ("sequence",), _NULLABLE | {"revision"})))


def _classified(kind, tables, reason, *canonical):
    return tuple(TableClassification(table, kind, reason, *canonical) for table in tables)


PRIVATE_CLASSIFICATIONS = _classified(
    PRIVATE_EXCLUDED, ("context_graph_edits", "context_input_attempts", "context_input_controls"),
    "Raw evidence, application payloads and learning work packages can contain private source data.")
SEPARATE_HISTORY_CLASSIFICATIONS = _classified(
    SEPARATE_HISTORY, ("context_usage_calls", "context_usage_sync"),
    "Model usage is preserved in its bounded usage ledger and complete Context recovery.", "context-usage-ledger")
TECHNICAL_CLASSIFICATIONS = (
    TableClassification(action_digest.BACKLOG, TECHNICAL_EXCLUDED, "Scheduling machinery of the daily Action digest: which "
                        "Action revisions it has still to read; the Actions and their revisions are exported separately."),
    TableClassification(action_digest.DIGESTS, TECHNICAL_EXCLUDED, "Scheduling machinery of the daily Action digest: its "
                        "cursor and the queue input of each part; the inputs are in the Context queue."))
