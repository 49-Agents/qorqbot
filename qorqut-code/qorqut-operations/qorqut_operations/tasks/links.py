"""Links between Tasks of any scopes. Each is stored once, in ``fields_json`` of the Task it was made on, and shown at both ends."""

from dataclasses import replace

from qorqut_operations.application.plans import IDENTITY, UUID, page, ref, schema
from qorqut_operations.contracts import DomainError
from .types import LINKS as KEY, MAXIMUM_LINKS, attributes, require

REFERENCE = schema({"task_id": IDENTITY, "project_id": {"anyOf": [UUID, {"type": "null"}]}}, ("task_id",))
EDIT = schema({**REFERENCE["properties"], "linked": {"type": "boolean"}}, ("task_id", "linked"))
HIDDEN = {"forbidden", "policy_denied", "not_found", "invalid_principal", "operation_unavailable"}


def stored(task):
    return task.get("fields_json", {}).get(KEY, [])


def place(uow, project_id):
    project = uow.repository("projects").get(project_id) if project_id else None
    return {"project_id": project_id, "project_slug": project and project["slug"],
            "project_name": project.get("name", project["slug"]) if project else "Global"}


def resolve(operations, ctx, target, uow, builder=None):
    """The row of the Task that ``target`` names by ``project_id`` and ``task_id``, read as a caller that selects its scope."""
    project_id, task_id = target["project_id"], target["task_id"]
    app = operations.application
    selected = app.current_context(replace(ctx, project_id=project_id, review_project_id=project_id), uow)
    descriptor, arguments = app.registry.get("tasks_get"), {"task_id": task_id, "scope": "project" if project_id else "global"}
    scope = app.namespace(selected, descriptor, arguments)
    resource = ref("tasks", task_id, project_id, scope)
    app.authorize(selected, descriptor, (resource,), uow, namespace=scope, arguments=arguments)
    row = uow.repository("tasks", project_id=project_id).get(task_id, required=True)
    if builder:
        builder.expect(resource, row)
    return row


def edit(operations, ctx, current, task_id, change, uow, builder):
    """Makes or removes one link in the row ``current``. Only the Task that a link was made on can remove it."""
    target, own = ({"project_id": change["project_id"], "task_id": change["task_id"]},
                   {"project_id": ctx.project_id, "task_id": task_id})
    require(target != own, "A Task cannot link to itself")
    other, links = resolve(operations, ctx, target, uow, builder), [*stored(current)]
    if not change["linked"]:
        links = [link for link in links if link != target]
    elif target not in links and own not in stored(other):
        require(len(links) < MAXIMUM_LINKS, f"A Task can create up to {MAXIMUM_LINKS} links")
        links.append(target)
    current["fields_json"].pop(KEY, None)
    if links:
        current["fields_json"][KEY] = links


def read(operations, ctx, task, uow, cursor=None):
    """A page of the linked Tasks that the caller may read; the others are left out without a word."""
    own = {"project_id": ctx.project_id, "task_id": task["id"]}
    candidates = [(link, own, task) for link in stored(task)]
    for row in uow.connection.execute(
            "SELECT DISTINCT t.project_id, t.id AS task_id FROM tasks t, json_each(t.fields_json, '$.\"$task_links\"') edge "
            "WHERE json_extract(edge.value,'$.project_id') IS ? AND json_extract(edge.value,'$.task_id')=?", (ctx.project_id, task["id"])):
        candidates.append((dict(row), dict(row), None))
    found = {}
    for target, source, source_row in candidates:
        key = target["project_id"], target["task_id"]
        if key in found:
            continue
        try:
            other = resolve(operations, ctx, target, uow)
        except DomainError as error:
            if error.code in HIDDEN:
                continue
            raise
        typed = attributes(other)
        found[key] = {**target, "id": other["id"], "title": other["title"], "status": other["status"],
                      **{name: typed[name] for name in ("task_type", "customer_kind", "customer_state")},
                      "archived": bool(other["archived"]), **place(uow, key[0]),
                      "link_source": {**source, "revision": (source_row or other)["revision"]}}
    shown, next_cursor = page([*found.values()], {"task_id": task["id"], **({"cursor": cursor} if cursor else {})}, ctx.project_id,
                              "task_links", key=lambda item: (item["project_id"] or "", item["id"]), reverse=False)
    return {"related_tasks": shown, "related_tasks_next_cursor": next_cursor}
