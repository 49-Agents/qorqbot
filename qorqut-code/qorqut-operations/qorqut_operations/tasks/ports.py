"""Typed host ports of the Task operations.

The Task flow (records, fixed states, custom fields, parents, dependencies, tags, discussion, follows, events and the
snooze) is the engine's. What the engine cannot know comes in through ``TaskPorts``, each part required and none
discovered by name: the host's contact and peer rules for who may be assigned, the
references a note may cite beyond engine items, and the routes that v1
made mandatory for owner work. A port narrows or enriches an operation; it cannot grant access, and every port is
called inside the same prepared plan and transaction as the Task write it belongs to."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from qorqut_operations.contracts import InvocationContext
from qorqut_operations.storage.assembly import AssemblyError


class AssigneeRules(Protocol):
    """The host's rules for who a Task may be assigned to, beyond the owning scope's own reach.

    ``protect(ctx, identity, uow)`` raises when the caller may not direct that principal (v1 ``protect_peer_control``).
    ``owner_directed(ctx, identity, uow)`` is true for principals only the owner may assign (Learning Applier);
    the engine refuses them and leaves them out of ``assignees_list``."""

    def protect(self, ctx: InvocationContext, identity: str, uow) -> None: ...

    def owner_directed(self, ctx: InvocationContext, identity: str, uow) -> bool: ...

    def worker_excluded(self, ctx: InvocationContext, identity: str, uow) -> bool: ...


class NoteReferences(Protocol):
    """References a Task note may cite besides the engine's neutral items.

    ``types`` are all the reference types a note may cite, in order (engine item kinds and the host's own);
    ``host_types`` are the ones ``resolve`` handles itself (for example ``email``). ``resolve`` returns
    ``{label, state}``, checks the caller's authority to read the reference and pins it on ``builder`` when preparing.
    ``derived(ctx, uow, message)`` is the extra reference resolved on read for a message (the outreach handoff email
    link) or ``None``."""

    types: Sequence[str]
    host_types: Sequence[str]

    def resolve(self, ctx: InvocationContext, item: Mapping[str, Any], uow, builder=None) -> Mapping[str, Any]: ...

    def derived(self, ctx: InvocationContext, uow, message: Mapping[str, Any]) -> Mapping[str, Any] | None: ...


class Routing(Protocol):
    """Mandatory and optional recipients the host adds to a Task event (v1 coordinator routing).

    ``routes(uow, project_id, task, actor_id, change)`` returns ``(required, optional)`` principal ids; ``change`` is
    ``events.change`` for a Task write (its state before and after and its newly recorded workers) and ``None`` otherwise: the Focus coordinator
    for an owner's change to a focused Task and the Ordubashy followers of owner work are required; the subscribers of a
    group Task this Task is directly related to (a child, or a related link in either direction) are optional. The engine adds the recipients every Task has (assignees, assignment targets, owners
    of dependent work, followers) itself, and the acting principal is always removed.

    ``snooze_routes(uow, project_id, task, human_ids)`` is the one required route of a snooze wake: ``human_ids`` are
    the human principals responsible for the Task (its human assignees, or its human creator when it has no assignee at
    all) and the result is the agent ids that must be told on their behalf. Human responsibility has no inbox of its
    own, so this is where the host answers for it (the Focus coordinator, the owner-work coordinators); optional
    followers are never part of it. The engine filters the result to agents eligible in the Task's scope."""

    def routes(self, uow, project_id: str | None, task: Mapping[str, Any], actor_id: str | None,
               change: Mapping[str, Any] | None = None) -> tuple[Sequence[str], Sequence[str]]: ...

    def snooze_routes(self, uow, project_id: str | None, task: Mapping[str, Any], human_ids: Sequence[str]) -> Sequence[str]: ...


class Boards(Protocol):
    """The host's work boards, told when a Task names new Workers (who must act next).

    ``workers_named(ctx, item, task, worker_ids, uow)`` runs once per write that adds Workers, before that write's event
    is routed: ``item`` is the Task reference, ``task`` its row after the write and ``worker_ids`` only the principals
    this write added. The host may list the Task on a board it keeps for one of them; it never refuses the write, and
    it decides by its own rules whose board the caller may fill. Removing a Worker tells nobody."""

    def workers_named(self, ctx: InvocationContext, item: Mapping[str, Any], task: Mapping[str, Any],
                      worker_ids: Sequence[str], uow) -> None: ...


class Proof(Protocol):
    """The host's check that a piece of evidence proves a result on an outcome.

    ``lacking(ctx, kind, identity, uow, *, task_id, not_before)`` returns the names of the fields that keep it from being
    accepted, empty when it is proof. It only reads; ``identity`` is the stored ID, except a receipt's public ID."""

    def lacking(self, ctx: InvocationContext, kind: str, identity: str, uow, *, task_id: str,
                not_before: str | None) -> Sequence[str]: ...


class Handovers(Protocol):
    """Which Task notes the host wrote for an agent whose conversation was handed over.

    ``among(uow, notes)`` returns the ids of those among ``notes`` (as a thread read shows them). An agent's
    ``tasks_get`` lists them in ``handover_notes`` beside the notes, so that the newest can be shown for all of them."""

    def among(self, uow, notes: Sequence[Mapping[str, Any]]) -> Collection[str]: ...


@dataclass(frozen=True)
class TaskPorts:
    """All host knowledge of one ``TaskOperations``, built once by trusted assembly code.

    ``boards``, ``proof`` and ``handovers`` are optional: an assembly without work boards leaves the first out, one without
    a proof check leaves the second out, so ``tasks_update`` refuses ``evidence`` there, and one whose agents file no
    handovers leaves the third out."""

    assignees: AssigneeRules
    references: NoteReferences
    routing: Routing
    boards: Boards | None = None
    proof: Proof | None = None
    handovers: Handovers | None = None

    def __post_init__(self):
        if self.boards is not None and not callable(getattr(self.boards, "workers_named", None)):
            raise AssemblyError("The optional task port boards must provide workers_named")
        for label, value, methods in (
                ("assignees", self.assignees, ("protect", "owner_directed", "worker_excluded")),
                ("references", self.references, ("resolve", "derived")), ("routing", self.routing, ("routes", "snooze_routes"))):
            missing = [name for name in methods if not callable(getattr(value, name, None))]
            if value is None or missing:
                raise AssemblyError(f"Required task port {label} must provide {', '.join(missing) or 'an implementation'}")
        if any(not isinstance(getattr(self.references, name, None), Sequence) or isinstance(getattr(self.references, name), str)
               for name in ("types", "host_types")):
            raise AssemblyError("The note reference port lists its reference types and its host-resolved types")


__all__ = ["AssigneeRules", "Boards", "Handovers", "NoteReferences", "Proof", "Routing", "TaskPorts"]
