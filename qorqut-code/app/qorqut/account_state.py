"""What Qorqbot knows, in memory, about the owner's Claude Code and Codex accounts beyond what the clients store: whether a usage
limit was hit, and what the last account switch did.

This module saves nothing; the clients' own stored sign-in is the truth about who is signed in. Four things live here:

* **The limit of a product.** A usage limit belongs to the account, so one agent that hit it marks the whole product (``claude`` or
  ``codex``) as limited, for every agent on it. The mark ends at its reset time, when a turn on that product succeeds after the
  limited one, or when the account is switched. ``observe_turn`` is fed by the managed runtime from every agent's last turn.
* **The agents a limit stopped.** An agent whose last turn was refused is held: what arrives for it stays waiting until a turn of
  that agent gets through again (``held``, ``working``), because a client that refuses a turn has still taken the message. Only
  Qorqbot's own notice to carry on goes to it, when ``due`` names it. ``native_chat/usage_limits.py`` sends that notice, tells the
  owner, and keeps these records in a small file, so a restart of the service does not forget them.
* **The last switch.** ``record_switch`` / ``update_switch`` keep the account before and after a sign-in, when it happened and how
  many agents it restarted and told to continue.
* **The accounts as Settings reads them**, kept a short time (``clients_view``), so a Chat read that has to name the account does not
  ask the clients every time (Codex's status is a process).

The text the owner sees is the dashboard's. Times are ISO 8601 in UTC.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import threading
import time

PROVIDERS = ("claude", "codex")
CLIENTS_TTL = 30.0           # seconds Settings' view of the clients is reused by Chat
# A limit can end before the time the client named, so one stopped agent per product tries again this often.
TRY_AGAIN = timedelta(hours=1)
RETRY = timedelta(minutes=5)  # the least time between two tries of one agent
_lock = threading.RLock()
_limits: dict = {}           # provider -> {"turn_at": datetime, "resets_at": iso | None, "resets_text": str | None}
_ignore_before: dict = {}    # provider -> datetime: a turn that finished before it says nothing about the current account
_worked: dict = {}           # provider -> datetime: the success that ended its last mark; an older refusal does not set it again
_stopped: dict = {}          # agent id -> {"provider", "at": datetime, "resets_at", "resets_text", "held", "tried", "asked"}
_resumed: dict = {}          # provider -> datetime: when an agent a limit had stopped last got through again
_switches: dict = {}         # provider -> the last switch (see ``record_switch``)
_clients: dict = {}          # {"at": monotonic, "view": {...}}


def _moment(value):
    """A datetime in UTC from an ISO time, or None."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _now(now=None):
    return now or datetime.now(timezone.utc)


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# ---------------------------------------------------------------- the limit of a product

def observe_turn(provider, kind, resets_at, resets_text, finished_at, status, now=None, agent_id=None):
    """The last turn of one agent on ``provider`` ended at ``finished_at`` with ``status`` and ``kind`` (``usage_limit``, ``sign_in``
    or None). A limit marks the product (the newest turn wins); a turn that succeeded after the marked one ends the mark. A turn
    from before the account was last switched or cleared is not looked at. Safe to call again with the same turn.

    With ``agent_id`` the agent itself is held from its refused turn on, until a later turn of it ends any other way."""
    if provider not in PROVIDERS:
        return
    at = _moment(finished_at) or _now(now)
    with _lock:
        floor = _ignore_before.get(provider)
        if floor is not None and at <= floor:
            return
        current, stopped = _limits.get(provider), _stopped.get(agent_id)
        if kind == "usage_limit":
            resets_at = resets_at if isinstance(resets_at, str) else None
            resets_text = resets_text if isinstance(resets_text, str) else None
            worked = _worked.get(provider)
            if at >= current["turn_at"] if current is not None else worked is None or at > worked:
                _limits[provider] = {"turn_at": at, "resets_at": resets_at, "resets_text": resets_text}
            if agent_id is not None and (stopped is None or at > stopped["at"]):
                _stopped[agent_id] = {"provider": provider, "at": at, "resets_at": resets_at, "resets_text": resets_text,
                                      "held": True, "tried": None, "asked": False}
        else:
            if status == "completed" and current is not None and at > current["turn_at"]:
                del _limits[provider]
                _worked[provider] = at
            if stopped is not None and at > stopped["at"]:
                _release(stopped, at if status == "completed" else None)


