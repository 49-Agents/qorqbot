"""Action handler interface and registry by ``action_kind``."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Protocol


class ActionHandler(Protocol):
    """Contract implemented by each schedule ``action_kind`` handler."""

    def validate(self, ref: dict, ctx, uow) -> None: ...

    def first_slot(self, schedule: dict, now: datetime): ...

    def busy(self, schedule: dict, uow) -> bool: ...

    def claim(self, schedule: dict, slot: datetime, uow) -> tuple[dict | None, str]: ...

    def describe(self, ref: dict) -> str: ...

    def result(self, produced_ref: dict, uow) -> dict | None: ...


class HandlerRegistry:
    """Registry mapping ``action_kind`` strings to their ``ActionHandler``."""

    def __init__(self):
        self._handlers: dict[str, ActionHandler] = {}

    def register(self, action_kind: str, handler: ActionHandler) -> HandlerRegistry:
        if action_kind in self._handlers:
            raise ValueError(f'Duplicate schedule handler for {action_kind}')
        self._handlers[action_kind] = handler
        return self

    def get(self, action_kind: str) -> ActionHandler | None:
        return self._handlers.get(action_kind)


def default_handlers(runtime, *, clock=None) -> HandlerRegistry:
    """Build the handler registry with the ``session``, ``message`` and ``script`` handlers."""
    from .session import SessionScheduleHandler
    from .message import MessageScheduleHandler
    from .script import ScriptScheduleHandler

    clock = clock or (lambda: datetime.now(timezone.utc))
    return (HandlerRegistry().register('session', SessionScheduleHandler(runtime, clock=clock))
            .register('message', MessageScheduleHandler(clock=clock))
            .register('script', ScriptScheduleHandler(runtime, clock=clock)))


__all__ = ['ActionHandler', 'HandlerRegistry', 'default_handlers']
