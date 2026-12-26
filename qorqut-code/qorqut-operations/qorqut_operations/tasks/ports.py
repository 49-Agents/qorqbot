"""What only the host knows of Tasks. Each method runs in the plan and the transaction of the Task write, and none can grant access.

* ``assignees``: ``protect(ctx, identity, uow)`` raises when the caller may not direct that principal; ``owner_directed`` with the
  same arguments tells whether only the owner assigns it, and ``worker_excluded`` whether it can be no Worker.
* ``references``: ``types`` are all the types that a note may cite, ``host_types`` those that ``resolve(ctx, item, uow, builder=None)``
  handles: it authorizes the read, pins on the builder and returns ``label`` and ``state``. ``derived(ctx, uow, message)`` is a
  further reference for the display of a message, or None.
* ``routing``: ``routes(uow, project_id, task, actor_id, change=None)`` returns further ``(required, optional)`` recipients of an event;
  ``change`` is that of ``events.change``. ``snooze_routes(uow, project_id, task, human_ids)`` returns the agents to tell of an ended
  snooze in the place of the responsible people.
* ``boards``: ``workers_named(ctx, item, task, worker_ids, uow)`` runs once per write that adds Workers, before its event.
* ``proof``: ``lacking(ctx, kind, identity, uow, *, task_id, not_before)`` names the fields without which evidence is no proof.
* ``handovers``: ``among(uow, notes)`` returns the ids of those among ``notes`` (as a thread read shows them) that the host wrote
  for an agent whose conversation was handed over. An agent's ``tasks_get`` lists them in ``handover_notes`` beside the notes."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from qorqut_operations.storage.assembly import require

AssigneeRules = NoteReferences = Routing = Boards = Proof = Handovers = Any


@dataclass(frozen=True)
class TaskPorts:
    assignees: AssigneeRules
    references: NoteReferences
    routing: Routing
    boards: Boards | None = None
    proof: Proof | None = None  # without it ``tasks_update`` refuses evidence
    handovers: Handovers | None = None  # for a host whose agents file handovers

    def __post_init__(self):
        require(self.boards is None or callable(getattr(self.boards, "workers_named", None)),
                "The optional task port boards must provide workers_named")
        for label, names in (("assignees", ("protect", "owner_directed", "worker_excluded")), ("references", ("resolve", "derived")),
                             ("routing", ("routes", "snooze_routes"))):
            missing = [name for name in names if not callable(getattr(getattr(self, label), name, None))]
            require(not missing, f"Required task port {label} must provide {', '.join(missing)}")
        for name in ("types", "host_types"):
            listed = getattr(self.references, name, None)
            require(isinstance(listed, Sequence) and not isinstance(listed, str),
                    "The note reference port lists its reference types and its host-resolved types")
