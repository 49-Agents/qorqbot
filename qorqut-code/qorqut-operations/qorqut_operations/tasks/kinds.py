from dataclasses import replace

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.contracts import plain

# Tasks store, and callers may still give, the older word for ``request_to_owner``.
STORED, SHOWN = "owner_request", "request_to_owner"
KIND_INPUT = {"enum": ["ordinary", SHOWN, STORED], "description": instruction_text("tasks-kind-normal-work-or-request-to-owner")}


def normalize_arguments(arguments):
    arguments = plain(arguments)
    for holder in (arguments, arguments.get("changes")):
        if isinstance(holder, dict) and holder.get("kind") == SHOWN:
            holder["kind"] = STORED
    return arguments


def public_task(task):
    return {**task, "kind": SHOWN} if task.get("kind") == STORED else task


def project_result(result):
    data = plain(result.data) if result.status == "ok" else None
    if not isinstance(data, dict):
        return result
    if isinstance(data.get("task"), dict):
        data["task"] = public_task(data["task"])
    if isinstance(data.get("tasks"), list):
        data["tasks"] = [public_task(task) if isinstance(task, dict) else task for task in data["tasks"]]
    return replace(result, data=data)
