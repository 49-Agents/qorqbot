from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from qorqut_operations.application.plans import timestamp, utc_clock
from . import state
from .contracts import IDLE, Binding, Observation, Outcome, Reservation, Visibility, Waiting


class InboxNudges:
    """Tells running agent sessions about pending inbox events. The host sends: it calls ``prepare``, then ``validate`` just before
    it types the notice, then ``settle`` with what the transport reported. ``visibility`` is asked only in read units."""

    def __init__(self, database, visibility: Visibility, *, policy: state.Policy | None = None, clock: Callable = utc_clock):
        self.database, self.visibility, self.policy, self.clock = database, visibility, policy or state.Policy(), clock

    def now(self) -> str:
        return timestamp(self.clock)

    def _write(self, action):
        return self.database.transaction(operation=f"inbox_nudges.{action}")

    def candidates(self, agent_ids: Sequence[str]) -> list[str]:
        with self.database.read() as uow:
            return state.candidates(uow, agent_ids)

    def prepare(self, agent_id: str, binding: Binding | Any | None, observation: Observation | None = None) -> Reservation | Waiting:
        """Reserves a notice for this session, or says why none is due. ``binding`` is None for an agent that is not running."""
        exact = None if binding is None else Binding.of(binding, agent_id)
        with self.database.read() as uow:
            facts = state.gather(uow, self.visibility, agent_id, exact)
        if facts.nothing_to_do:
            return Waiting("idle", status=IDLE)
        with self._write("prepare") as uow:
            return state.prepare(uow, facts, agent_id, exact, observation or Observation(), self.now(), self.policy)

    def validate(self, attempt_id: str, binding: Binding | Any) -> bool:
        """Whether the reserved notice may still be typed into this session. One that may not is cancelled."""
        with self.database.read() as uow:
            reason = state.check(uow, self.visibility, attempt_id, binding)
        if reason not in (None, "not_reserved"):
            self.cancel(attempt_id, reason)
        return reason is None

    def settle(self, attempt_id: str, outcome: Outcome) -> dict:
        """Records the report of the transport. Only an ``uncertain`` attempt can later turn out ``submitted``."""
        with self._write("settle") as uow:
            return state.settle(uow, attempt_id, outcome, self.now())

    def cancel(self, attempt_id: str, reason: str) -> dict:
        """Withdraws a reservation; an attempt that may have been typed stays as it is."""
        with self._write("cancel") as uow:
            return state.cancel(uow, attempt_id, reason, self.now())

    def unsettled(self, agent_id: str | None = None, *, states: tuple[str, ...] = ("prepared", "uncertain")) -> list[dict]:
        with self.database.read() as uow:
            return state.unsettled(uow, agent_id, states)

    def status(self, agent_id: str, *, limit: int = 5, binding: Binding | Any | None = None) -> dict:
        """What is announced to the conversation of ``binding``, or else of the latest attempt."""
        with self.database.read() as uow:
            return state.status(uow, self.visibility, agent_id, limit=limit, binding=binding)
