"""While a product is at its usage limit its agents' inputs wait (``managed`` adapter). ``step`` lets the agents that are due carry on;
``apply`` tells the owner once when a limit is reached and once when work goes on. The state file keeps both over a restart."""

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
from .contracts import parse_time

LOG = logging.getLogger(__name__)
STATE_FILE = "usage-limits.json"
NAMESPACE = uuid.UUID("0c0a7f0e-5a86-4f0b-9d5e-6a1f2f0f7b43")
UNKNOWN_END = timedelta(days=1)  # how long a limit without a named end counts as the same one
SAME_END = timedelta(hours=1)  # clients word the end of one limit slightly differently
SETTLE = timedelta(minutes=3)  # from the first agent that got through until the owner is told
SEND_SECONDS = 45.0
CARRY_ON = ("<qorqut-limit-notice>\nA usage limit stopped you. Messages above that you have not handled are still open: handle them, "
            "and carry on with what you were doing. This notice needs no other reply.\n</qorqut-limit-notice>")


def until(item) -> str:
    """In the owner's time zone, or in the client's own words."""
    ends = parse_time(item["resets_at"])
    if ends is None:
        return f" until {item['resets_text']}" if item["resets_text"] else ""
    local = ends.astimezone(ZoneInfo(zone_name()))
    return f" until {local:%a, %b} {local.day} at {local.hour % 12 or 12}:{local:%M} {'AM' if local.hour < 12 else 'PM'}"


def same(told, item) -> bool:
    """Whether the refused turn ``item`` ran into the limit the owner was ``told`` about."""
    if told is None:
        return False
    ends, named = parse_time(told["resets_at"]), parse_time(item["resets_at"])
    if ends is None:
        return item["at"] < parse_time(told["at"]) + UNKNOWN_END
    return item["at"] < ends and (named is None or named <= ends + SAME_END)


class UsageLimits:
    """``told``: by provider ``{"at", "resets_at", "id", "open"}``, None until the file was read. ``written``: the file's text."""

    def __init__(self, chat, *, clock=None):
        self.chat, self.clock = chat, clock or (lambda: datetime.now(timezone.utc))
        self.told = self.written = None

    @property
    def folder(self):
        return self.chat.runtime.paths.runtime

    def _load(self):
        if self.told is None:
            told = {}
            try:
                self.written = (self.folder / STATE_FILE).read_text()
                saved = json.loads(self.written)
                account_state.restore(saved["held"])
                told = saved["told"]
            except FileNotFoundError:
                pass
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                LOG.warning("The saved usage limits could not be read", exc_info=True)
            self.told = told

    def _save(self):
        held = account_state.saved()
        text = json.dumps({"told": self.told, "held": held}, sort_keys=True)
        if text != self.written and (self.told or held or self.written is not None):
            self.folder.mkdir(parents=True, exist_ok=True)
            private_files.replace_entry(self.folder, STATE_FILE, text.encode(), mode=0o600, prefix=".usage-limits-", chmod=False)
            self.written = text

    # ----- the agents

    def step(self):
        chat = self.chat
        if chat.managed is not None and not mode.is_terminal(chat.runtime.paths):
            self._load()
            for agent_id in account_state.due(self.clock()):
                chat.session_work.later("limit-over", functools.partial(self._carry_on, agent_id))

    def _carry_on(self, agent_id):
        """Nothing is lost when the limit still stands: the turn is refused, the agent stays held, and it is tried again."""
        opener, managed = self.chat.opener, self.chat.managed
        try:
            with self.chat.database.read() as uow:
                profile = store.active_profile(uow.connection, agent_id, self.chat.runtime.paths)
            if profile is None or not opener.wakeable(agent_id):
                account_state.release(agent_id)
            elif profile_role(profile) != WATCHER_ROLE and managed.snapshot(agent_id).get("phase") not in hosts.WORKING:
                # The Watcher's own runs start it again.
                key = f"limit:{uuid.uuid4().hex}"
                if managed.handle(agent_id) is None:
                    opener.restart(profile, CARRY_ON, key)
                else:
                    message_uuid = managed.first_message_uuid(agent_id, key, CARRY_ON)
                    managed.send_first(agent_id, CARRY_ON, message_uuid, time.monotonic() + SEND_SECONDS)
        except Exception as error:
            LOG.log(logging.INFO if isinstance(error, DomainError) else logging.WARNING,
                    "%s was not told to carry on after the usage limit", agent_id, exc_info=True)

    # ----- the owner

    def apply(self, uow):
        self._load()
        for provider in account_state.PROVIDERS:
            self._tell(uow, provider)
        self._save()

    def _tell(self, uow, provider):
        told, name, now = self.told.get(provider), clients.NAMES[provider], self.clock()
        stopped, resumed = account_state.stopped(provider), account_state.resumed(provider)
        for item in reversed(stopped):
            if not same(told, item) and (item["resets_at"] is None or parse_time(item["resets_at"]) > now):
                at = item["at"].isoformat()
                identity = self._say(uow, told, f"{provider}|{at}|reached", f"{name} has reached its usage limit{until(item)}. Its "
                                     "agents wait; what comes in stays open and is handled afterwards.")
                if identity is not None:
                    self.told[provider] = {"at": at, "resets_at": item["resets_at"], "id": identity, "open": True}
                return
        if told is None or not told["open"]:
            return
        if not stopped or resumed is not None and resumed > stopped[-1]["at"] and now - resumed >= SETTLE:
            # With nobody held and nobody through, the owner changed the account, and Settings says how that went.
            through = resumed is not None and resumed > parse_time(told["at"])
            text = f"{name} works again. Its agents carry on with what waited." if through else None
            if self._say(uow, told, f"{provider}|{told['at']}|over", text) is not None:
                self.told[provider] = {**told, "open": False}

    def _say(self, uow, told, key, text) -> str | None:
        """Replace the open reminder by one with ``text``, or by none; its id, or None without an owner to tell."""
        installation = uow.repository("installation").get("service")
        owner = installation and installation["owner_principal_id"]
        if not owner or not is_active_installation_owner(uow, owner, "human"):
            return None
        reminders = self.chat.runtime.reminders
        ctx = reminders.app.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow)
        if told is not None and told["open"]:
            earlier = reminders.load(uow, told["id"])
            if earlier is not None and earlier["sched_status"] != "ended":
                reminders.cancel(uow, ctx, told["id"])
        identity, now = str(uuid.uuid5(NAMESPACE, key)), reminders.clock()
        if text is not None and reminders.load(uow, identity) is None:
            reminders.create(uow, ctx, {"id": identity, "text": text, "time_critical": True},
                             {"kind": "once", "at": timing.stamp(now + timedelta(seconds=2))}, now=now)
        return identity
