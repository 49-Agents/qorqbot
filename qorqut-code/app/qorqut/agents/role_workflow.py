"""The work loop every prepared agent follows: one text, written once as the last section of the agent's start file."""

import re

HEADING = "# Work loop"
# Shared procedure sources label worker-only and session-list paragraphs at their start.
NOT_FOR_ORDUBASHY = re.compile(r"(?:For agents|Agents) other than Ordubashy\b")


def for_ordubashy(text: str) -> str:
    """The procedure as Ordubashy receives it: without the paragraphs addressed to the other agents."""
    parts = re.split(r"(\n{2,})", text)
    kept = []
    for index in range(0, len(parts), 2):
        if NOT_FOR_ORDUBASHY.match(parts[index]):
            continue
        kept.append(parts[index] + (parts[index + 1] if index + 1 < len(parts) else ""))
    return "".join(kept)


def work_loop(agentic_view, *, ordubashy: bool, session: bool = False) -> str:
    """The last section of AGENTS.md: the heading and the procedure, for Ordubashy without the paragraphs addressed to the other
    agents. A session has no work loop: its brief is its work, so it gets no section."""
    if session:
        return ""
    from qorqut.agentic.text import render
    text = render(agentic_view, "host", "app/qorqut/agentic/assets/role-workflow.md")
    return HEADING + "\n" + (for_ordubashy(text) if ordubashy else text).strip()
