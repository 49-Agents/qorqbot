from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from urllib.parse import unquote

from qorqut_operations.application.plans import IDENTITY, schema, timestamp
from qorqut_operations.contracts import DomainError
from qorqut_operations.inbox.related import subscribers as related_subscribers
from qorqut_operations.signoffs.task_links import linked_task
from qorqut_operations.tasks import TaskPorts

from qorqut.agents import attention
from qorqut.agents.contact import owner_directed_target
from qorqut.agents.roles import LEARNING_APPLIER_ROLE, is_watcher
from qorqut.inbox.owner_tasks import ordubashies, tasks as owner_task_rows
from qorqut.management.identity import configured_ordubashy

# What Focus notes may cite; a Task note may also cite a ``material`` and an ``email``.
NOTE_REF_TYPES = ("signoff", "task")
NOTE_REFS = {"type": "array", "maxItems": 10, "items": schema({"type": {"enum": list(NOTE_REF_TYPES)}, "id": IDENTITY}, ("type", "id"))}
HANDOVER_NOTE = "Handoff: "
FILING_TIME = timedelta(minutes=1)      # the notes of one filing are written in the seconds after it
_COMPONENT = r"((?:[A-Za-z0-9_.!~*'()-]|%[0-9A-Fa-f]{2})+)"
EMAIL = re.compile(rf"([a-z][a-z0-9_-]{{0,63}}):{_COMPONENT}:{_COMPONENT}")


def email_reference(identity: str) -> tuple[str, str, str] | None:
    """``(provider, account, message)`` of ``<provider>:<account>:<message>``, percent-decoded. Syntax only: no mail is read."""
    match = EMAIL.fullmatch(identity) if isinstance(identity, str) else None
    try:
        return match and (match[1], unquote(match[2], errors="strict"), unquote(match[3], errors="strict"))
    except UnicodeDecodeError:
        return None


class HostAssignees:
    """The owner-only targets: the Learning Applier and the fixed Watcher."""

    def protect(self, ctx, identity, uow):
        return None

    def owner_directed(self, ctx, identity, uow):
        return owner_directed_target(ctx, identity, uow) or self._fixed(ctx, identity, uow)

    def worker_excluded(self, ctx, identity, uow):
        if self._fixed(ctx, identity, uow):
            return True
        agent = uow.repository("agent_profiles", project_id=None).get(identity) or {}
        return (agent.get("profile_json") or {}).get("role", {}).get("id") == LEARNING_APPLIER_ROLE

    @staticmethod
    def _fixed(ctx, identity, uow):
        """An agent gives the Watcher no Task; the owner still can."""
        return ctx.principal_kind == "agent" and is_watcher(uow.connection, identity)


class HostNoteReferences:
    """``email`` references and what ``derivations`` (the selected extensions') resolve; the engine reads every other type."""

    types = (*NOTE_REF_TYPES, "material", "email")
    host_types = ("email",)

    def __init__(self, application, derivations=()):
        self.application, self.derivations = application, tuple(derivations)

    def resolve(self, ctx, item, uow, builder=None):
        if email_reference(item["id"]) is not None:
            return {"label": "Email conversation", "state": None}
        if builder is None:  # a stored malformed reference reads as unavailable and never fails the whole Task read
            raise DomainError("not_found", "Email reference is not readable")
        raise DomainError("validation_error", "An email reference is <provider>:<account id>:<message id>, with a lowercase provider ID and percent-escaped account/message components")

    def derived(self, ctx, uow, message: Mapping):
        return next((value for value in (derive(ctx, uow, message) for derive in self.derivations) if value is not None), None)


class HostBoards:
    def __init__(self, application):
        self.application = application

    def workers_named(self, ctx, item, task, worker_ids, uow):
        return None


# The states in which an agent has stopped working on a Task.
STOPPED = ("done", "cancelled", "blocked", "waiting")


