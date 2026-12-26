"""The Customer states of each owning scope: a list that only grows, in one ``project_configs`` row. A write that brings a new label
appends it in its own plan, pinned to the row, so that two writers cannot lose each other's."""

from __future__ import annotations

from qorqut_operations.contracts import ExpectedTarget, PreparedChange, ResourceRef
from .types import STATE_LIMIT, normalize_state, require, state_key

DOMAIN = "task_customer_states"


def read(uow, project_id):
    """The labels as they were first spelled, and the row or None."""
    row = uow.repository("project_configs", project_id=project_id).get(DOMAIN)
    if row is None:
        return [], None
    config = row["config_json"]
    states = config.get("states") if isinstance(config, dict) and config.get("v") == 1 and config.keys() == {"v", "states"} else None
    require(isinstance(states, list) and all(isinstance(label, str) and label and label == normalize_state(label)
                                             and len(label) <= STATE_LIMIT for label in states)
            and len({state_key(label) for label in states}) == len(states), "The stored Customer states are not a valid vocabulary")
    return [*states], row


def introduced(before, after) -> str | None:
    return after if after and after != before else None


def _known(states, label):
    return state_key(label) in map(state_key, states)


def _values(row, states, label):
    values = {"config_json": {"v": 1, "states": [*states, label]}}
    return values if row else {"domain": DOMAIN, **values}


def append(builder, row, states, label):
    """Plans the new label and returns True, or False when an equal one is there."""
    if _known(states, label):
        return False
    builder.record("project_configs", DOMAIN, row, _values(row, states, label))
    return True


def check(plan, uow, project_id, before, after):
    """Refuses a plan that changes ``project_configs`` in any other way than by the label that the Task write brings."""
    changes = [change for change in plan.changes if change.resource.resource_type == "project_configs"]
    label = introduced(before, after)
    states, row = read(uow, project_id) if label is not None else ([], None)
    if label is None or _known(states, label):
        require(label is None or label in states, "A Customer state uses the first spelling of its label")
        require(not changes, "This Task write does not change the Customer states", "invalid_plan")
        return
    resource = ResourceRef("project_configs", DOMAIN, project_id)
    require(changes == [PreparedChange("record", resource, "update" if row else "insert", _values(row, states, label))]
            and ExpectedTarget(resource, row and row["revision"], exists=row is not None) in plan.expected_targets,
            "A new Customer state is one exact append to this scope's vocabulary row", "invalid_plan")
