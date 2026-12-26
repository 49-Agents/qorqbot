"""What follows a change of account. Both are the owner's own actions, so a running turn is not protected."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging

from qorqut_operations.contracts import DomainError

from qorqut import account_state
from qorqut.managed_runtime import clients as table, mode, options as stored

from . import launch_options, store

LOG = logging.getLogger(__name__)
WORKERS = 3  # sessions restarted at the same time
PROBLEM_KINDS = ("usage_limit", "sign_in")
MOVED = ("<qorqut-account-notice>\nThis is a new conversation: the earlier one stays in the chat history but is not in front of you. "
         "Carry on with your work from your tasks and records. This notice needs no other reply.\n</qorqut-account-notice>")


def restart_session(chat, profile, key, after) -> bool:
    """Whether the session came back; a failure is only logged. ``after``: what happened, for that line."""
    try:
        chat.opener.restart(profile, None, key)
        return True
    except Exception as error:
        LOG.log(logging.INFO if isinstance(error, DomainError) else logging.WARNING, "The session of %s was not restarted after %s",
                profile["agent_id"], after, exc_info=True)
        return False


class AccountSwitch:
    def __init__(self, chat):
        self.chat = chat

    @property
    def managed(self):
        return self.chat.managed

    def after_sign_in(self, provider, entry):
        counts = self.restart_product(provider, entry["at"])
        account_state.update_switch(provider, state="done", **counts)

    def _product(self, agent_id) -> str | None:
        """None for a session that cannot be verified, which is left alone."""
        try:
            host = self.managed.handle(agent_id)
            client = None if host is None else host.record.get("client")
        except Exception:
            return None
        return client if table.known(client) else table.CLAUDE

    def _problem(self, agent_id):
        try:
            return self.managed.snapshot(agent_id).get("turn_error_kind")
        except Exception:
            return None

    def sessions_of(self, provider) -> list:
        """``(profile, what went wrong in its last turn, or None)`` of every open session on ``provider``."""
        if self.managed is None or mode.is_terminal(self.chat.runtime.paths):
            return []
        found = []
        for agent_id in [item["agent_id"] for item in self.managed.running_hosts()]:
            if self._product(agent_id) == provider:
                with self.chat.database.read() as uow:
                    profile = store.active_profile(uow.connection, agent_id, self.chat.runtime.paths)
                if profile is not None:
                    found.append((profile, self._problem(agent_id)))
        return found

    def restart_product(self, provider, key) -> dict:
        """``continued`` counts the restarted ones whose last turn had failed on the account."""
        counts = dict.fromkeys(("restarted", "continued", "failed"), 0)
        sessions = self.sessions_of(provider)
        if sessions:
            def restart(item):
                return restart_session(self.chat, item[0], f"account:{provider}:{key}", "the sign-in")
            with ThreadPoolExecutor(WORKERS, thread_name_prefix="account-restart") as pool:
                # ``carry``: a stop that begins now waits for all of them.
                for (_, problem), restarted in zip(sessions, pool.map(self.chat.session_work.carry(restart), sessions)):
                    counts["restarted" if restarted else "failed"] += 1
                    counts["continued"] += restarted and problem in PROBLEM_KINDS
                    account_state.update_switch(provider, **counts)
        return counts

    def use_other_product(self, principal_id, agent_id, client=None) -> dict:
        """The other client cannot resume the conversation, so an open session is replaced by a fresh one that is told so."""
        chat, runtime = self.chat, self.chat.runtime
        with chat.database.read() as uow:
            profile = chat._target(uow, principal_id, agent_id)
        if mode.is_terminal(runtime.paths):
            raise DomainError("validation_error", "Only Claude Code agents can run in terminals.")
        ready = stored.ready_function()
        previous = stored.effective_client(runtime.paths, agent_id, profile, ready)
        target = account_state.other(previous) if client is None else client
        if not table.known(target):
            raise DomainError("validation_error", "Choose claude or codex")
        if target == previous:
            raise DomainError("validation_error", f"This agent already uses {table.NAMES[target]}.")
        if not ready(target):
            raise DomainError("cli_not_signed_in", f"{table.NAMES[target]} isn't installed and signed in yet. Do that under "
                                                   "Settings > Agents first.")

        def move():
            launch_options.change(chat, runtime, principal_id, agent_id, {"client": target}, ready=ready)
        was_open = launch_options.session_open(self.managed, agent_id)
        if was_open:
            chat.opener.restart(profile, MOVED, f"account-move:{target}:{agent_id}", between=move)
        else:
            move()
        return {**launch_options.view(chat, runtime, principal_id, agent_id, ready=ready), "previous_client": previous,
                "restarted": was_open, "continued": was_open}
