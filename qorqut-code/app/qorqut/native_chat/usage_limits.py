"""What Qorqbot does while a product (Claude Code, Codex) is at its usage limit: it tells the owner once, holds what arrives for
the stopped agents, and lets them carry on afterwards.

``account_state`` knows which agents a limit stopped and until when; the ``managed`` adapter leaves every input of such an agent
waiting. Two passes work from that:

* ``step`` (the native Chat backend's pass) sends an agent that is ``due`` one notice to carry on. It is Qorqbot's own text, so
  nothing is lost when the limit still stands: the turn is refused and the agent stays held. When it gets through, the waiting
  inputs follow by themselves.
* ``apply`` (the inbox reconcile pass) tells the owner with two reminders per limit, one when it is reached and one when work goes
  on. Reminders reach the owner's transport (Telegram) and the dashboard without any model.

A limit is the same one until the time its client named, whatever other agents run into it. What was told and which agents are
held is kept in a small private file, so a restart of the service repeats nothing and forgets nobody."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import functools
import json
import logging
import time
import uuid
from zoneinfo import ZoneInfo

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from qorqut import account_state
from qorqut.agents.roles import WATCHER_ROLE, profile_role
from qorqut.experience.runs import zone_name
from qorqut.managed_runtime import clients, manager as hosts, mode
from qorqut.management.identity import is_active_installation_owner
from qorqut.reminders import timing
from . import store

LOG = logging.getLogger(__name__)

STATE_FILE = "usage-limits.json"
NAMESPACE = uuid.UUID("0c0a7f0e-5a86-4f0b-9d5e-6a1f2f0f7b43")
UNKNOWN_END = timedelta(days=1)      # how long a limit whose end the client did not name counts as the same one
SAME_END = timedelta(hours=1)        # clients word the end of one limit slightly differently
SETTLE = timedelta(minutes=3)        # after the first agent got through, the others are tried before the owner is told
CARRY_ON = ("<qorqut-limit-notice>\nA usage limit stopped you. Messages above that you have not handled are still open: handle them, "
            "and carry on with what you were doing. This notice needs no other reply.\n</qorqut-limit-notice>")


def _time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def until(item) -> str:
    """`` until Tue, Dec 23 at 7:00 PM`` in the owner's time zone, the client's own words, or nothing."""
    ends = _time(item["resets_at"])
    if ends is None:
        return f" until {item['resets_text']}" if item["resets_text"] else ""
    local = ends.astimezone(ZoneInfo(zone_name()))
    return f" until {local:%a, %b} {local.day} at {local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def same(told, item) -> bool:
    """Whether the refused turn ``item`` ran into the limit the owner was told about."""
    if told is None:
        return False
    ends, named = _time(told["resets_at"]), _time(item["resets_at"])
    return item["at"] < (ends or _time(told["at"]) + UNKNOWN_END) and (ends is None or named is None or named <= ends + SAME_END)


class UsageLimits:
    def __init__(self, chat, *, clock=None):
        self.chat = chat
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.told = None                 # provider -> {"at", "resets_at", "id", "open"}; None until the file was read
        self.written = None

    # ----- the file ----------------------------------------------------------------------------------------------------

    @property
    def folder(self):
        return self.chat.runtime.paths.runtime

    def _load(self):
        if self.told is not None:
            return
        try:
            self.written = (self.folder / STATE_FILE).read_text()
            saved = json.loads(self.written)
            account_state.restore(saved["held"])
            self.told = saved["told"]
        except FileNotFoundError:
            self.told = {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            LOG.warning("The saved usage limits could not be read", exc_info=True)
            self.told = {}

    def _save(self):
        text = json.dumps({"told": self.told, "held": account_state.saved()}, sort_keys=True)
        if text == self.written or (self.written is None and not self.told and not account_state.saved()):
            return
        self.folder.mkdir(parents=True, exist_ok=True)
        private_files.replace_entry(self.folder, STATE_FILE, text.encode(), mode=0o600, prefix=".usage-limits-", chmod=False)
        self.written = text

    # ----- the agents --------------------------------------------------------------------------------------------------

    def step(self):
        """Send the notice to carry on to every held agent that is due. Never a wait: each send is counted work of its own."""
        if self.chat.managed is None or mode.is_terminal(self.chat.runtime.paths):
            return
        self._load()
        for agent_id in account_state.due(self.clock()):
            self.chat.session_work.later("limit-over", functools.partial(self._carry_on, agent_id))

    def _carry_on(self, agent_id):
        chat, managed = self.chat, self.chat.managed
        try:
            with chat.database.read() as uow:
                profile = store.active_profile(uow.connection, agent_id, chat.runtime.paths)
            if profile is None or not chat.opener.wakeable(agent_id):
                account_state.release(agent_id)
                return
            if profile_role(profile) == WATCHER_ROLE or managed.snapshot(agent_id).get("phase") in hosts.WORKING:
                return                   # the Watcher's own runs start it again (``watcher/runs.py``)
            key = f"limit:{uuid.uuid4().hex}"
            if managed.handle(agent_id) is None:
                chat.opener.restart(profile, CARRY_ON, key)
            else:
                managed.send_first(agent_id, CARRY_ON, managed.first_message_uuid(agent_id, key, CARRY_ON), time.monotonic() + 45.0)
        except DomainError:
            LOG.info("%s was not told to carry on after the usage limit", agent_id, exc_info=True)
        except Exception:  # noqa: BLE001 - it is tried again (``account_state.RETRY``)
            LOG.warning("%s was not told to carry on after the usage limit", agent_id, exc_info=True)

    # ----- the owner ---------------------------------------------------------------------------------------------------

    def apply(self, uow):
        self._load()
        for provider in account_state.PROVIDERS:
            self._tell(uow, provider)
        self._save()

    def _tell(self, uow, provider):
        told, stopped, resumed = self.told.get(provider), account_state.stopped(provider), account_state.resumed(provider)
        now, name = self.clock(), clients.NAMES[provider]
        new = next((item for item in reversed(stopped) if not same(told, item)
                    and (item["resets_at"] is None or _time(item["resets_at"]) > now)), None)
        if new is not None:
            at = new["at"].isoformat()
            text = f"{name} has reached its usage limit{until(new)}. Its agents wait; what comes in stays open and is handled afterwards."
            identity = self._say(uow, told, text, f"{provider}|{at}|reached")
            if identity is not None:
                self.told[provider] = {"at": at, "resets_at": new["resets_at"], "id": identity, "open": True}
        elif told is not None and told["open"] and (
                not stopped or (resumed is not None and resumed > stopped[-1]["at"] and now - resumed >= SETTLE)):
            # Nobody got through but nobody is held either: the owner changed the account, and Settings says how that went.
            goes_on = resumed is not None and resumed > _time(told["at"])
            text = f"{name} works again. Its agents carry on with what waited." if goes_on else None
            if self._say(uow, told, text, f"{provider}|{told['at']}|over") is not None:
                self.told[provider] = {**told, "open": False}

    def _say(self, uow, told, text, key):
        """Withdraw the reminder of the limit told before and make the next one; its id, or None without an owner to tell."""
        installation = uow.repository("installation").get("service")
        owner = installation and installation["owner_principal_id"]
        if not owner or not is_active_installation_owner(uow, owner, "human"):
            return None
        service = self.chat.runtime.reminders
        ctx = service.app.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow)
        earlier = service.load(uow, told["id"]) if told is not None and told["open"] else None
        if earlier is not None and earlier["sched_status"] != "ended":
            service.cancel(uow, ctx, told["id"])
        identity, now = str(uuid.uuid5(NAMESPACE, key)), service.clock()
        if text is not None and service.load(uow, identity) is None:
            service.create(uow, ctx, {"id": identity, "text": text, "time_critical": True},
                           {"kind": "once", "at": timing.stamp(now + timedelta(seconds=2))}, now=now)
        return identity


__all__ = ["CARRY_ON", "UsageLimits", "same", "until"]