def limit(provider, now=None) -> dict:
    """``{"reached", "resets_at", "resets_text"}`` of the product. A limit whose reset time has passed is over."""
    now = _now(now)
    with _lock:
        found = _limits.get(provider)
        if found is not None:
            ends = _moment(found["resets_at"])
            if ends is not None and now >= ends:
                del _limits[provider]
                found = None
    if found is None:
        return {"reached": False, "resets_at": None, "resets_text": None}
    return {"reached": True, "resets_at": found["resets_at"], "resets_text": found["resets_text"]}


def clear_limit(provider, now=None):
    """The account changed (or the owner says the limit is over): forget the mark, and every turn that finished up to now."""
    with _lock:
        _limits.pop(provider, None)
        for agent_id in [agent for agent, stopped in _stopped.items() if stopped["provider"] == provider]:
            del _stopped[agent_id]
        _ignore_before[provider] = _now(now)


# ---------------------------------------------------------------- the agents a limit stopped

def _release(stopped, at=None):
    """Under the lock. The record stays, so the same refused turn, reported again, does not hold the agent again."""
    if stopped["held"] and at is not None:
        _resumed[stopped["provider"]] = at
    stopped["held"] = False


def working(agent_id, turn_started_at, answered_at):
    """The model answered at ``answered_at`` in the turn that runs since ``turn_started_at``. When that turn began after the
    refused one, the agent works again and what waits may be given to it, before the turn has ended."""
    started, answered = _moment(turn_started_at), _moment(answered_at)
    with _lock:
        stopped = _stopped.get(agent_id)
        if stopped is not None and started and answered and answered >= started > stopped["at"]:
            _release(stopped, answered)


def held(agent_id) -> dict | None:
    """``{"provider", "resets_at", "resets_text"}`` while a usage limit stops this agent and no turn of it got through since:
    nothing is given to it now. None otherwise."""
    with _lock:
        item = _stopped.get(agent_id)
        return {key: item[key] for key in ("provider", "resets_at", "resets_text")} if item is not None and item["held"] else None


def release(agent_id):
    """The agent is not tried again (it is off or gone): once it is on again, what reaches it goes to it directly."""
    with _lock:
        if agent_id in _stopped:
            _release(_stopped[agent_id])


def ask(agent_id):
    """The owner wrote to the agent: a held one tries again now rather than at its next time."""
    with _lock:
        if agent_id in _stopped:
            _stopped[agent_id]["asked"] = True


def stopped(provider) -> list:
    """The refused turns of the agents held on ``provider``, oldest first: ``{"at", "resets_at", "resets_text"}``."""
    with _lock:
        found = [item for item in _stopped.values() if item["held"] and item["provider"] == provider]
        return [{key: item[key] for key in ("at", "resets_at", "resets_text")} for item in sorted(found, key=lambda item: item["at"])]


def resumed(provider):
    """When an agent a limit had stopped on ``provider`` last got through again, or None."""
    with _lock:
        return _resumed.get(provider)


def due(now=None) -> list:
    """The held agents to try now, each marked as tried. Per product one agent finds out whether the limit is over: once its
    reset time has passed, or every ``TRY_AGAIN`` before that. The others follow as soon as one got through; an agent the owner
    wrote to does not wait for them."""
    now, found = _now(now), []
    with _lock:
        for provider in PROVIDERS:
            waiting = {agent: item for agent, item in _stopped.items() if item["held"] and item["provider"] == provider}
            if not waiting:
                continue

            def last(item):
                return item["tried"] or item["at"]

            def over(item):
                ends = _moment(item["resets_at"])
                return ends is not None and item["at"] < ends <= now

            newest, through = max(map(last, waiting.values())), _resumed.get(provider)
            first = min(waiting, key=lambda agent: (not over(waiting[agent]), last(waiting[agent])))
            for agent, item in waiting.items():
                if item["tried"] is not None and now - item["tried"] < RETRY:
                    continue
                if (item["asked"] or (through is not None and through > item["at"])
                        or (agent == first and (over(item) or now - newest >= TRY_AGAIN))):
                    item["tried"], item["asked"] = now, False
                    found.append(agent)
    return found


