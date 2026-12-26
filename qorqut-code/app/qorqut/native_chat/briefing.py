import logging

from qorqut.agents.context import MAX_BRIEFING_CHARACTERS as CHARACTERS
from qorqut_operations.contracts import Principal

LOG = logging.getLogger(__name__)
POINTER = ("Your startup briefing could not be included here. Before work, call agent_context_get with "
           "inventory=true (follow next_cursor) and, when you are authorized, agents_activity_list.")


def compose(runtime, agent_id):
    """``POINTER`` when the briefing is unavailable, empty or too long. Never raises."""
    resolver = getattr(runtime, "resolver", None)
    if not callable(getattr(resolver, "start_briefing", None)):
        return POINTER
    try:
        with resolver.require_agentic_view().read_snapshot():
            principal = Principal(agent_id, "agent")
            work = resolver.start_briefing(principal, resolver.resolve_agent_config(principal, include_preparation=False).to_dict())
        text = work.get("rendered") if isinstance(work, dict) else None
        return text.strip() if isinstance(text, str) and len(text) <= CHARACTERS and text.strip() else POINTER
    except Exception:
        LOG.info("The startup briefing of %s could not be composed", agent_id, exc_info=True)
        return POINTER


def wrap(text):
    return f"<qorqut-startup-briefing>\n{text}\n</qorqut-startup-briefing>"
