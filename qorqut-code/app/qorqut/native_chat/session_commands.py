"""The owner's ``/compact`` and ``/clear`` actions for a managed Chat session."""

from __future__ import annotations

import json
import logging
import threading

from qorqut_operations.contracts import DomainError
from qorqut.agents.global_scope import active_role_holders
from qorqut.agents.roles import WATCHER_ROLE
from qorqut.bootstrap import compaction_opening
from qorqut.composition.compactions import TABLE

from . import selection, store

LOG = logging.getLogger(__name__)

CLEAR_NOTICE = ("<qorqut-clear-notice>\nThe owner cleared your conversation. This is a fresh one: nothing of the earlier conversation is "
                "carried over, and your instructions are loaded as usual. Carry on from your Tasks, Todo and inbox. This notice "
                "needs no reply.\n</qorqut-clear-notice>")
COMPACTION_OFF = ("compaction_off", "Qorqbot’s compaction is turned off on this installation.")
COMPACTION_RUNNING = ("compaction_running", "A compaction is under way. Try again when it finishes.")
REASONS = ("context", "owner")
WATCHER_NOT_KEPT = ("compaction_not_kept",
                    "The Watcher keeps no handoff; each run starts fresh. Use New conversation to start over.")


class SessionCommands:
    """Facade attached to ``NativeChat`` like ``AccountSwitch``; owns the locked session replacement operations."""

    def __init__(self, chat):
        self.chat = chat
        self._clear_guards_lock = threading.Lock()
        self._clear_guards = {}

    def compact(self, principal_id, agent_id, expected_binding=None, note=None) -> dict:
        chat = self.chat
        with chat.arbiter.locks(agent_id):
            profile, _ = chat._managed_session(principal_id, agent_id, expected_binding, pinned=False)
            with chat.database.read() as uow:
                if agent_id in active_role_holders(uow.connection, WATCHER_ROLE):
                    raise DomainError(*WATCHER_NOT_KEPT)
            controller = getattr(chat.runtime, "compaction", None)
            handoff = getattr(chat.runtime, "compaction_handoff", None)
            if controller is None or not getattr(controller, "enabled", False) or handoff is None:
                raise DomainError(*COMPACTION_OFF)
            note = self._note(note)
            if self._blocked(agent_id):
                # No handoff is asked for: the request ends the block, with the owner's note in the opening.
                chat.opener.turn_on(agent_id)
                started = controller.exit_block(profile, note=note, wait=False)
                with chat.database.read() as uow:
                    waiting, _ = handoff.rows(uow, agent_id)
                chat.backend.wake()
                return {"compaction": waiting and self._compaction_view(waiting), "started": started, "waits_for_session": False}
            with chat.database.read() as uow:
                waiting, _ = handoff.rows(uow, agent_id)
                if waiting is not None and waiting["reason"] in REASONS:
                    result = self._compaction_view(waiting)
                    return {"compaction": result, "started": False, "waits_for_session": False}
                chosen = selection.selected(uow.connection, agent_id)
            if chosen is None:
                raise DomainError("not_found", "There is no selected conversation to compact")

            with chat.database.transaction(operation="native_chat.session_command.compact") as uow:
                chat.runtime.application.ensure_writes_open(uow)
                waiting, _ = handoff.rows(uow, agent_id)
                if waiting is not None and waiting["reason"] in REASONS:
                    result = self._compaction_view(waiting)
                    return {"compaction": result, "started": False, "waits_for_session": False}
                chosen = selection.selected(uow.connection, agent_id)
                if chosen is None:
                    raise DomainError("not_found", "There is no selected conversation to compact")
                context = {"session_id": chosen.conversation_id, "asks": 1, "note": note}
                ctx = chat.runtime.application.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)
                identity, _ = handoff.ask(ctx, uow, reason="owner", context=context)
                store.bump(uow.connection, agent_id)
                row = uow.repository(TABLE).get(identity)

            chat.opener.turn_on(agent_id)
            waits_for_session = not bool(chat.opener._conversation(agent_id))
            if waits_for_session:
                try:
                    chat.opener.wake(profile, "compact")
                except DomainError:
                    LOG.info("Could not wake %s for its requested compaction; the request stays staged", agent_id,
                             exc_info=True)
            chat.backend.wake()
        return {"compaction": self._compaction_view(row), "started": True,
                "waits_for_session": waits_for_session}

    def _blocked(self, agent_id) -> bool:
        blocked = getattr(getattr(self.chat.runtime, "compaction", None), "blocked", None)
        return blocked is not None and blocked(agent_id)

    def clear(self, principal_id, agent_id, key, expected_binding=None) -> dict:
        with self._clear_guard(agent_id):
            return self._clear_once(principal_id, agent_id, key, expected_binding)

    def _clear_guard(self, agent_id):
        with self._clear_guards_lock:
            return self._clear_guards.setdefault(agent_id, threading.Lock())

    def _clear_once(self, principal_id, agent_id, key, expected_binding):
        chat = self.chat
        with chat.arbiter.locks(agent_id):
            # Authorize the exact owner and installation mode first. A retry of an already-recorded key then returns its first
            # result even when the fresh conversation has made its original binding stale.
            profile, _ = chat._managed_session(principal_id, agent_id, None, pinned=False)
            if not isinstance(key, str) or not 8 <= len(key) <= 120:
                raise DomainError("validation_error", "An idempotency key of 8-120 characters is required")
            handoff = getattr(chat.runtime, "compaction_handoff", None)
            if handoff is None:
                raise DomainError("managed_unavailable", "Qorqbot cannot run this agent's session right now")
            with chat.database.read() as uow:
                found = uow.connection.execute(
                    f"SELECT id,opened_json FROM {TABLE} WHERE agent_id=? AND reason='clear' "
                    "AND json_extract(request_json,'$.key')=? ORDER BY requested_at DESC,id DESC LIMIT 1",
                    (agent_id, key)).fetchone()
                if found is not None:
                    opened = json.loads(found["opened_json"] or "{}")
                    return {"cleared": {"id": found["id"], "closed": opened.get("closed"), "session": opened.get("session")}}
            profile, _ = chat._managed_session(principal_id, agent_id, expected_binding, pinned=False)
            with chat.database.read() as uow:
                waiting, _ = handoff.rows(uow, agent_id)
            # A blocked agent may hold what an attempt that never started left behind; /clear ends the block over it.
            stuck = self._blocked(agent_id) and not chat.runtime.compaction.replacing(agent_id)
            if stuck and waiting is not None:
                compaction_opening.abandon(profile["workspace"], waiting["id"])
            elif (waiting is not None and waiting["reason"] in REASONS) or compaction_opening.waiting(profile["workspace"], None):
                raise DomainError(*COMPACTION_RUNNING)

            with chat.database.read() as uow:
                chosen = selection.selected(uow.connection, agent_id)
            closing = chat.opener._conversation(agent_id) or None
            closed = closing or (chosen.conversation_id if chosen is not None else None)
            chat.opener.turn_on(agent_id)

        # Replacing waits for the new session's observer to bind. That observer needs the arbiter lock, so the per-agent clear
        # guard serializes clear retries while the arbiter lock is released for the open.
        fresh = chat.opener.replace(profile, closing, lambda: CLEAR_NOTICE, "clear:" + key)
        if fresh == closed:
            raise DomainError("not_replaced", "The cleared conversation was opened again", retryable=True)
        with chat.database.transaction(operation="native_chat.session_command.clear") as uow:
            chat.runtime.application.ensure_writes_open(uow)
            row = handoff.cleared(uow, agent_id, key, closed, fresh)
            if handoff.release(uow, agent_id):
                handoff.mark(uow, row["id"], attempt={"session": fresh})
            store.bump(uow.connection, agent_id)
        chat.backend.wake()
        return {"cleared": {"id": row["id"], "closed": closed, "session": fresh}}

    @staticmethod
    def _note(note):
        if note is None:
            return None
        if not isinstance(note, str):
            raise DomainError("validation_error", "A compaction note must be 1-2000 characters")
        note = note.strip()
        if len(note) > 2000:
            raise DomainError("validation_error", "A compaction note must be 1-2000 characters")
        return note or None

    def _compaction_view(self, row):
        return self.chat._compaction_view_for_row(row)
