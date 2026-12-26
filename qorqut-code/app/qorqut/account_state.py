from __future__ import annotations

from datetime import datetime, timedelta, timezone
import threading
import time

PROVIDERS = ("claude", "codex")
CLIENTS_TTL = 30.0  # seconds
TRY_AGAIN = timedelta(hours=1)  # a limit can end early, so one held agent per product retries this often
RETRY = timedelta(minutes=5)  # least time between two tries of one agent
_RESET = ("resets_at", "resets_text")
_lock = threading.RLock()
_limits: dict = {}  # provider -> {"turn_at", "resets_at", "resets_text"}
_ignore_before: dict = {}  # provider -> turns finished by then concern an earlier account
_worked: dict = {}  # provider -> the success that ended the last mark; older refusals do not set it again
_stopped: dict = {}  # agent id -> its last refused turn and retry state
_resumed: dict = {}  # provider -> when a held agent last got through
_switches: dict = {}
_clients: dict = {}  # "at" (monotonic), "view"


def _moment(value):
    if isinstance(value, str) and value:
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _now(now=None):
    return now or datetime.now(timezone.utc)


def _pick(item, *keys):
    return {key: item[key] for key in keys}


def observe_turn(provider, kind, resets_at, resets_text, finished_at, status, now=None, agent_id=None):
    """One agent's last turn (`kind`: usage_limit, sign_in or None). Repeating a turn changes nothing.

    With `agent_id` a refused agent is held until a later turn of it ends any other way."""
    if provider not in PROVIDERS:
        return
    at = _moment(finished_at) or _now(now)
    with _lock:
        if provider in _ignore_before and at <= _ignore_before[provider]:
            return
        mark, stop = _limits.get(provider), _stopped.get(agent_id)
        if kind == "usage_limit":
            reset = {key: value if isinstance(value, str) else None
                     for key, value in zip(_RESET, (resets_at, resets_text))}
            if at >= mark["turn_at"] if mark else provider not in _worked or at > _worked[provider]:
                _limits[provider] = {"turn_at": at, **reset}
            if agent_id is not None and (stop is None or at > stop["at"]):
                _stopped[agent_id] = {"provider": provider, "at": at, **reset,
                                      "held": True, "tried": None, "asked": False}
            return
        completed = status == "completed"
        if completed and mark and at > mark["turn_at"]:
            del _limits[provider]
            _worked[provider] = at
        if stop and at > stop["at"]:
            _release(stop, at if completed else None)


def limit(provider, now=None) -> dict:
    now = _now(now)
    with _lock:
        mark = _limits.get(provider)
        ends = mark and _moment(mark["resets_at"])
        if ends and now >= ends:
            del _limits[provider]
            mark = None
    return {"reached": bool(mark), **(_pick(mark, *_RESET) if mark else dict.fromkeys(_RESET))}


def clear_limit(provider, now=None):
    with _lock:
        _limits.pop(provider, None)
        for agent_id, stop in list(_stopped.items()):
            if stop["provider"] == provider:
                del _stopped[agent_id]
        _ignore_before[provider] = _now(now)


def _release(stopped, at=None):
    # the record stays, so the same refused turn reported again does not hold the agent again
    if stopped["held"] and at is not None:
        _resumed[stopped["provider"]] = at
    stopped["held"] = False


def working(agent_id, turn_started_at, answered_at):
    """An answer in a turn that began after the refused one frees the agent before that turn ends."""
    started, answered = _moment(turn_started_at), _moment(answered_at)
    with _lock:
        stop = _stopped.get(agent_id)
        if stop and started and answered and answered >= started > stop["at"]:
            _release(stop, answered)


def held(agent_id) -> dict | None:
    with _lock:
        stop = _stopped.get(agent_id)
        return _pick(stop, "provider", *_RESET) if stop and stop["held"] else None


def release(agent_id):
    with _lock:
        if agent_id in _stopped:
            _release(_stopped[agent_id])


def ask(agent_id):
    with _lock:
        if agent_id in _stopped:
            _stopped[agent_id]["asked"] = True


def _held_on(provider):
    return {agent: stop for agent, stop in _stopped.items() if stop["held"] and stop["provider"] == provider}


