from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class TerminalOutcomes(Protocol):
    def record(self, uow, input_row) -> dict[str, Any] | None:
        """Called in the transaction that makes an input final. Repeating an outcome gives the same receipt, another
        outcome for that input conflicts, and an input that no adapter bound gives None."""


def require_outcomes(outcomes: Any) -> TerminalOutcomes:
    if not isinstance(outcomes, TerminalOutcomes):
        raise TypeError("The Context queue requires an explicit terminal-outcome contribution")
    return outcomes
