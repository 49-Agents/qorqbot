from __future__ import annotations

from typing import Any, Callable, Iterable

TOOL = "tool"
TEXT = "text"


def tool_check(step: dict[str, Any]) -> str | None:
    """The tool that verifies a step; ``verifier`` is the old way to write ``check: {kind: tool}``."""
    check = step.get("check")
    named = isinstance(check, dict) and check.get("kind") == "tool"
    return step["verifier"] if "verifier" in step else check["tool"] if named else None


def extra_ref_uses(step: dict[str, Any]) -> list[tuple[str, str, str]]:
    """What the contexts and hooks name; an item that names a text and a tool counts for the text alone."""
    items = [("context", "ref", item) for item in step.get("context", ())]
    items += [("hooks", "text_ref", action) for actions in (step.get("hooks") or {}).values() for action in actions]
    uses = []
    for where, text, item in items:
        if text in item:
            uses.append((item[text], TEXT, f"{where} {text}"))
        elif "tool" in item:
            uses.append((item["tool"], TOOL, f"{where} tool"))
    return uses


def step_ref_uses(step: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Every entry a step names, as ``(ref, TOOL or TEXT, what names it)``."""
    uses = [(step[field], kind, field) for field, kind in (("instruction_ref", TEXT), ("verifier", TOOL)) if field in step]
    check = step.get("check")
    if isinstance(check, dict) and check.get("kind") == "tool":
        uses.append((check["tool"], TOOL, "check tool"))
    return uses + extra_ref_uses(step)


def workflow_ref_uses(definition: dict[str, Any], step_uses=step_ref_uses) -> list[tuple[str, str, str]]:
    run = definition.get("run") or {}
    uses = [(run["add_ref"], TEXT, "run add_ref")] if "add_ref" in run else []
    for step in definition["steps"]:
        uses += step_uses(step)
    return uses


def postorder(children: Callable[[str], Iterable[str]], roots: Iterable[str], seen: set[str] | None = None) -> list[str]:
    """What the roots reach depth first and is not ``seen``, each node after its children."""
    order: list[str] = []
    seen = set() if seen is None else seen
    for root in roots:
        stack = [("", iter([root]))]
        while stack:
            node, rest = stack[-1]
            child = next((name for name in rest if name not in seen), None)
            if child is not None:
                seen.add(child)
                stack.append((child, iter(children(child))))
            else:
                stack.pop()
                if stack:
                    order.append(node)
    return order


def ancestors(graph: dict[str, list[str]], step_id: str) -> set[str]:
    """The steps ``step_id`` depends on, directly or not; ``graph`` maps a step to its ``depends_on``."""
    def known(name):
        return [dep for dep in graph.get(name, ()) if dep in graph]
    return set(postorder(known, known(step_id)))


def step_issues(step_id: str, step: dict[str, Any], before: set[str]) -> list[str]:
    """``before`` holds the ancestors of the step."""
    issues = [f"step {step_id!r} has both a verifier and a check; use one"] if "verifier" in step and "check" in step else []
    sources = [item["from_step"] for item in step.get("context", ()) if item.get("from_step") is not None]
    return issues + [f"step {step_id!r} takes context from step {source!r}, which it does not depend on"
                     for source in sources if source not in before]
