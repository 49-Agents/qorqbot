from __future__ import annotations

from datetime import datetime, timezone
from typing import Protocol


class ActionHandler(Protocol):
    """Optional members: reported_slot(schedule, due), after_commit(produced, runtime),
    on_invalid(schedule, reason, uow), on_exhausted ('end' or 'pause'), waits_while_busy, keeps_cursor_on_pause."""

    def validate(self, ref, ctx, uow): ...
    def first_slot(self, schedule, now): ...
    def busy(self, schedule, uow): ...
    def claim(self, schedule, slot, uow): ...
    def describe(self, ref): ...
    def result(self, produced_ref, uow): ...


class HandlerRegistry:
    def __init__(self):
        self._handlers: dict[str, ActionHandler] = {}

    def register(self, action_kind: str, handler: ActionHandler) -> HandlerRegistry:
        if action_kind in self._handlers:
            raise ValueError(f'Duplicate schedule handler for {action_kind}')
        self._handlers[action_kind] = handler
        return self

    def get(self, action_kind: str) -> ActionHandler | None:
        return self._handlers.get(action_kind)


def utc_now():
    return datetime.now(timezone.utc)


def run_result(status, state, summary, cost=None):
    return {'status': status, 'state': state, 'summary': summary, 'cost': cost}


def report_paused(schedule, reason, uow):
    from qorqut.workflow_runs import inbox
    inbox.tell_coordinator(uow, inbox.SCHEDULE_PAUSED, schedule['id'],
                           f'The schedule {schedule["id"]} ({schedule["name"]}) was paused: {reason}')


def default_handlers(runtime, *, clock=None) -> HandlerRegistry:
    from .message import MessageScheduleHandler
    from .script import ScriptScheduleHandler
    from .session import SessionScheduleHandler

    clock = clock or utc_now
    return (HandlerRegistry().register('session', SessionScheduleHandler(runtime, clock=clock))
            .register('message', MessageScheduleHandler(clock=clock))
            .register('script', ScriptScheduleHandler(runtime, clock=clock)))
