"""The last form of an answer to Ordubashy in person: the same facts in fewer words.

It is made from a finished answer to one direct call, after ids were named, the size limit applied and deliveries recorded,
and only then does the answer become text. Nothing stored, checked or counted sees it, and neither does another agent, the
dashboard or a batch. An answer keeps its own form when the call failed, when it was cut to size, when the new form would not
be shorter, and whenever a form is not sure of what it reads.

A form is ``form(arguments, value)``: it returns a new envelope, or ``None`` to leave the answer as it is, and never changes
``value``. ``arguments`` are the call's own, as the agent wrote them.
"""
from __future__ import annotations

import logging

from .. import mcp_presentation
from . import browser, lists, records

logger = logging.getLogger(__name__)
FORMS = {**browser.FORMS, **lists.FORMS, **records.FORMS}      # canonical operation name -> form


def shape(operation, arguments, value):
    """``value``, a finalized result envelope, in its shorter form when it has one."""
    form = FORMS.get(operation)
    if (form is None or not isinstance(arguments, dict) or not isinstance(value, dict) or value.get("status") != "ok"
            or mcp_presentation.BOUND_NOTICE_KEY in value):
        return value
    try:
        shorter = form(arguments, value)
        if shorter is not None and len(mcp_presentation.serialize(shorter)) < len(mcp_presentation.serialize(value)):
            return shorter
    except Exception:  # noqa: BLE001 - the answer to a finished operation is never lost
        logger.exception("The shorter form of %s failed; the answer goes out as it is", operation)
    return value
