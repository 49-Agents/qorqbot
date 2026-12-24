"""Compose the startup briefing for a new conversation."""

import logging

from qorqut_operations.contracts import Principal

LOG = logging.getLogger(__name__)
TAG = 'qorqut-startup-briefing'
CHARACTERS = 80_000
POINTER = ('Your startup briefing could not be included here. Before work, call agent_context_get with '
           'inventory=true (follow next_cursor) and, when you are authorized, agents_activity_list.')


def compose(runtime, agent_id):
    """Return the rendered startup briefing text, or a fixed pointer when unavailable or too large."""
    resolver = getattr(runtime, 'resolver', None)
    if not callable(getattr(resolver, 'start_briefing', None)):
        return POINTER
    try:
        with resolver.require_agentic_view().read_snapshot():
            principal = Principal(agent_id, 'agent')
            data = resolver.resolve_agent_config(principal, include_preparation=False).to_dict()
            work = resolver.start_briefing(principal, data)
        rendered = work.get('rendered') if isinstance(work, dict) else None
        if not isinstance(rendered, str) or not rendered.strip() or len(rendered) > CHARACTERS:
            return POINTER
        return rendered.strip()
    except Exception:  # noqa: BLE001 - an unavailable briefing must not prevent opening
        LOG.info('The startup briefing of %s could not be composed', agent_id, exc_info=True)
        return POINTER


def wrap(text):
    return f'<{TAG}>\n{text}\n</{TAG}>'