def held_work(uow, task, change, actor_id):
    """Who a write to a Task's state or workers must reach: each new worker, and the coordinator when another agent stops
    working on a plain Task."""
    required = set(change["new_workers"])
    if change["from"] in (None, change["to"]) or change["to"] not in STOPPED:
        return required
    coordinator = configured_ordubashy(uow)
    actor = uow.repository("principals").get(actor_id) if actor_id else None
    if coordinator not in (None, actor_id) and actor and actor["kind"] == "agent":
        fields = task.get("fields_json") or {}
        if isinstance(fields, str):
            fields = json.loads(fields)
        if (fields.get("$task") or {}).get("task_type", "task") == "task":
            required.add(coordinator)
    return required


def _names_task(column):
    return " AND ".join(f"json_extract({column},'$.{field}'){test}" for field, test in
                        (("type", "='task'"), ("id", "=:id"), ("project_id", " IS :project")))


FOCUSED = (f"SELECT 1 FROM focus_cards f WHERE ({_names_task('source_json')}) OR ({_names_task('context_json')}) "
           f"OR EXISTS (SELECT 1 FROM json_each(f.references_json) r WHERE {_names_task('r.value')}) LIMIT 1")


class HostRouting:
    @staticmethod
    def mandatory(uow, project_id, task, actor_id):
        """The attention recipients, the Focus coordinator of an owner's change to a focused Task and the followers of owner work."""
        required = set(attention.task_recipients(uow, project_id, task, actor_id))
        service = uow.repository("installation").get("service")
        coordinator = service and service["management_coordinator_id"]
        if coordinator and actor_id == service["owner_principal_id"] and uow.connection.execute(
                FOCUSED, {"id": task["id"], "project": project_id}).fetchone():
            required.add(coordinator)
        followers = ordubashies(uow)
        if followers and owner_task_rows(uow, project=project_id, identity=task["id"]).fetchone():
            required |= followers
        return required

    def routes(self, uow, project_id, task, actor_id, change=None):
        """``(mandatory, discretionary)`` recipients."""
        required = self.mandatory(uow, project_id, task, actor_id)
        if change is not None:
            required |= held_work(uow, task, change, actor_id)
        return required, related_subscribers(uow, project_id, "task", task["id"])

    def snooze_routes(self, uow, project_id, task, human_ids):
        """Who is told that a snooze expired for these responsible humans, who have no inbox of their own."""
        service = uow.repository("installation").get("service")
        owner = service["owner_principal_id"] if service else None
        if owner is None or owner not in set(human_ids):
            return sorted(self.mandatory(uow, project_id, task, None))
        return sorted(self.mandatory(uow, project_id, task, owner) | ordubashies(uow))


class HostProof:
    def __init__(self, application):
        self.application = application

    def lacking(self, ctx, kind, identity, uow, *, task_id, not_before):
        # Imported here: the clause rules read through the composed domains, and at import time they would load pydantic.
        from qorqut.domains.clause_rules import check_evidence
        from qorqut.intake_contracts import Evidence
        service = getattr(self.application, "signoffs", None)
        if service is None:
            raise DomainError("operation_unavailable", "This installation has no proof check, so evidence cannot be recorded")
        return check_evidence(service, ctx, Evidence(kind=kind, id=identity), uow, task=task_id,
                              not_before=not_before, link_task=linked_task).reasons


class HostHandovers:
    """The notes a filed handoff wrote (``domains/compaction_handoff.py``): each opens with ``HANDOVER_NOTE`` and was written
    by the agent right after its filing in ``compactions``. A note that only reads like one has no filing before it."""

    def among(self, uow, notes):
        found = set()
        for note in notes:
            if note["author_id"] and note["body"].startswith(HANDOVER_NOTE):
                written = datetime.fromisoformat(note["created_at"])
                if uow.connection.execute(
                        "SELECT 1 FROM compactions WHERE agent_id=? AND filed_at BETWEEN ? AND ? LIMIT 1",
                        (note["author_id"], timestamp(lambda: written - FILING_TIME), note["created_at"])).fetchone():
                    found.add(note["id"])
        return found


def task_ports(application, derivations=()) -> TaskPorts:
    return TaskPorts(assignees=HostAssignees(), references=HostNoteReferences(application, derivations), routing=HostRouting(),
                     boards=HostBoards(application), proof=HostProof(application), handovers=HostHandovers())
