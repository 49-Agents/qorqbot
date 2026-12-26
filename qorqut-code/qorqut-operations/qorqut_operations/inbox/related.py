from qorqut_operations.tasks.relocation import WORKFLOW_ROLES

# One step only: the children of the Task and what it shares an edge with, now or later. A workflow edge makes no group, and
# without the follow of the Task itself its subscription counts for nothing.
_SUBSCRIBERS = f"""SELECT s.agent_id FROM inbox_subscriptions s JOIN thread_follows f ON f.project_id IS s.project_id
AND f.item_type='task' AND f.item_id=s.source_id AND f.principal_id=s.agent_id AND f.following=1
WHERE s.project_id IS :project AND s.source_type='tasks' AND s.include_related=1 AND NOT (:type='task' AND s.source_id=:id) AND (
:type='task' AND EXISTS (SELECT 1 FROM tasks t WHERE t.project_id IS :project AND t.id=:id AND t.parent_id=s.source_id)
OR EXISTS (SELECT 1 FROM relationships r WHERE r.project_id IS :project AND r.role NOT IN {tuple(sorted(WORKFLOW_ROLES))} AND (
r.from_type='task' AND r.from_id=s.source_id AND r.to_type=:type AND r.to_id=:id
OR r.to_type='task' AND r.to_id=s.source_id AND r.from_type=:type AND r.from_id=:id)))"""


def subscribers(uow, project_id, item_type: str, identity: str) -> set[str]:
    """The agents that follow a group Task with its related work, to which the item belongs. This gives no right to read it."""
    return {agent for agent, in uow.connection.execute(_SUBSCRIBERS, {"project": project_id, "type": item_type, "id": identity})}
