"""Leaner answers for an agent's own tool calls.

Three passes over one successful result, after its ids were named and before it is cut to size, in this order:

- ``writes``: a write answers with a receipt, not with the record the caller has just written;
- ``compact``: nothing empty, nothing said once per row that holds for all of them, nothing only a program reads;
- ``repeats``: a long text that stands twice in the answer is written once.

Only agents' own calls come here, never the dashboard. A result asked for with ``response_detail=full`` and an error are
returned as they are. A pass that fails leaves the result as it was: the answer to a finished operation is never lost.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging

from . import compact, repeats, writes

logger = logging.getLogger(__name__)
PASSES = (writes.shape, compact.shape, repeats.shape)


@dataclass(frozen=True)
class Call:
    """One agent call: who asked, in which conversation (``None`` when it cannot be identified), and what it called."""
    runtime: object
    agent: str
    conversation: str | None
    operation: str              # canonical name
    arguments: dict


def shape(call, value):
    """The leaner form of ``value``, the whole result envelope."""
    if not isinstance(value, dict) or value.get("status") != "ok" or call.arguments.get("response_detail") == "full":
        return value
    for apply in PASSES:
        try:
            value = apply(call, value)
        except Exception:  # noqa: BLE001
            logger.exception("%s failed for %s; the result is returned without it", apply.__module__, call.operation)
    return value