def stopped(provider) -> list:
    with _lock:
        ordered = sorted(_held_on(provider).values(), key=lambda stop: stop["at"])
        return [_pick(stop, "at", *_RESET) for stop in ordered]


def resumed(provider):
    with _lock:
        return _resumed.get(provider)


def due(now=None) -> list:
    """Held agents to try now, marked as tried.

    Per product one agent probes (at its reset time, else every TRY_AGAIN); the rest follow once one got through."""
    now, found = _now(now), []
    with _lock:
        for provider in PROVIDERS:
            waiting = _held_on(provider)
            if not waiting:
                continue
            last = {agent: stop["tried"] or stop["at"] for agent, stop in waiting.items()}
            over = {agent: bool((ends := _moment(stop["resets_at"])) and stop["at"] < ends <= now)
                    for agent, stop in waiting.items()}
            prober = min(waiting, key=lambda agent: (not over[agent], last[agent]))
            quiet = now - max(last.values()) >= TRY_AGAIN
            through = _resumed.get(provider)
            for agent, stop in waiting.items():
                if stop["tried"] is not None and now - stop["tried"] < RETRY:
                    continue
                if stop["asked"] or (through and through > stop["at"]) or (agent == prober and (over[agent] or quiet)):
                    stop.update(tried=now, asked=False)
                    found.append(agent)
    return found


def saved() -> dict:
    with _lock:
        return {agent: {"provider": stop["provider"], "at": stop["at"].isoformat(), **_pick(stop, *_RESET)}
                for agent, stop in _stopped.items() if stop["held"]}


def restore(agents):
    for agent_id, item in agents.items():
        observe_turn(item.get("provider"), "usage_limit", *map(item.get, (*_RESET, "at")), "error", agent_id=agent_id)


def record_switch(provider, *, previous_account, account, changed, state="restarting", now=None) -> dict:
    clear_limit(provider, now)
    at = _now(now).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    entry = {"at": at, "state": state, "previous_account": previous_account, "account": account,
             "changed": bool(changed), "restarted": 0, "continued": 0, "failed": 0}
    with _lock:
        _switches[provider] = entry
    return dict(entry)


def update_switch(provider, **fields):
    with _lock:
        entry = _switches.get(provider)
        if entry is None:
            return None
        entry.update((key, value) for key, value in fields.items() if key in entry)
        return dict(entry)


def switch(provider):
    with _lock:
        return dict(_switches[provider]) if provider in _switches else None


def remember_clients(view):
    if isinstance(view, dict):
        with _lock:
            _clients.update(at=time.monotonic(), view=view)


def forget_clients():
    with _lock:
        _clients.clear()


def clients_view(loader=None):
    """A view at most CLIENTS_TTL old (Codex's status is a process); `{}` when it cannot be read."""
    with _lock:
        if _clients and time.monotonic() - _clients["at"] < CLIENTS_TTL:
            return _clients["view"]
    try:
        if loader is None:
            from qorqut import owner_settings
            loader = owner_settings.agent_clients_view
        view = loader()
    except Exception:
        return {}
    remember_clients(view)
    return view if isinstance(view, dict) else {}


def other(provider):
    return "codex" if provider == "claude" else "claude"


def problem(provider, kind, resets_at, resets_text, loader=None) -> dict:
    view = clients_view(loader)
    row, rival = (view[name] if isinstance(view.get(name), dict) else {} for name in (provider, other(provider)))
    account = row.get("account")
    shown = None
    if isinstance(account, dict) and account and row.get("signed_in"):
        shown = {"email": account.get("email"), "plan": account.get("plan")}
    mark = limit(provider)
    if kind == "usage_limit" and mark["reached"]:
        resets_at, resets_text = mark["resets_at"] or resets_at, mark["resets_text"] or resets_text
    return {"kind": kind, "provider": provider, "resets_at": resets_at, "resets_text": resets_text, "account": shown,
            "other_provider": {"id": other(provider),
                               "ready": bool(rival.get("installed") and rival.get("signed_in"))}}


def reset_for_tests():
    with _lock:
        for table in (_limits, _ignore_before, _worked, _stopped, _resumed, _switches, _clients):
            table.clear()
