"""Proposals and requests for the owner: what an agent may read of them, and the owner's decision, which is bound to the exact content
that was shown."""

from __future__ import annotations

from dataclasses import replace
from functools import wraps
import json
from threading import Event, RLock

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.engine import ApprovalBinding
from qorqut_operations.application.plans import held_until
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import (DomainError, InvocationContext, InvocationOptions, OperationResult, Principal,
                                         canonical_hash, new_id, plain, utc_now)
from qorqut_operations.errors import NotInEffect, require
from qorqut_operations.global_agents import is_coordinator, watched_coordinator
from qorqut_operations.near_spelling import HELP
from qorqut_operations.project_lifecycle import is_archived_project, is_installation_owner, owner_may_act
from qorqut_operations.records.locate import marks, namespace
from qorqut_operations.records.public_ids import public_for
from qorqut_operations.records.receipt_ids import shown_receipt_id
from qorqut_operations.storage.assembly import AssemblyError, StorageContribution
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.storage.receipts import ApplyReceipts, IdempotencyReceipts, stored_plan
from qorqut_operations.storage.repositories import UNSET, decode_row
from qorqut_operations.storage.specs import TableSpec
from ..inbox.intake_ledger import SCHEMA as LEDGER_SCHEMA, TABLES as LEDGER_TABLES
from . import questions
from .about import AboutTasks
from .applying import CONFLICTS, NO_EXECUTOR, ApprovedWork, file_changes
from .dependencies import note_write
from .drafts import SCHEMA as DRAFT_SCHEMA, DraftReviews, is_draft, validate_values
from .inputs import ACKNOWLEDGE_SQL, InputRequests, acknowledges, browser_action, validate_response
from .listing import STATES, Condition, list_pending, list_signoffs, make_cursor, read_cursor
from .lookup import LOCATED, SignoffLookup
from .notes import SignoffNotes, note_required
from .notifications import SignoffNotifications
from .ports import ABSENT, PLATFORM_UNAVAILABLE, SignoffPorts, checked_narrowing
from .prefix import SIGNOFF_ID, complete_signoff_id
from .rejection import Rejection
from .reports import ReportTasks
from .sources import BRIEF_SUBMIT, COMMON, SCOPE, SignoffSources, in_scope
from .submissions import SCHEMA as SUBMISSION_SCHEMA, TABLES as SUBMISSION_TABLES, Submissions
from .task_followups import SCHEMA as FOLLOWUP_SCHEMA, TABLES as FOLLOWUP_TABLES, SubmissionTaskFollowups
from .task_wakes import TaskWakes

CATEGORIES = ("internal_change", "platform_action", "input_request")
# With every character as an escaped surrogate pair, a page of a brief still fits into one tool result.
BRIEF_PAGE_CHARACTERS = 2000
SEARCH_WINDOW = 20_000
# With one of these a waiting card can never be approved again as it is. Other refusals can pass by themselves.
OUTDATED = frozenset({"revision_conflict", "forbidden", "policy_denied", "inactive_agent", "invalid_principal", "invalid_plan",
                      "validation_error"})
ENDED = {"completed", "failed", "canceled", "reconciliation_required"}
UUID_SCHEMA = {"type": "string", "pattern": "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"}
# The columns that a card shows as they are.
SHOWN = ("id", "review_project_id", "proposal_revision", "payload_hash", "status_revision", "state", "operation_name", "operation_version",
         "proposer_principal_id", "proposer_agent_id", "initiated_by_principal_id", "created_at", "updated_at", "updated_sequence",
         "supersedes_id", "superseded_by_id", "category", "request_key")

SIGNOFF_ENTRIES = (
    *(CatalogEntry(name, False, "read") for name in ("signoffs_list", "signoffs_get", "signoffs_notes_list")),
    *(CatalogEntry("signoffs_" + name, False, "records") for name in (
        "comment", "reject", "input_create", "input_cancel", "attention_set", "input_answer_delegated", "source_link", "source_unlink",
        "submission_claim", "submission_resolve", "submission_handle", "submission_block", "submission_track")),
    *(CatalogEntry(name, False, "records", frozenset({"dashboard", "worker"}), True) for name in ("signoffs_review", "signoffs_retry_apply")))
SIGNOFF_REQUIRED_TABLES = frozenset({"inbox_changes"})


def storage_contribution() -> StorageContribution:
    """The tables beside those of the core schema."""
    drafts = {"signoff_draft_revisions": TableSpec(("signoff_id", "revision"), mutable=False, revision_column=None)}
    return StorageContribution("signoffs", {**drafts, **SUBMISSION_TABLES, **FOLLOWUP_TABLES, **LEDGER_TABLES},
                               schema=DRAFT_SCHEMA + SUBMISSION_SCHEMA + FOLLOWUP_SCHEMA + LEDGER_SCHEMA,
                               required_tables=SIGNOFF_REQUIRED_TABLES)


def _answered(method):
    """Has an owner's call answer a refusal with a failed result."""
    @wraps(method)
    def call(self, context, *args, **kwargs):
        try:
            return method(self, context, *args, **kwargs)
        except DomainError as exc:
            return OperationResult.failure(exc, request_id=context.request_id)
    return call


def _require_binding(message, proposal_revision, expected_status_revision, idempotency_key, valid=True):
    InvocationOptions(expected_revision=expected_status_revision, idempotency_key=idempotency_key)
    require(idempotency_key and type(proposal_revision) is int and proposal_revision >= 1 and valid, message)


class _Receipt:
    """The saved answer to one call of the owner. ``covered`` is what makes another call with the same key the same call."""

    def __init__(self, uow, context, operation, idempotency_key, covered):
        self.receipts = IdempotencyReceipts(uow)
        self.key = context.principal_id, namespace(context.project_id), operation, idempotency_key, canonical_hash(covered)

    def saved(self):
        return self.receipts.lookup(*self.key)

    def save(self, result):
        self.receipts.save(*self.key, result)
        return result


def _ended_text(row, job, state):
    title = ((row.get("preview_json") or {}).get("title") or row.get("operation_name") or "approved action").strip()
    error = job.get("error_json") if isinstance(job.get("error_json"), dict) else {}
    message = (error.get("message") or error.get("code") or "").strip()
    why = f": {message}" if message else ""
    if state == "reconciliation_required":
        return f"It is not confirmed whether the approved {title} was carried out{why}. It is not repeated by itself."
    return f"The approved {title} {'was cancelled' if state == 'canceled' else 'failed'}{why or '.'}"