def saved() -> dict:
    """The held agents as plain values, for ``restore`` after a restart of the service."""
    with _lock:
        return {agent: {"provider": item["provider"], "at": item["at"].isoformat(), "resets_at": item["resets_at"],
                        "resets_text": item["resets_text"]} for agent, item in _stopped.items() if item["held"]}


def restore(agents):
    for agent_id, item in agents.items():
        observe_turn(item.get("provider"), "usage_limit", item.get("resets_at"), item.get("resets_text"), item.get("at"), "error",
                     agent_id=agent_id)


# ---------------------------------------------------------------- the last switch

def record_switch(provider, *, previous_account, account, changed, state="restarting", now=None) -> dict:
    """A sign-in on ``provider`` finished: remember the account before and after and when. ``state`` is ``restarting`` while the
    agents are being restarted, then ``done`` (``update_switch``). ``changed`` is false when the same account signed in again."""
    clear_limit(provider, now)
    entry = {"at": _iso(_now(now)), "state": state, "previous_account": previous_account, "account": account,
             "changed": bool(changed), "restarted": 0, "continued": 0, "failed": 0}
    with _lock:
        _switches[provider] = entry
    return dict(entry)


def update_switch(provider, **fields):
    with _lock:
        entry = _switches.get(provider)
        if entry is not None:
            entry.update({key: value for key, value in fields.items() if key in entry})
            return dict(entry)
    return None


def switch(provider):
    """The last switch of ``provider`` as a new dict, or None when none happened since the service started."""
    with _lock:
        entry = _switches.get(provider)
        return dict(entry) if entry is not None else None


# ---------------------------------------------------------------- the accounts as Settings reads them

def remember_clients(view):
    """``owner_settings.agent_clients_view`` was just read: Chat may use it for a short time."""
    if isinstance(view, dict):
        with _lock:
            _clients.clear()
            _clients.update({"at": time.monotonic(), "view": view})


def forget_clients():
    """A sign-in changed: the next read of the clients is a fresh one."""
    with _lock:
        _clients.clear()


def clients_view(loader=None):
    """The newest view of the clients that is younger than ``CLIENTS_TTL``, else a fresh one (``loader``, default
    ``owner_settings.agent_clients_view``). ``{}`` when it cannot be read."""
    with _lock:
        if _clients and time.monotonic() - _clients["at"] < CLIENTS_TTL:
            return _clients["view"]
    try:
        if loader is None:
            from qorqut import owner_settings
            loader = owner_settings.agent_clients_view
        view = loader()
    except Exception:  # noqa: BLE001 - a notice without the account is still a notice
        return {}
    remember_clients(view)
    return view if isinstance(view, dict) else {}


def other(provider):
    return "codex" if provider == "claude" else "claude"


def problem(provider, kind, resets_at, resets_text, loader=None) -> dict:
    """The notice Chat shows in every chat of an agent on ``provider`` whose last turn ended in ``kind`` (``usage_limit`` or
    ``sign_in``): ``{kind, provider, resets_at, resets_text, account: {email, plan} | None, other_provider: {id, ready}}``.
    ``resets_at`` is the product's own when it is limited (the longest known), else the turn's."""
    view = clients_view(loader)
    row = view.get(provider) if isinstance(view.get(provider), dict) else {}
    account = row.get("account") if isinstance(row.get("account"), dict) else None
    shown = {"email": account.get("email"), "plan": account.get("plan")} if account and row.get("signed_in") else None
    rival = view.get(other(provider)) if isinstance(view.get(other(provider)), dict) else {}
    marked = limit(provider)
    if kind == "usage_limit" and marked["reached"]:
        resets_at, resets_text = marked["resets_at"] or resets_at, marked["resets_text"] or resets_text
    return {"kind": kind, "provider": provider, "resets_at": resets_at, "resets_text": resets_text, "account": shown,
            "other_provider": {"id": other(provider), "ready": bool(rival.get("installed") and rival.get("signed_in"))}}


def reset_for_tests():
    with _lock:
        for table in (_limits, _ignore_before, _worked, _stopped, _resumed):
            table.clear()
        _switches.clear()
        _clients.clear()
