from __future__ import annotations

from contextlib import contextmanager
import json
import logging

from qorqut_operations.contracts import DomainError
from qorqut.agents.global_scope import active_role_holders
from qorqut.agents.roles import WATCHER_ROLE
from qorqut.bootstrap import compaction_opening
from qorqut.composition.compactions import TABLE

from . import selection, store
from .arbiter import AgentLocks

LOG = logging.getLogger(__name__)
REASONS = ("context", "owner")
MAX_NOTE = 2000
CLEAR_NOTICE = ("<qorqut-clear-notice>\nThe owner cleared your conversation. This is a fresh one: nothing of the earlier conversation is "
                "carried over, and your instructions are loaded as usual. Carry on from your Tasks, Todo and inbox. This notice "
                "needs no reply.\n</qorqut-clear-notice>")


def _under_way(row) -> bool:
    return row is not None and row["reason"] in REASONS


def _note(note) -> str | None:
    text = "" if note is None else note.strip() if isinstance(note, str) else None
    if text is None or len(text) > MAX_NOTE:
        raise DomainError("validation_error", "A compaction note must be 1-2000 characters")
    return text or None


class SessionCommands:
    """The owner's ``/compact`` and ``/clear``."""

    def __init__(self, chat):
        self.chat = chat
        self._clearing = AgentLocks()

    @contextmanager
    def _writes(self, command):
        with self.chat.database.transaction(operation=f"native_chat.session_command.{command}") as uow:
            self.chat.runtime.application.ensure_writes_open(uow)
            yield uow

    def _part(self, name):
        return getattr(self.chat.runtime, name, None)

    def _blocked(self, agent_id) -> bool:
        blocked = getattr(self._part("compaction"), "blocked", None)
        return blocked is not None and blocked(agent_id)

    def _answer(self, row, started, waits=False) -> dict:
        return {"compaction": row and self.chat._compaction_view_for_row(row), "started": started, "waits_for_session": waits}

    def compact(self, principal_id, agent_id, expected_binding=None, note=None) -> dict:
        chat, opener = self.chat, self.chat.opener
        with chat.arbiter.locks(agent_id):
            profile, _ = chat._managed_session(principal_id, agent_id, expected_binding, pinned=False)
            with chat.database.read() as uow:
                watcher = agent_id in active_role_holders(uow.connection, WATCHER_ROLE)
            if watcher:
                raise DomainError("compaction_not_kept",
                                  "The Watcher keeps no handoff; each run starts fresh. Use New conversation to start over.")
            controller, handoff = self._part("compaction"), self._part("compaction_handoff")
            if handoff is None or not getattr(controller, "enabled", False):
                raise DomainError("compaction_off", "Qorqbot’s compaction is turned off on this installation.")
            note = _note(note)
            if self._blocked(agent_id):  # the request ends the block; no handoff is asked for
                opener.turn_on(agent_id)
                started = controller.exit_block(profile, note=note, wait=False)
                with chat.database.read() as uow:
                    row, _ = handoff.rows(uow, agent_id)
                chat.backend.wake()
                return self._answer(row, started)

            def current(uow):
                row, _ = handoff.rows(uow, agent_id)
                if _under_way(row):
                    return row, None
                chosen = selection.selected(uow.connection, agent_id)
                if chosen is None:
                    raise DomainError("not_found", "There is no selected conversation to compact")
                return None, chosen
            with chat.database.read() as uow:
                row, _ = current(uow)
            if row is not None:
                return self._answer(row, False)
            with self._writes("compact") as uow:
                row, chosen = current(uow)
                if row is not None:
                    return self._answer(row, False)
                caller = chat.runtime.application.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)
                identity, _ = handoff.ask(caller, uow, reason="owner",
                                          context={"session_id": chosen.conversation_id, "asks": 1, "note": note})
                store.bump(uow.connection, agent_id)
                row = uow.repository(TABLE).get(identity)
            opener.turn_on(agent_id)
            asleep = not opener._conversation(agent_id)
            if asleep:
                try:
                    opener.wake(profile, "compact")
                except DomainError:
                    LOG.info("Could not wake %s for its requested compaction; the request stays staged", agent_id, exc_info=True)
            chat.backend.wake()
        return self._answer(row, True, asleep)

    def clear(self, principal_id, agent_id, key, expected_binding=None) -> dict:
        """A repeated key returns its first result, also when its binding is stale by now."""
        chat, opener = self.chat, self.chat.opener
        with self._clearing(agent_id):
            with chat.arbiter.locks(agent_id):
                chat._managed_session(principal_id, agent_id, None, pinned=False)
                if not isinstance(key, str) or not 8 <= len(key) <= 120:
                    raise DomainError("validation_error", "An idempotency key of 8-120 characters is required")
                handoff = self._part("compaction_handoff")
                if handoff is None:
                    raise DomainError("managed_unavailable", "Qorqbot cannot run this agent's session right now")
                with chat.database.read() as uow:
                    done = uow.connection.execute(
                        f"SELECT id,opened_json FROM {TABLE} WHERE agent_id=? AND reason='clear' "
                        "AND json_extract(request_json,'$.key')=? ORDER BY requested_at DESC,id DESC LIMIT 1", (agent_id, key)).fetchone()
                if done is not None:
                    links = json.loads(done["opened_json"] or "{}")
                    return {"cleared": {"id": done["id"], "closed": links.get("closed"), "session": links.get("session")}}
                profile, _ = chat._managed_session(principal_id, agent_id, expected_binding, pinned=False)
                with chat.database.read() as uow:
                    waiting, _ = handoff.rows(uow, agent_id)
                    chosen = selection.selected(uow.connection, agent_id)
                if waiting is not None and self._blocked(agent_id) and not self._part("compaction").replacing(agent_id):
                    # Left behind by an attempt that never started; the clear ends the block.
                    compaction_opening.abandon(profile["workspace"], waiting["id"])
                elif _under_way(waiting) or compaction_opening.waiting(profile["workspace"], None):
                    raise DomainError("compaction_running", "A compaction is under way. Try again when it finishes.")
                running = opener._conversation(agent_id) or None
                closed = running or (chosen and chosen.conversation_id)
                opener.turn_on(agent_id)
            # Without the arbiter's lock: the observer needs it to bind the fresh session, which this waits for.
            fresh = opener.replace(profile, running, lambda: CLEAR_NOTICE, "clear:" + key)
            if fresh == closed:
                raise DomainError("not_replaced", "The cleared conversation was opened again", retryable=True)
            with self._writes("clear") as uow:
                row = handoff.cleared(uow, agent_id, key, closed, fresh)
                if handoff.release(uow, agent_id):
                    handoff.mark(uow, row["id"], attempt={"session": fresh})
                store.bump(uow.connection, agent_id)
            chat.backend.wake()
            return {"cleared": {"id": row["id"], "closed": closed, "session": fresh}}