class SignoffService(ApprovedWork):
    """The host binds the ``Application`` once, since each needs the other. ``start`` runs the worker."""

    def __init__(self, database, ports: SignoffPorts, *, locks: LockPaths, file_applier=None, clock=utc_now, id_factory=new_id):
        if not isinstance(ports, SignoffPorts):
            raise AssemblyError("The Signoff service needs a SignoffPorts assembled by trusted code")
        if not isinstance(locks, LockPaths):
            raise AssemblyError("The Signoff service needs explicit LockPaths for its application claims")
        self.database, self.ports, self.locks, self.file_applier = database, ports, locks, file_applier
        self.clock, self.id_factory = clock, id_factory
        self._app = self._thread = self.last_worker_error = None
        self._wake, self._stop, self._run_lock = Event(), Event(), RLock()
        self._next_notification_tick = self._next_file_recovery_tick = 0
        self.lookup, self.notifications, self.notes = SignoffLookup(self), SignoffNotifications(self), SignoffNotes(self)
        self.inputs, self.sources, self.reports = InputRequests(self), SignoffSources(self), ReportTasks(self)
        self.about, self.drafts, self.rejection = AboutTasks(self), DraftReviews(self), Rejection(self)
        self.submissions = Submissions(self)
        self.submission_tasks, self.task_wakes = SubmissionTaskFollowups(self), TaskWakes(self)

    @property
    def app(self):
        if self._app is None:
            raise AssemblyError("The Signoff service is not bound to an application")
        return self._app

    def bind(self, application):
        if self._app is not None:
            raise AssemblyError("The Signoff service is already bound to an application")
        if application.database is not self.database or application.signoffs is not self:
            raise AssemblyError("The application must use this database and name this service as its Signoff stager")
        self._app = application
        return self

    def descriptors(self):
        """Without those whose optional domain is absent."""
        selection, texts = {"review_project_id": UUID_SCHEMA, **SCOPE}, {"type": "string", "minLength": 1}
        read = {**COMMON, "effect_kind": "read"}
        return (
            OperationDescriptor("signoffs_get", {"type": "object", "required": ["signoff_id"], "properties": {
                **selection, "signoff_id": SIGNOFF_ID, "submission_id": UUID_SCHEMA,
                "brief_cursor": {**texts, "maxLength": 512, "description": (
                    "If a saved brief was cut, discard the partial text and pass 'start' with the same Signoff ID. Append "
                    "brief_page.brief_text in offset order. Pass brief_page.next_cursor as brief_cursor until it is null.")},
                "draft_history_before": {"type": "integer", "minimum": 1, "maximum": 2 ** 63 - 1}}},
                **read, read=self._get_operation, locate_scope=self.lookup, complete_references=complete_signoff_id("signoffs_get"),
                description=f"{instruction_text('service-read-a-proposal-and-owner-feedback-in-the')} {LOCATED}"),
            OperationDescriptor("signoffs_list", {"type": "object", "properties": {
                **selection, "responded": {"type": "boolean"}, "include_managed": {"type": "boolean"}, "category": {"enum": [*CATEGORIES]},
                "execution_states": {
                    "type": "array", "items": {"enum": [*self.ports.execution.execution_states]}, "uniqueItems": True, "description": (
                        "What came of an approved action. One that failed or is not confirmed (reconciliation_required) is found with "
                        "this, not with states.")},
                "states": {"type": "array", "items": {"enum": [*STATES]}, "uniqueItems": True},
                "proposer_principal_id": UUID_SCHEMA, "initiated_by_principal_id": UUID_SCHEMA,
                "operation_name": {**texts, "maxLength": 200}, "target": {**texts, "maxLength": 2000}, "query": {**texts, "maxLength": 2000},
                "order": {"enum": ["updated_desc"]}, "search_cursor": {**texts, "maxLength": 4096},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "cursor": {"type": "string", "maxLength": 4096},
                "updated_after": {"oneOf": [{"const": 0}, {"type": "string", "maxLength": 4096}]}}},
                **read, read=self._list_operation, description=(
                    instruction_text("service-list-visible-proposals-in-the-selected-project-or") +
                    " To find what was sent to someone, use operation_name and target (or query) with order: updated_desc; updated_after "
                    "is an oldest-first sync cursor. Query searches preview text; target matches recipient fields and expected resource "
                    "IDs exactly, so give a name as query. Pass search_cursor to search further back. " + HELP)),
            self.submission_tasks.descriptor(), *(descriptor for part in (
                self.submissions, self.notes, self.inputs, self.sources, self.rejection) for descriptor in part.descriptors()))

    def contribution(self) -> CatalogContribution:
        return CatalogContribution("signoffs", SIGNOFF_ENTRIES, self.descriptors())

    # Who may read and decide

    def _context(self, context, uow, *, owner=False):
        """The current authority of a reader of the selected review scope, or with ``owner`` of who decides there."""
        context = self.app.current_context(context, uow)
        project, person = context.project_id, context.principal_kind == "human"
        if project is not None:
            require(project in context.allowed_project_ids, "Select an authorized review project", "forbidden")
            require(not (owner or person) or person and owner_may_act(uow.connection, context.principal_id, project),
                    "This decision requires the current project owner", "forbidden")
        elif person:
            require(is_installation_owner(uow.connection, context.principal_id), "Global review requires the installation owner", "forbidden")
        else:
            require(not owner and context.global_capabilities, "Global review is outside the principal's scope", "forbidden")
        require(not owner or context.source in ("dashboard", "worker"), "Owner decisions are unavailable through agent MCP", "forbidden")
        return context

    def _private_reader(self, context, uow):
        """Whose capabilities and briefs decide what the caller reads: for the Watcher those of the coordinator. It gets nothing else of
        the coordinator, and nothing to write."""
        coordinator = watched_coordinator(uow.connection, context.principal_id) if context.principal_kind == "agent" else None
        if not coordinator:
            return context
        held = self.app.policy.context_for(coordinator, project_id=None, review_project_id=None, uow=uow)
        return replace(context, principal=held.principal, global_capabilities=held.global_capabilities)

    def _visibility(self, context, uow):
        """The Signoffs ``s`` that the caller may read, as SQL and its parameters."""
        reader, project = self._private_reader(context, uow), context.project_id
        # Of no project, IN (NULL) and its negation are both unknown: a record of a project then hides no Global card.
        projects, granted = sorted(context.allowed_project_ids) or [None], sorted(reader.global_capabilities)
        asked = ("SELECT 1 FROM json_each(s.policy_binding_json,'$.operations') p "
                 "WHERE json_extract(p.value,'$.binding.global_capability') IS NOT NULL")
        if project is None:
            scope = ("(s.review_scope_kind='global' AND s.review_project_id IS NULL OR s.review_scope_kind='project' "
                     f"AND s.review_project_id IN {marks(projects)})")
        else:
            scope = "(s.review_scope_kind='project' AND s.review_project_id IS ?)"
        clause = (f"{scope} AND (json_extract(s.affected_scope_json,'$.kind')='project' OR json_extract(s.affected_scope_json,'$.kind')="
                  f"'global' AND EXISTS ({asked}) AND NOT EXISTS ({asked} AND json_extract(p.value,'$.binding.global_capability') "
                  f"NOT IN {marks(granted)})) AND NOT EXISTS (SELECT 1 FROM json_each(s.expected_targets_json) t "
                  "WHERE json_extract(t.value,'$.resource.project_id') IS NOT NULL "
                  f"AND json_extract(t.value,'$.resource.project_id') NOT IN {marks(projects)})")
        params = [*(projects if project is None else [project]), *granted, *projects]
        # An old private brief is only for the owner and for the coordinator that wrote it.
        if is_coordinator(uow.connection, reader.principal_id):
            clause += " AND (s.operation_name<>? OR s.proposer_principal_id=?)"
            params += BRIEF_SUBMIT, reader.principal_id
        elif context.principal_kind != "human" or not is_installation_owner(uow.connection, context.principal_id):
            clause += " AND s.operation_name<>?"
            params.append(BRIEF_SUBMIT)
        for more, values in (*([self.ports.email.visibility(context, uow)] if self.ports.email is not ABSENT else []),
                             *([checked_narrowing(*self.ports.narrowing.narrow(reader, uow))] if self.ports.narrowing is not ABSENT else [])):
            clause += more
            params += values
        return clause, params

    def _row(self, context, signoff_id, uow):
        where, values = self._visibility(context, uow)
        row = uow.connection.execute(f"SELECT s.* FROM signoffs s WHERE {where} AND s.id=?", [*values, signoff_id]).fetchone()
        require(row, "Proposal does not exist in this review scope", "not_found")
        return decode_row(row)

    # Reading

    @staticmethod
    def _waits(row):
        return row["state"] == "pending" and not row["superseded_by_id"]

    def _sources(self, identities, uow):
        """By Signoff, the records it was opened from. Their table belongs to the domain of the port."""
        found = {}
        if identities and self.ports.sources is not ABSENT:
            for signoff_id, *source in uow.connection.execute(
                    "SELECT signoff_id, source_type, source_id, source_project_id FROM signoff_source_links "
                    f"WHERE signoff_id IN {marks(identities)} ORDER BY created_at, id", [*identities]):
                found.setdefault(signoff_id, []).append(dict(zip(("type", "id", "project_id"), source)))
        return found

    def _dto(self, row, uow, *, detail=True, draft_history_before=None, ctx=None):
        """The card for the reader ``ctx``, who may see it. Only the Task of a report depends on who reads."""
        def read(statement, *values):
            return uow.connection.execute(statement, values).fetchone()

        def name_of(principal_id):
            found = read("SELECT display_name FROM principals WHERE id=?", principal_id)
            return found and found[0]

        identity, ports, preview, project_id = row["id"], self.ports, row["preview_json"], row["review_project_id"]
        form, decision, waiting = preview.get("input"), row["decision_json"], self._waits(row)
        kind, historical, to_read = (decision or {}).get("kind"), row["legacy_evidence_json"] is not None, acknowledges(form)
        if decision and decision.get("message_id"):
            if note := read("SELECT body FROM signoff_notes WHERE id=?", decision["message_id"]):
                decision = {**decision, "notes" if kind == "respond" else "feedback": note[0]}
        attention = read("SELECT * FROM signoff_attention WHERE signoff_id=?", identity)
        attention = dict(attention) if attention else {"notify": False, "urgent": False, "blocking": False}
        if attention.get("priority_updated_by"):
            attention["priority_updated_by_name"] = name_of(attention["priority_updated_by"])
        mail = row["category"] == "input_request" and ports.email is not ABSENT
        decided = {"approve": "approved", "reject": "rejected"}
        decided["respond"] = "acknowledged" if to_read else decided.get((decision or {}).get("draft_answer"), "answered")
        value = {
            **{name: row[name] for name in SHOWN}, "title": preview["title"], "input": form, "attention": attention, "decision": decision,
            "decision_state": decided.get(kind, "unknown" if historical else "pending"), "actionable": waiting,
            "execution_state": ports.execution.execution_state(row, uow),
            "rejection_requires_message": note_required(self.app, uow, row),
            "note_count": read("SELECT count(*) FROM signoff_notes WHERE signoff_id=?", identity)[0],
            "email_context": ports.email.email_context(row, uow) if mail else None,
            "review_scope": {"kind": "project", "project_id": project_id} if project_id else {"kind": "global"},
            "affected_scope": row["affected_scope_json"],
            "legacy_review_routing": (row["review_scope_kind"], row["affected_scope_json"].get("kind")) == ("project", "global"),
            "proposer_display_name": name_of(row["proposer_principal_id"]) or "",
            "initiated_by_display_name": name_of(row["initiated_by_principal_id"]), "job_id": row["policy_binding_json"].get("job_id")}
        if form:
            value["input_kind"] = form.get("kind")
        if to_read:
            value["report_task"] = self.reports.view(ctx, row, uow)
        if detail and waiting and browser_action(form) and ports.tabs is not ABSENT:
            value["tab"] = plain(ports.tabs.view(form["tab"], uow))
        if row["category"] == "platform_action":
            if ports.platform is ABSENT:
                # The card stays readable without the domain that made it, but nothing can be done with it.
                value |= {"actionable": False, "platform": {"available": False, "execution": {"historical": True}}}
            else:
                value["platform"] = ports.platform.view(row, uow)
        if detail and waiting and not historical and (fields := self._editable(row["operation_name"])) is not None:
            value["editable_fields"] = fields
        if detail or row["execution_json"]:
            value["execution"] = row["execution_json"]
        if (held := self.held_job(row, uow)) is not None:
            value["held_until"] = held["next_retry_at"]
        if detail:
            value |= {"preview": preview, "expected_targets": row["expected_targets_json"], "applied_at": row["applied_at"],
                      "apply_result": row["apply_result_json"], "error": row["error_json"]}
            if is_draft(row):
                value |= {"draft_review": self.drafts.current(row, uow),
                          "draft_history": self.drafts.history(row, uow, before=draft_history_before)}
        outcome = getattr(ports.execution, "outcome", None)
        if callable(outcome) and (found := outcome(row, uow, detail=detail)) is not None:
            value["outcome"] = plain(found)
        return value

    def _editable(self, operation_name):
        """What the owner may change in a waiting proposal, or None when nothing rebuilds it."""
        try:
            descriptor = self.app.registry.get(operation_name)
        except DomainError:
            return None
        return [*descriptor.editable_fields, *(["not_before"] if descriptor.sends else [])] if descriptor.revise else None

    def _reader(self, context, arguments, uow):
        context = self._context(in_scope(context, arguments), uow)
        require(arguments.get("review_project_id", context.project_id) == context.project_id,
                "Review selector differs from the selected project", "forbidden")
        return context

    def _get_operation(self, context, arguments, options, uow):
        context = self._reader(context, arguments, uow)
        row = self._row(context, arguments["signoff_id"], uow)
        if "brief_cursor" in arguments:
            require(not {"submission_id", "draft_history_before"} & arguments.keys(),
                    "Read a brief separately from submissions or draft history")
            return {"brief_page": self._brief_page(context, row, arguments["brief_cursor"])}
        card = self._dto(row, uow, draft_history_before=arguments.get("draft_history_before"), ctx=context)
        if (receipt_id := shown_receipt_id(uow.connection, self.app.registry, row["id"])) is not None:
            card["receipt_id"] = receipt_id
        if submission_id := arguments.get("submission_id"):
            return {"signoff": card, "submission": self.submissions.view(row, uow, submission_id)}
        return {"signoff": card}

    def _brief_page(self, context, row, cursor):
        require((row["operation_name"], row["category"]) == (BRIEF_SUBMIT, "input_request"), "Use the Signoff ID of the submitted brief")
        body, offset, size = row["preview_json"]["input"]["explanation"], 0, BRIEF_PAGE_CHARACTERS
        # Not bound to the state, since an answer leaves the text as it is.
        binding = canonical_hash([context.principal_id, row["review_project_id"], row["id"], body])
        if cursor != "start":
            offset = read_cursor(cursor, "brief", binding)
            require(type(offset) is int and 0 < offset < len(body) and offset % size == 0
                    and cursor == make_cursor("brief", binding, offset), "Invalid brief cursor position")
        following = offset + size
        return {"signoff_id": row["id"], "operation_name": row["operation_name"], "state": row["state"], "offset": offset,
                "total_characters": len(body), "brief_text": body[offset:following],
                "next_cursor": make_cursor("brief", binding, following) if following < len(body) else None}

    def _list_operation(self, context, arguments, options, uow):
        return list_signoffs(self, self._reader(context, arguments, uow), arguments, uow, SEARCH_WINDOW)

    def pending_index(self, context, proposer, uow):
        """``list_pending`` for this caller. The caller of this method has authorized the list."""
        return list_pending(self, self._context(context, uow), proposer, uow)

    def recent_outcomes(self, context, uow, *, since, limit, until=None):
        """The newest decided cards by their last change, from ``since`` and before ``until``."""
        return self._recent(context, uow, "updated_at", since, until, limit, "s.state IN ('approved','applied','rejected','answered','failed')")

    def recent_proposals(self, context, uow, *, since, limit, until=None):
        """The same for all cards by their creation."""
        return self._recent(context, uow, "created_at", since, until, limit)

    def _recent(self, context, uow, column, since, until, limit, condition="1"):
        context = self._context(context, uow)
        cards = Condition(uow, *self._visibility(context, uow))
        cards.also(f"{condition} AND s.{column}>=?", since)
        if until is not None:
            cards.also(f"s.{column}<?", until)
        rows = cards.select("s.*", f"ORDER BY s.{column} DESC, s.id DESC LIMIT ?", limit).fetchall()
        return {"count": cards.select("COUNT(*)").fetchone()[0],
                "items": [self._dto(decode_row(row), uow, detail=False, ctx=context) for row in rows]}

    def latest_acknowledge(self, context, uow):
        """The newest report to read, in any state, or None."""
        context = self._context(context, uow)
        cards = Condition(uow, *self._visibility(context, uow))
        row = cards.select("s.*", f"AND {ACKNOWLEDGE_SQL} ORDER BY s.created_at DESC, s.id DESC LIMIT 1").fetchone()
        return row and self._dto(decode_row(row), uow, detail=False, ctx=context)

    def get(self, context, signoff_id, **arguments):
        selection = {} if context.project_id else {"scope": "global"}
        return self.app.invoke(context, "signoffs_get", {**arguments, "signoff_id": signoff_id, **selection})

    def list(self, context, **arguments):
        selection = {} if context.project_id else {"scope": "global"}
        return self.app.invoke(context, "signoffs_list", {**selection, **arguments})

    # Changing a card

    def _update(self, row, changes, uow):
        updated = uow.repository("signoffs", project_id=row["review_project_id"]).update(
            row["id"], {**changes, "updated_sequence": uow.next_sequence("signoffs")}, expected_revision=row["status_revision"])
        if row["category"] == "platform_action":
            self.ports.require("platform", PLATFORM_UNAVAILABLE).transition(row, updated, uow)
        if self.ports.focus is not ABSENT:
            self.ports.focus.release_signoff(row, updated, uow)
        note_write(uow, "signoff", row["id"], row, updated)
        return updated

    def held_job(self, row, uow):
        """The job of an approved card that still waits for its time to send, or None."""
        started = (row["apply_result_json"] or {}).get("data") or {}
        if row["state"] != "applied" or not started.get("job_id"):
            return None
        return decode_row(uow.connection.execute("SELECT * FROM jobs WHERE id=? AND state='queued' AND attempts=0 AND next_retry_at>?",
                                                 (started["job_id"], self.clock())).fetchone())

    def _change_job(self, job, changes, uow):
        return uow.repository("jobs", project_id=job["project_id"]).update(job["id"], changes, expected_revision=job["revision"])

    def cancel_held(self, row, job, reason, uow):
        error = DomainError("cancelled", "it had not gone out yet" + (f"; {reason}" if reason else ""))
        self.finish_job(self._change_job(job, {"state": "cancelled", "error_json": error.to_dict()}, uow), uow)

    @_answered
    def change_held(self, context, signoff_id, *, cancel):
        """The owner cancels what waits for its time to send, or sends it now."""
        with self.database.transaction(operation="signoffs_held_change") as uow:
            context, row = self._decided_by(context, signoff_id, uow)
            job = self.held_job(row, uow)
            require(job is not None, "This is not waiting for its send time any more", "invalid_transition")
            if cancel:
                self.cancel_held(row, job, None, uow)
            else:
                self._change_job(job, {"next_retry_at": None}, uow)
                self.notes.append(context, row, "Chose to send it now.", uow)
            return self._decision_result(context, self._row(context, signoff_id, uow), uow)

    def finish_job(self, job, uow):
        """Records how a background job ended on the card that started it."""
        failed = job["state"] in ("failed", "cancelled")
        if not failed and job["state"] != "succeeded":
            return
        error = job.get("error_json") if failed and isinstance(job.get("error_json"), dict) else {}
        kept = {name: error[name] for name in ("code", "message", "retryable") if name in error}
        for row in uow.connection.execute("SELECT * FROM signoffs WHERE category='internal_change' AND state='applied' "
                                          "AND json_extract(apply_result_json,'$.data.job_id')=? ORDER BY created_at, id", (job["id"],)).fetchall():
            row = decode_row(row)
            told = dict(row["execution_json"] or {})
            if told.get("job_id") == job["id"] and told.get("state") in ENDED:
                continue
            told.pop("error", None)
            told |= {"state": self.ports.execution.job_state(job), "job_id": job["id"], "finished_at": job["updated_at"],
                     **({"error": kept} if kept else {})}
            row = self._update(row, {"execution_json": told}, uow)
            if failed:
                self._tell_failure(row, job, told["state"], uow)

    def _tell_failure(self, row, job, state, uow):
        """One note of the system on the card, by the principal of the job."""
        author = job["principal_id"]
        if uow.connection.execute("SELECT 1 FROM signoff_notes n JOIN principals p ON p.id=n.created_by "
                                  "WHERE n.signoff_id=? AND n.created_by=? AND p.kind='system' LIMIT 1", (row["id"], author)).fetchone():
            return
        found = uow.connection.execute("SELECT kind FROM principals WHERE id=?", (author,)).fetchone()
        context = InvocationContext(Principal(author, found[0] if found else "system"), source="worker")
        self.notes.append(context, row, _ended_text(row, job, state), uow)

    # Proposing

    def stage(self, context, descriptor, plan, options, uow):
        """Stores a prepared plan as a card and returns the ``signoff_required`` result."""
        uow.require_write()
        project_id, platform = plan.review_project_id, self.ports.platform
        placed = plan.review_scope == {"kind": "global"} if project_id is None else project_id in context.allowed_project_ids
        require(placed and (plan.principal_id, plan.proposer_agent_id, plan.initiated_by_principal_id)
                == (context.principal_id, context.agent_id, context.initiated_by_principal_id),
                "Prepared proposal identity or review scope is invalid", "forbidden")
        require(descriptor.supports_signoff, "Operation cannot support exact-change review", "invalid_policy")
        title = plan.preview.get("title")
        require(isinstance(title, str) and title.strip(), "A proposal requires its prepared preview", "invalid_plan")
        old = self._replaceable(context, descriptor, project_id, options, uow) if options.supersedes_signoff_id else None
        category = descriptor.signoff_category
        if platform is not ABSENT and platform.is_email_submission(plan):
            category = "platform_action"
            descriptor = replace(descriptor, signoff_category=category)
        on_platform, given = category == "platform_action", {}
        if on_platform:
            given = self.ports.require("platform", PLATFORM_UNAVAILABLE).staging_values(context, plan, old, uow)
        plan = self.app.authority.stamp_proposal(context, descriptor, plan, uow)
        # Some principals propose as themselves without a registration as an agent.
        registered = uow.connection.execute("SELECT 1 FROM agent_profiles WHERE agent_id=?", (context.agent_id,)).fetchone()
        row = uow.repository("signoffs", project_id=project_id).insert({
            "id": given.get("id") or self.id_factory(), "category": category, "execution_job_id": given.get("execution_job_id"),
            "review_scope_kind": "project" if project_id else "global", "proposer_principal_id": context.principal_id,
            "proposer_agent_id": context.agent_id if registered else None, "initiated_by_principal_id": context.initiated_by_principal_id,
            "operation_name": plan.operation_name, "operation_version": plan.operation_version,
            "proposal_revision": old["proposal_revision"] + 1 if old else 1, "payload_hash": plan.payload_hash, "change_set": plan.canonical,
            **{f"{name}_json": plain(getattr(plan, name)) for name in ("preview", "expected_targets", "policy_binding", "affected_scope")},
            "state": "pending", "updated_sequence": uow.next_sequence("signoffs"), "supersedes_id": old and old["id"],
            "created_at": self.clock(), "updated_at": self.clock()})
        if descriptor.name == "project_archive":
            self.inputs.attention(row["id"], {"notify": True, "urgent": True, "blocking": False,
                                              "reason": "Project archival requires the owner’s decision", "deadline": None}, uow, actor_id=context.principal_id)
        if on_platform:
            platform.staged(context, row, plan, old, uow)
        if old:
            self._update(old, {"superseded_by_id": row["id"], **({"state": "conflicted", "error_json": {
                "code": "superseded", "message": "A replacement proposal is available", "retryable": False}} if old["state"] == "pending" else {})}, uow)
        shown = ("id", "state", "proposal_revision", "status_revision", "payload_hash", "review_project_id")
        return OperationResult(context.request_id, "signoff_required", signoff={
            **{name: row[name] for name in shown}, "review_scope": plan.review_scope, "category": row["category"]})

    def _replaceable(self, context, descriptor, project_id, options, uow):
        """The earlier card that a new proposal takes the place of."""
        old, platform = uow.repository("signoffs", project_id=project_id).get(options.supersedes_signoff_id, required=True), self.ports.platform
        require((old["proposer_principal_id"], old["operation_name"]) == (context.principal_id, descriptor.name),
                "Only the original proposer can replace this operation", "forbidden")
        ended = old["state"] in ("pending", "rejected", "conflicted") or platform is not ABSENT and platform.replaceable_after_cancel(old, uow)
        require(ended and old["status_revision"] == options.expected_superseded_status_revision and not old["superseded_by_id"],
                "Proposal is no longer eligible for replacement", "stale_signoff")
        require(not uow.connection.execute("SELECT 1 FROM resource_claims c JOIN apply_receipts r ON r.id=c.apply_id "
                                           "WHERE r.signoff_id=? LIMIT 1", (old["id"],)).fetchone(),
                "Resolve the previous application's resource claims first", "apply_incomplete")
        return old

    def _proposer_context(self, plan, uow):
        loader = getattr(self.app.policy, "context_for", None)
        require(loader is not None, "Prepared execution requires a current principal resolver", "operation_unavailable")
        kind, _, project_id = plan.target_namespace.partition(":")
        return loader(plan.principal_id, project_id=project_id if kind == "project" else None, review_project_id=plan.review_project_id,
                      initiated_by_principal_id=plan.initiated_by_principal_id, job_id=plan.policy_binding.get("job_id"), uow=uow)

    def _validate(self, row, uow, *, approved=False):
        """The proposer's current context and the stored plan, which could be applied now."""
        plan = stored_plan(row)
        context = self._proposer_context(plan, uow)
        require((row["decision_json"] or {}).get("authority") is None,
                "The standing authority this proposal was approved under no longer exists", "forbidden")
        self.app.validate_prepared(context, plan, uow, approval=ApprovalBinding(row["id"], plan.payload_hash) if approved else None,
                                   receipt_id=row["id"] if approved else None, allow_unverified_files=approved, require_approval=approved)
        if not approved:
            self._check_files(plan)
        return context, plan

    def _check_files(self, plan):
        files = file_changes(plan)
        require(not files or self.file_applier is not None, NO_EXECUTOR, "operation_unavailable")
        for change in files:
            require(self.file_applier.observed_hash(change) == change.values["before_hash"], "Managed file changed since preparation",
                    "revision_conflict")

    # Cards that wait for a decision that can do nothing any more

    @staticmethod
    def _waiting(uow, condition="1", *values):
        return [decode_row(row) for row in uow.connection.execute(
            "SELECT s.* FROM signoffs s WHERE s.state='pending' AND s.category='internal_change' AND s.superseded_by_id IS NULL "
            f"AND s.legacy_evidence_json IS NULL AND ({condition}) ORDER BY s.created_at, s.id", values)]

    def _outdated(self, row, uow):
        """Why the card can never be approved as it is, or None. The project of an archived one may come back."""
        try:
            plan = stored_plan(row)
            named = {plan.review_project_id, *(target.resource.project_id for target in plan.expected_targets)}
            if any(is_archived_project(uow.connection, project_id) for project_id in named):
                return None
            error = self.app.refusal(self._proposer_context(plan, uow), plan, uow)
            if error is None:
                self._check_files(plan)
                return None
        except DomainError as exc:
            error = exc
        return error if error.code in OUTDATED and not isinstance(error, NotInEffect) else None

    def _void(self, rows, uow):
        """``(row, refusal)`` of each of these waiting cards that is outdated, now voided."""
        voided = [(row, error) for row in rows if (error := self._outdated(row, uow)) is not None]
        for row, error in voided:
            self._update(row, {"state": "conflicted", "error_json": error.to_dict()}, uow)
        return voided

    def void_outdated_by(self, plan, uow):
        """Voids the waiting cards that this plan, just applied, outdated: those that name a record it wrote or whose proposer's profile it
        changed. Returns a sentence about each for the answer of the call."""
        written = {change.resource for change in plan.changes if change.action not in ("insert", "policy_effect")}
        records, told = json.dumps(sorted([item.resource_type, item.resource_id] for item in written)), []
        for project_id in sorted({None, *(item.project_id for item in written)}, key=lambda value: value or "") if written else ():
            for row, error in self._void(self._waiting(
                    uow, "s.review_scope_kind=? AND s.review_project_id IS ? AND EXISTS (SELECT 1 FROM json_each(?) w "
                    "WHERE json_extract(w.value,'$[0]')='agent_profiles' AND json_extract(w.value,'$[1]')=s.proposer_agent_id "
                    "OR EXISTS (SELECT 1 FROM json_each(s.expected_targets_json) t "
                    "WHERE json_extract(t.value,'$.resource.resource_type')=json_extract(w.value,'$[0]') "
                    "AND json_extract(t.value,'$.resource.resource_id')=json_extract(w.value,'$[1]')))",
                    "project" if project_id else "global", project_id, records), uow):
                told.append(f"This outdated the waiting approval card {public_for(uow.connection, row['id'], 'signoff')} "
                            f"\"{row['preview_json'].get('title')}\": {error.message}. Raise it again if it is still wanted.")
        return tuple(told)

    def void_outdated(self):
        """Voids the waiting cards that a release or a change of the rules outdated, each in a transaction of its own."""
        with self.database.read() as uow:
            found = [row["id"] for row in self._waiting(uow) if self._outdated(row, uow) is not None]
        for signoff_id in found:
            with self.database.transaction(operation="signoffs.void_outdated") as uow:
                self._void(self._waiting(uow, "s.id=?", signoff_id), uow)

    # The owner's decisions

    def _decided_by(self, context, signoff_id, uow):
        context = self._context(context, uow, owner=True)
        self.app.ensure_writes_open(uow)
        return context, self._row(context, signoff_id, uow)

    def _decision_result(self, context, row, uow, *, replayed=False):
        return OperationResult(context.request_id, "accepted" if row["state"] == "approved" else "ok",
                               data={"signoff": self._dto(row, uow, ctx=context), "replayed": replayed})

    def _same_submission(self, decision, submitted, uow):
        kept = uow.connection.execute("SELECT payload_json FROM signoff_submissions WHERE id=?", (decision["submission_id"],)).fetchone()
        same = self.submissions.input_key
        return kept is not None and same(json.loads(kept[0])) == same(submitted)

    def _replay(self, context, saved, submitted, uow):
        """A saved answer, for the same input. The input hash alone does not tell different spellings of an answer apart."""
        data = plain(saved.data)
        fields = data if isinstance(data, dict) else (saved.error or {}).get("details") or {}
        decision = (fields.get("signoff") or {}).get("decision") or {}
        require(submitted is None or not decision.get("submission_id") or self._same_submission(decision, submitted, uow),
                "Idempotency key was already used for different submitted content", "idempotency_conflict")
        return replace(saved, request_id=context.request_id, data={**data, "replayed": True} if isinstance(data, dict) else data)

    def _stale(self, context, row, uow, message, cause=None):
        return DomainError("stale_signoff", message, details={"signoff": self._dto(row, uow, ctx=context), **({"cause": cause} if cause else {})})

    @staticmethod
    def _binding_matches(row, proposal_revision, payload_hash):
        return (row["proposal_revision"], row["payload_hash"]) == (proposal_revision, payload_hash)

    def _still(self, row, proposal_revision, payload_hash, expected_status_revision):
        """Whether the card waits as it was shown to the owner."""
        return (self._waits(row) and row["status_revision"] == expected_status_revision
                and self._binding_matches(row, proposal_revision, payload_hash))

    @staticmethod
    def decision_text(decision, uow):
        """What the owner wrote with the decision. Older ones hold it themselves."""
        if not decision.get("message_id"):
            return decision.get("feedback")
        note = uow.connection.execute("SELECT body FROM signoff_notes WHERE id=?", (decision["message_id"],)).fetchone()
        return note and note[0]

    @_answered
    def amend(self, context, signoff_id, *, changes, proposal_revision, payload_hash, expected_status_revision, idempotency_key):
        """The owner's own wording of a waiting proposal, as a new card that takes its place. The operation rebuilds the plan with the
        authority of the proposer, and the owner still has to approve it."""
        _require_binding("Editing requires the current proposal binding and changed fields", proposal_revision, expected_status_revision,
                         idempotency_key, isinstance(changes, dict))
        with self.database.transaction() as uow:
            context, row = self._decided_by(context, signoff_id, uow)
            receipt = _Receipt(uow, context, "signoffs_amend", idempotency_key, {
                "id": signoff_id, "changes": changes, "proposal_revision": proposal_revision, "payload_hash": payload_hash,
                "expected_status_revision": expected_status_revision})
            if saved := receipt.saved():
                return self._decision_result(context, self._row(context, saved.data["signoff"]["id"], uow), uow, replayed=True)
            if row["legacy_evidence_json"] is not None or not self._still(row, proposal_revision, payload_hash, expected_status_revision):
                raise self._stale(context, row, uow, "This proposal changed; reload it before editing")
            descriptor = self.app.registry.get(row["operation_name"])
            edits = {name: value for name, value in changes.items() if name != "not_before" or not descriptor.sends}
            require(descriptor.revise and changes and edits.keys() <= {*descriptor.editable_fields}, "These proposal fields cannot be edited")
            proposer, original = self._validate(row, uow)
            plan = descriptor.revise(proposer, original, edits, uow) if edits else original
            if descriptor.sends:
                when = changes.get("not_before", original.preview.get("not_before"))
                plan = held_until(plan, InvocationOptions(not_before=when).not_before)
            require((plan.operation_name, plan.principal_id, plan.target_namespace)
                    == (original.operation_name, original.principal_id, original.target_namespace),
                    "Amended proposal changed its operation or owner", "invalid_plan")
            card, first = plain(plan.preview), plain(original.preview)
            # An edit changes the wording, not why it is proposed or what came before.
            card |= {name: card.get(name) or first[name] for name in ("rationale", "facts") if first.get(name)}
            card["owner_edit"] = {"by": context.principal_id, "at": self.clock(), "previous_id": row["id"]}
            plan = self.app._bound(proposer, replace(plan, preview=card), self.app.current_decisions(proposer, plan, uow),
                                   original.review_project_id)
            self.app.validate_prepared(proposer, plan, uow, require_approval=False)
            staged = self.stage(proposer, descriptor, plan, InvocationOptions(
                supersedes_signoff_id=row["id"], expected_superseded_status_revision=row["status_revision"]), uow)
            revised, note = self._row(context, staged.signoff["id"], uow), card.get("amend_note")
            self.about.carry(context, row["id"], revised["id"], uow)
            if not isinstance(note, str) or not note.strip():
                note = f"{'Edited the proposed message' if edits else 'Changed when it is sent'}. Approval is still required."
            self.notes.append(context, revised, note, uow)
            return receipt.save(self._decision_result(context, revised, uow))

    def review(self, context, signoff_id, *, decision, proposal_revision, payload_hash, expected_status_revision, idempotency_key,
               feedback=None):
        return self._decide(context, signoff_id, decision, feedback, proposal_revision, payload_hash, expected_status_revision, idempotency_key)

    def retry(self, context, signoff_id, *, proposal_revision, payload_hash, expected_status_revision, idempotency_key):
        return self._decide(context, signoff_id, "retry", None, proposal_revision, payload_hash, expected_status_revision, idempotency_key)

    @_answered
    def _decide(self, context, signoff_id, decision, feedback, proposal_revision, payload_hash, expected_status_revision, idempotency_key):
        require(decision in ("approve", "reject", "retry"), "Unknown owner decision")
        _require_binding("Decision requires its current binding and an idempotency key", proposal_revision, expected_status_revision,
                         idempotency_key)
        require(feedback is None or isinstance(feedback, str) and len(feedback) <= 8000, "Feedback must contain at most 8000 characters")
        retrying, submitted = decision == "retry", {"decision": decision, "feedback": feedback}
        said = feedback if feedback and feedback.strip() else None
        with self.database.transaction() as uow:
            context, row = self._decided_by(context, signoff_id, uow)
            require(row["legacy_evidence_json"] is None, "Migrated history cannot be approved or retried", "historical_record")
            receipt = _Receipt(uow, context, "signoffs_retry_apply" if retrying else "signoffs_review", idempotency_key, {
                "id": signoff_id, "decision": decision, "proposal_revision": proposal_revision, "payload_hash": payload_hash,
                "expected_status_revision": expected_status_revision, "feedback": said})
            if saved := receipt.saved():
                return self._replay(context, saved, None if retrying else submitted, uow)
            previous, error = row["decision_json"], row["error_json"] or {}

            def stale(message):
                return self._stale(context, row, uow, message)

            if not self._binding_matches(row, proposal_revision, payload_hash):
                raise stale("Prepared proposal binding changed")
            require(row["category"] != "input_request", "Input requests must be answered, not approved or rejected", "invalid_transition")
            if previous and not retrying:
                same = (self._same_submission(previous, submitted, uow) if previous.get("submission_id")
                        else self.decision_text(previous, uow) == said)
                if previous["kind"] != decision or not same:
                    raise stale("This proposal already has a different owner decision")
                result = self._decision_result(context, row, uow, replayed=True)
            else:
                # A card that was voided as outdated still takes the decision, so that the owner's words are kept. Nothing is applied.
                voided = not retrying and row["state"] == "conflicted" and error.get("code") in OUTDATED
                if not voided and (row["state"], row["status_revision"]) != ("failed" if retrying else "pending", expected_status_revision):
                    raise stale("Proposal state changed; read its current outcome")
                if retrying and not (previous and previous["kind"] == "approve" and error.get("retryable")):
                    raise stale("This application cannot be safely retried")
                if decision == "reject":
                    message_id = self.notes.decision_message(context, row, said, uow, rejecting=True)
                    result = self._decision_result(context, self._update(row, {
                        "state": "rejected", "decision_json": self._record_decision(context, row, submitted, message_id, uow),
                        "error_json": None}, uow), uow)
                else:
                    result = self._approve(context, row, submitted, said, uow, retrying=retrying, voided=voided)
            receipt.save(result)
        self._wake.set()
        return result

    def _record_decision(self, context, row, submitted, message_id, uow, **more):
        """The decision as the card keeps it, with the owner's input beside it; ``more`` is for ``resolve_submission``."""
        kept = self.submissions.capture(context, row, submitted, {
            "kind": submitted["decision"], "by": context.principal_id, "at": self.clock(), "message_id": message_id}, uow, kind="decision")
        return self.app.authority.resolve_submission(context, row, kept, uow, **more)

    def _approve(self, context, row, submitted, said, uow, *, retrying, voided):
        """Hands the plan to the worker if it could still be applied. Otherwise the card is in conflict, and the owner learns why."""
        try:
            if voided:
                raise DomainError(row["error_json"]["code"], row["error_json"]["message"])
            if retrying:
                plan = stored_plan(row)
                self._validate_retry(row, plan, uow)
            else:
                proposer, plan = self._validate(row, uow)
        except DomainError as exc:
            if retrying or exc.code not in CONFLICTS:
                raise
            cause = exc.to_dict()
            row = self._update(row, {"state": "conflicted", "error_json": cause, "decision_json": self._record_decision(
                context, row, submitted, None, uow, plan_conflicted=True)}, uow)
            return OperationResult.failure(
                self._stale(context, row, uow, "Prepared targets or authority changed: " + exc.message, cause), request_id=context.request_id)
        decision = row["decision_json"]
        if not retrying:
            message_id = self.notes.decision_message(context, row, said, uow)
            decision = self._record_decision(context, row, submitted, message_id, uow, executor=proposer)
        resolution, changes = decision.get("authority_resolution") or {}, {"state": "approved", "error_json": None}
        if resolution.get("state") == "held":
            changes = {"state": "conflicted", "error_json": {"code": "authority_held", "message": resolution["reason"], "retryable": False}}
        else:
            ApplyReceipts(uow).create(plan, receipt_id=row["id"], signoff_id=row["id"])
        return self._decision_result(context, self._update(row, {**changes, "decision_json": decision}, uow), uow)

    @_answered
    def save_draft(self, context, signoff_id, *, values, proposal_revision, payload_hash, expected_status_revision, idempotency_key):
        """Keeps a version of a draft. It answers nothing."""
        _require_binding("Saving requires the current binding and an idempotency key", proposal_revision, expected_status_revision, idempotency_key)
        with self.database.transaction() as uow:
            context, row = self._decided_by(context, signoff_id, uow)
            values = validate_values(row, values)
            receipt = _Receipt(uow, context, "signoffs_draft_save", idempotency_key, {
                "id": signoff_id, "values": values, "proposal_revision": proposal_revision, "payload_hash": payload_hash,
                "revision": expected_status_revision})
            if receipt.saved():
                return self._decision_result(context, row, uow, replayed=True)
            require(row["legacy_evidence_json"] is None, "Only draft reviews can save draft versions", "invalid_transition")
            if not self._still(row, proposal_revision, payload_hash, expected_status_revision):
                raise self._stale(context, row, uow, "This draft review changed. Your text is kept; reload before saving.")
            before = self.drafts.current(row, uow)["revision"]
            if self.drafts.save(context, row, values, uow)["revision"] != before:
                row = self._update(row, {}, uow)
            return receipt.save(self._decision_result(context, row, uow))

    @_answered
    def respond(self, context, signoff_id, *, proposal_revision, payload_hash, expected_status_revision, idempotency_key, notes=UNSET,
                selected_choices=UNSET, draft_values=UNSET, draft_answer=UNSET, answers=UNSET, talk_first=UNSET):
        """The owner's answer to a request. ``talk_first`` sends it back with nothing filled in, to talk about it; a draft is
        approved or rejected (``draft_answer``), and either keeps the fields as the owner edited them."""
        given = {name: value for name, value in (
            ("notes", notes), ("selected_choices", selected_choices), ("draft_values", draft_values),
            ("draft_answer", draft_answer), ("answers", answers), ("talk_first", talk_first)) if value is not UNSET}
        submitted = plain(given)
        _require_binding("Response requires the current binding and an idempotency key", proposal_revision, expected_status_revision, idempotency_key)
        with self.database.transaction() as uow:
            context, row = self._decided_by(context, signoff_id, uow)
            covered, pairs, text, selected, draft = self._read_answer(row, given)
            receipt = _Receipt(uow, context, "signoffs_respond", idempotency_key, {
                "id": signoff_id, "proposal_revision": proposal_revision, "payload_hash": payload_hash,
                "revision": expected_status_revision, **covered})
            if saved := receipt.saved():
                return self._replay(context, saved, submitted, uow)
            if not self._still(row, proposal_revision, payload_hash, expected_status_revision):
                raise self._stale(context, row, uow, "This input request has changed or already received a response")

            def say(message):
                return self.notes.decision_message(context, row, message, uow)

            decision = {"kind": "respond", "by": context.principal_id, "at": self.clock()}
            if pairs is not None:
                decision |= {"schema_version": 2, "answers": [{**answer, "message_id": say(message)} for answer, message in pairs]}
                if text.strip():
                    decision["message_id"] = say(text)
            else:
                decision |= {"message_id": say(text), "selected_choices": selected}
            if draft is not None:
                decision |= {"draft_answer": covered["draft_answer"], "draft_values": draft,
                             "draft_revision": self.drafts.save(context, row, draft, uow)["revision"]}
            if talk_first is True:
                decision["talk_first"] = True
            row = self._update(row, {"state": "answered", "decision_json": self.submissions.capture(context, row, submitted, decision, uow)}, uow)
            return receipt.save(self._decision_result(context, row, uow))

    def _read_answer(self, row, given):
        """What the arguments of ``respond`` say, checked: what of them the input hash covers, for a questionnaire its
        ``[(answer, message)]``, the notes, the choices, and the fields of a draft."""
        talk_first = given.get("talk_first", False)
        require(type(talk_first) is bool, "Talk first must be a boolean")
        only_questions = "Talk first is only for question cards"
        if row["category"] != "input_request":
            require(not talk_first, only_questions)
            raise DomainError("invalid_transition", "Use approve or reject for a prepared action")
        form, text, selected, draft, answers = row["preview_json"]["input"], given.get("notes", ""), [], None, None
        grouped = questions.is_questionnaire(form)
        if talk_first:
            require(grouped or "schema_version" not in form and form.get("kind") in ("question", "request"), only_questions)
            require(isinstance(text, str) and not text.strip() and "draft_values" not in given
                    and given.get("selected_choices", []) == given.get("answers", []) == [], "Talk first sends the card with nothing filled in")
            text, covered = "", {"talk_first": True}
            if grouped:
                answers = [{"question_id": question["id"], "selected_choices": [], "notes": "", "status": "not_now"} for question in form["questions"]]
        elif grouped:
            require(not {"selected_choices", "draft_values"} & given.keys(),
                    "Question answers cannot be mixed with single-question or draft-review fields")
            require(isinstance(text, str) and len(text) <= 8000, "Notes must contain at most 8000 characters")
            answers = questions.validate_answers(form, given.get("answers"))
            covered = {"answers": answers, **({"notes": text} if text.strip() else {})}
        else:
            require("answers" not in given, "Answers require a version-2 question form")
            chosen, draft = given.get("selected_choices"), given.get("draft_values")
            answer = given.get("draft_answer")
            require(answer in ("approve", "reject") if is_draft(row) else "draft_answer" not in given,
                    "A draft review, and only that, is answered with draft_answer approve or reject")
            # A rejected draft may leave open what an approved one must have.
            text, selected = validate_response({**form, "selection_required": False} if answer == "reject" else form,
                                               text, [] if chosen is None else chosen)
            covered = {"notes": text, "selected": selected}
            if is_draft(row):
                require(draft is not None, "Answering a draft requires its complete edited fields")
                draft = validate_values(row, draft, final=answer == "approve")
                covered |= {"draft_values": draft, "draft_answer": answer}
            require(draft is None or is_draft(row), "Draft values are only accepted for draft reviews")
        if answers is None:
            return covered, None, text, selected, draft
        messages = questions.answer_messages(form, answers)
        for message in messages:
            self.notes.validate(message)
        return covered, [*zip(answers, messages)], text, selected, draft
