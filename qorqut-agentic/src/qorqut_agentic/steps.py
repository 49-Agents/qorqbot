"""What saved workflows and plan runs share about a step: its fields, the entries it refers to, and its ancestors.

A step may carry ``check``, ``notify``, ``context`` and ``hooks`` besides its text. The engine only stores and returns
them; the host acts on them. The rules for these fields are the same wherever a step is written, so they live here.
"""
from __future__ import annotations

from typing import Any

# What a reference must point at: a ``tool`` entry, or one of the text kinds.
TOOL = "tool"
TEXT = "text"
# The references a step is frozen with on the step itself: its instruction text and its tool check.
STEP_LEVEL = ("instruction_ref", "verifier", "check tool")


def tool_check(step: dict[str, Any]) -> str | None:
    """The tool a step is verified by, whether it was written as a ``verifier`` or as ``check: {kind: tool}``."""
    if "verifier" in step:
        return step["verifier"]
    check = step.get("check")
    return check["tool"] if isinstance(check, dict) and check.get("kind") == "tool" else None


def step_ref_uses(step: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Every entry a step names, as ``(ref, expected kind, what names it)``; the kind is ``tool`` or ``text``."""
    uses: list[tuple[str, str, str]] = []
    if "instruction_ref" in step:
        uses.append((step["instruction_ref"], TEXT, "instruction_ref"))
    if "verifier" in step:
        uses.append((step["verifier"], TOOL, "verifier"))
    check = step.get("check")
    if isinstance(check, dict) and check.get("kind") == "tool":
        uses.append((check["tool"], TOOL, "check tool"))
    for item in step.get("context", ()):
        if "ref" in item:
            uses.append((item["ref"], TEXT, "context ref"))
        elif "tool" in item:
            uses.append((item["tool"], TOOL, "context tool"))
    for actions in (step.get("hooks") or {}).values():
        for action in actions:
            if "text_ref" in action:
                uses.append((action["text_ref"], TEXT, "hooks text_ref"))
            elif "tool" in action:
                uses.append((action["tool"], TOOL, "hooks tool"))
    return uses


def workflow_ref_uses(definition: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Every entry a workflow definition names: its steps' and the text added to a run."""
    uses: list[tuple[str, str, str]] = []
    run = definition.get("run") or {}
    if "add_ref" in run:
        uses.append((run["add_ref"], TEXT, "run add_ref"))
    for step in definition["steps"]:
        uses.extend(step_ref_uses(step))
    return uses


def frozen_ref_uses(definition: dict[str, Any]) -> list[tuple[str, str, str]]:
    """The references a run freezes beside its steps' own: contexts, hooks and the text added to the run."""
    return [use for use in workflow_ref_uses(definition) if use[2] not in STEP_LEVEL]


def ancestors(graph: dict[str, list[str]], step_id: str) -> set[str]:
    """The steps ``step_id`` depends on, directly or through other steps. ``graph`` maps a step to its ``depends_on``."""
    found: set[str] = set()
    pending = list(graph.get(step_id, ()))
    while pending:
        current = pending.pop()
        if current in found or current not in graph:
            continue
        found.add(current)
        pending.extend(graph[current])
    return found


def step_issues(step_id: str, step: dict[str, Any], before: set[str]) -> list[str]:
    """What the schema cannot say about one step's fields. ``before`` holds the steps it depends on, directly or not."""
    messages: list[str] = []
    # ``verifier`` is a tool check written the old way, so a step that also has a ``check`` names two checks.
    if "verifier" in step and "check" in step:
        messages.append(f"step {step_id!r} has both a verifier and a check; use one")
    for item in step.get("context", ()):
        source = item.get("from_step")
        if source is not None and source not in before:
            messages.append(f"step {step_id!r} takes context from step {source!r}, which it does not depend on")
    return messages
