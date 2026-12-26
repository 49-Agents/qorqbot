"""What the owner writes on a card ends the wait of the Tasks linked to it: a ``waiting`` Task is open again and a snooze is over. It
is a ``tasks_update`` by the owner in the Task's own scope. A Task that refuses it is logged, and never stops the owner's reply."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import logging

from qorqut_operations.discussion.threads import ThreadItem, system_entry
from .ports import ABSENT

LOGGER = logging.getLogger(__name__)


@contextmanager
def isolated(uow, name):
    """A savepoint: what fails inside is undone alone."""
    execute = uow.connection.execute
    execute(f"SAVEPOINT {name}")
    try:
        yield
    except Exception:
        execute(f"ROLLBACK TO SAVEPOINT {name}")
        raise
    finally:
        execute(f"RELEASE SAVEPOINT {name}")


class TaskWakes:
    def __init__(self, service):
        self.service = service

    def wake(self, ctx, card, uow):
        """The ids of the Tasks that the reply on the Signoff ``card`` brought back."""
        woken = []
        for link in self.links(card["id"], uow):
            task_id = link["source_id"]
            try:
                with isolated(uow, "owner_reply_wake"):
                    if self.wake_task(ctx, card, link["source_project_id"], task_id, uow):
                        woken.append(task_id)
            except Exception as error:
                LOGGER.warning("Owner input on Signoff %s did not wake Task %s: %s", card["id"], task_id,
                               getattr(error, "message", None) or type(error).__name__)
        return woken

    def links(self, signoff_id, uow):
        if self.service.ports.sources is ABSENT or not {"signoff_source_links", "tasks"} <= self.service.database.assembly.tables.keys():
            return []
        return uow.connection.execute("SELECT source_id,source_project_id FROM signoff_source_links WHERE signoff_id=? "
                                      "AND source_type='task' ORDER BY created_at,id", (signoff_id,)).fetchall()

    def wake_task(self, ctx, card, project_id, task_id, uow):
        """Whether it changed the Task. A blocked, closed or archived one waits for something else."""
        task = uow.repository("tasks", project_id=project_id).get(task_id)
        if task is None or task["archived"] or task["status"] not in ("open", "working", "waiting"):
            return False
        changes = {"status": "open"} if task["status"] == "waiting" else {}
        if task["snoozed_until"] is not None:
            changes["snoozed_until"] = None
        if not changes:
            return False
        # The owner may act in the Task's project though the card is in another one.
        ctx = replace(ctx, project_id=project_id, review_project_id=project_id,
                      allowed_project_ids=ctx.allowed_project_ids | ({project_id} - {None}))
        self.service.app._compose(
            ctx, "tasks_update", {"task_id": task_id, "changes": changes, **({} if project_id else {"scope": "global"})}, uow,
            only_records="A card reply may only change the Task record itself",
            needs_approval="Task policy requires approval; a card reply is not execution authority")
        title = ((card.get("preview_json") or {}).get("title") or card.get("operation_name") or "a card").strip()
        system_entry(uow, ThreadItem(project_id, "task", task_id), recorder_id=ctx.principal_id,
                     body=f'Woken: the owner replied on card "{title}".',
                     change={"woken_by": {"type": "signoff", "id": card["id"], "project_id": card["review_project_id"]}})
        return True
