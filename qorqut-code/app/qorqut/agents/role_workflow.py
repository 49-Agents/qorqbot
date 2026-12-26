import re

NOT_FOR_ORDUBASHY = re.compile(r"(?:For agents|Agents) other than Ordubashy\b")


def for_ordubashy(text: str) -> str:
    """The text without the paragraphs addressed to the other agents, each dropped with the blank lines after it."""
    pieces = [*re.split(r"(\n{2,})", text), ""]
    return "".join(body + gap for body, gap in zip(pieces[::2], pieces[1::2]) if not NOT_FOR_ORDUBASHY.match(body))


def work_loop(agentic_view, *, ordubashy: bool, session: bool = False) -> str:
    """The last section of AGENTS.md; a session gets none, its brief is its work."""
    if session:
        return ""
    from qorqut.agentic.text import render
    text = render(agentic_view, "host", "app/qorqut/agentic/assets/role-workflow.md")
    return "# Work loop\n" + (for_ordubashy(text) if ordubashy else text).strip()
