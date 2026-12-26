"""Who gets the optional deliveries of a discussion. A default follow is only ever added, so what a principal chose stays,
and a follow gives neither a right to read nor a duty."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.project_lifecycle import is_installation_owner, owner_may_act
from .events import eligible_agents
from .schema import ITEM_TYPES

OF_ITEM = "project_id IS ? AND item_type=? AND item_id=?"


@dataclass(frozen=True)
class ThreadItem:
    project_id: str | None  # None: Global
    item_type: str
    item_id: str

    def __post_init__(self):
        if self.item_type not in ITEM_TYPES or not isinstance(self.item_id, str) or not self.item_id:
            raise DomainError("validation_error", "A discussion belongs to a Task, an Action or a Table")

    @property
    def namespace(self) -> str:
        return "global" if self.project_id is None else "project:" + self.project_id

    @property
    def thread_id(self) -> str:
        return str(uuid5(NAMESPACE_URL, f"qorqut-thread:{self.namespace}:{self.item_type}:{self.item_id}"))

    @property
    def _key(self):
        """The parameters of ``OF_ITEM``."""
        return self.project_id, self.item_type, self.item_id


def can_follow(uow, item: ThreadItem, principal_id: str) -> bool:
    principal = uow.connection.execute("SELECT kind, active FROM principals WHERE id=?", (principal_id,)).fetchone()
    if principal is None or not principal["active"]:
        return False
    if principal["kind"] == "agent":
        return bool(eligible_agents(uow, item.project_id, [principal_id]))
    if principal["kind"] != "human":
        return False
    if item.project_id is None:
        return is_installation_owner(uow.connection, principal_id)
    return owner_may_act(uow.connection, principal_id, item.project_id)


def _insert(uow, item, principal_id, following, explicit, reason):
    now = utc_now()
    return uow.connection.execute(
        "INSERT OR IGNORE INTO thread_follows(project_id,item_type,item_id,principal_id,following,explicit,reason,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)", (*item._key, principal_id, int(following), int(explicit), reason, now, now)).rowcount


def auto_follow(uow, item: ThreadItem, principal_ids, reason: str) -> list[str]:
    """Has those follow by default who never followed or unfollowed the item, and returns them."""
    uow.require_write()
    if reason not in ("creator", "assignee", "commenter", "represented"):
        raise DomainError("validation_error", "Unknown automatic follow reason")
    return [principal for principal in sorted({*principal_ids} - {None, ""})
            if can_follow(uow, item, principal) and _insert(uow, item, principal, True, False, reason)]


def drop_legacy_subscription(uow, item: ThreadItem, principal_id: str) -> None:
    """Tables had inbox subscriptions before they had discussions. One that is left would outlive an unfollow."""
    if item.item_type == "table":
        uow.connection.execute(
            "DELETE FROM inbox_subscriptions WHERE agent_id=? AND project_id IS ? AND source_type='data_tables' AND source_id=?",
            (principal_id, item.project_id, item.item_id))


def set_follow(uow, item: ThreadItem, principal_id: str, following: bool) -> dict:
    """The principal's own choice. To unfollow keeps a row, which no default follow replaces."""
    uow.require_write()
    if not can_follow(uow, item, principal_id):
        raise DomainError("forbidden", "Only an active participant of this namespace can follow its items")
    if not _insert(uow, item, principal_id, following, True, "explicit"):
        uow.connection.execute(
            f"UPDATE thread_follows SET following=?,explicit=1,reason='explicit',updated_at=? WHERE {OF_ITEM} AND principal_id=?",
            (int(following), utc_now(), *item._key, principal_id))
    if not following:
        drop_legacy_subscription(uow, item, principal_id)
    return follow_state(uow, item, principal_id)


def plan_follow(builder, uow, item: ThreadItem, following: bool) -> None:
    """Plan the calling principal's own choice as one record of an operation's change set."""
    key = {"item_type": item.item_type, "item_id": item.item_id, "principal_id": builder.ctx.principal_id}
    existing = uow.repository("thread_follows", project_id=item.project_id).get(key)
    values = {"following": int(following), "explicit": 1, "reason": "explicit", "updated_at": builder.at}
    builder.record("thread_follows", key, existing,
                   values if existing else {**key, **values, "created_at": builder.at}, label="follow")


def follow_state(uow, item: ThreadItem, principal_id: str) -> dict:
    row = uow.connection.execute(f"SELECT following, explicit, reason FROM thread_follows WHERE {OF_ITEM} AND principal_id=?",
                                 (*item._key, principal_id)).fetchone()
    following, explicit, reason = row or (False, False, None)
    return {"following": bool(following), "explicit": bool(explicit), "reason": reason}


def followers(uow, item: ThreadItem) -> list[str]:
    return [principal for principal, in uow.connection.execute(
        f"SELECT principal_id FROM thread_follows WHERE {OF_ITEM} AND following=1 ORDER BY principal_id", item._key)]
