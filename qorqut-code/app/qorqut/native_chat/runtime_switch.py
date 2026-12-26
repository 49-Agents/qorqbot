"""The owner's switch between managed sessions and terminals. The new mode is written last, so a service that dies in the
middle is still in the old one."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import logging
import os
import threading
import time

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.database import mark_begun
from qorqut_system import locks, private_files

from qorqut import terminal_support
from qorqut.agents.roles import WATCHER_ROLE, profile_role
from qorqut.management.identity import installation_owner
from qorqut.managed_runtime import mode

from . import selection, store

LOGGER = logging.getLogger(__name__)

MANAGED, TERMINAL = mode.MANAGED, mode.TERMINAL
POLL_SECONDS = 0.2
CLOSE_GRACE, CLOSE_NOW, CLOSE_FORCE = 25.0, 10.0, 5.0
BUSY_CACHE_SECONDS = 2.0

SWITCH_RUNNING = "Agents are being switched right now. This takes a minute or two."
DONE = {TERMINAL: "Agents now run in terminals.", MANAGED: "Agents now run as managed sessions."}
ABORTED = "Nothing was switched."
# By the mode of the aborted switch, when some sessions were ended already.
ENDED_BEFORE = {TERMINAL: " Some agents were closed; they start again on their next message.",
                MANAGED: " Terminals that were already ended stay ended; switch again to finish."}
UNEXPECTED = "Qorqbot ran into an unexpected problem."
ENDED_REASONS = {
    "turn_in_progress": "it is in the middle of a turn",
    "client_did_not_end": "it did not stop when asked",
    "refused": "its terminal holds something Qorqbot does not recognise",
    "other_processes_in_pane": "its terminal holds another program",
}


class Abort(Exception):
    """The switch stops before its commit; the text is a sentence for the owner."""


@contextmanager
def _or_warn(message, errors=Exception):
    try:
        yield
    except errors:
        LOGGER.warning(message, exc_info=True)


def _names(items) -> str:
    *others, last = map(str, items)
    return f"{', '.join(others)} and {last}" if others else last


def _plural(items, one, many) -> str:
    return one if len(items) == 1 else many


def _say(items, one, many) -> str:
    return f"{_names(items)} {_plural(items, one, many)}"


def _listed(ids, labels) -> list:
    return [{"agent_id": agent_id, "name": labels.get(agent_id, agent_id)} for agent_id in ids]


def _refusal(code, message, agents, **more) -> DomainError:
    return DomainError(code, message, details={"agents": agents}, **more)


def _turns(busy) -> DomainError:
    names = [item["name"] for item in busy]
    return _refusal("turns_running", f"{_say(names, 'is', 'are')} in the middle of a turn. Wait for {_plural(names, 'it', 'them')} to "
                    "finish, or switch now and cut the turn off.", busy)


def _cutover():
    from qorqut.migration import managed_cutover
    return managed_cutover


class RuntimeSwitch:
    def __init__(self, runtime, *, managed=None, backend=None, agents=None, availability=None, survey=None, apply=None, machine=None,
                 tmux_factory=None, env=None, force_stop=None, spawn=None, clock=time.monotonic, sleep=time.sleep, bump=None,
                 trusted=None, grant_trust=None):
        self.runtime = runtime
        self._managed_seam, self._backend_seam, self._agents_seam = managed, backend, agents
        self._trusted_seam, self._grant_trust_seam, self._bump_seam = trusted, grant_trust, bump
        self._survey_seam, self._apply_seam, self._force_stop_seam = survey, apply, force_stop
        self._availability = availability or (lambda refresh=False: terminal_support.availability(refresh=refresh))
        self._machine, self._tmux_factory, self._env = machine, tmux_factory, env
        self._spawn = spawn or (lambda target: threading.Thread(target=target, name="runtime-switch", daemon=True).start())
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()  # held for the whole switch
        self._guard = threading.Lock()  # for the fields below
        self._progress = self._last = self._busy_cache = None
        self._seen = None  # what ``view`` shows while a switch runs, because it is polled then

    @property
    def paths(self):
        return getattr(self.runtime, "paths", None)

    def _native(self):
        return getattr(self.runtime, "native_chat", None)

    def _managed(self):
        return self._managed_seam or getattr(self.runtime, "managed_runtime", None) or getattr(self._native(), "managed", None)

    def _hosts(self) -> list:
        managed = self._managed()
        return [host["agent_id"] for host in managed.running_hosts()] if managed is not None else []

    def _require_owner(self, principal_id) -> None:
        with self.runtime.database.read() as uow:
            principal = uow.repository("principals").get(principal_id) if principal_id else None
            allowed = principal and principal["kind"] == "human" and principal["active"] and installation_owner(uow) == principal_id
        if not allowed:
            raise DomainError("forbidden", "Only the owner can change how agents run.")

    def _agents(self) -> list:
        if self._agents_seam is not None:
            return [dict(item) for item in self._agents_seam()]
        from qorqut.managed_runtime import options
        ready, found = options.ready_function(), []
        with self.runtime.database.read() as uow:
            for profile in store.observed_agents(uow.connection, self.paths):
                agent_id = profile["agent_id"]
                chosen = selection.selected(uow.connection, agent_id)
                try:
                    client = options.effective_client(self.paths, agent_id, profile, ready)
                except (KeyError, TypeError, ValueError):
                    client = None
                found.append({"agent_id": agent_id, "name": store.profile_label(profile), "client": client,
                              "watcher": profile_role(profile) == WATCHER_ROLE,
                              "on": chosen is None or chosen.desired_state != "stopped",
                              "resumable": chosen is not None and chosen.provider == "claude"})
        return found

    # ----- what the owner reads

    def _terminals_view(self, agents) -> dict:
        found, trusted = self._availability(), self._trusted()
        available, reason, detail, codex = bool(found.get("available")), None, None, []
        if not available:
            reason, detail = found.get("reason"), found.get("detail")
        else:
            codex = [{"agent_id": item["agent_id"], "name": item["name"]} for item in agents if item["client"] == "codex"]
        if codex:
            available, reason = False, "codex_agents"
            detail = (f"{_say([item['name'] for item in codex], 'uses', 'use')} Codex. Only Claude Code agents can run in terminals. "
                      "Set them to Claude Code under Each agent first.")
        return {"available": available, "reason": reason, "detail": detail, "agents": codex, "trusted": trusted}

    def _trusted(self) -> bool:
        try:
            if self._trusted_seam is not None:
                return bool(self._trusted_seam())
            from qorqut import agent_trust
            return bool(agent_trust.consent(self.paths.runtime)["granted"])
        except Exception:
            return False

    def _busy(self) -> list:
        now, current = self._clock(), mode.current(self.paths)
        with self._guard:
            cached = self._busy_cache
        if cached is None or now - cached[0] >= BUSY_CACHE_SECONDS or cached[1] != current:
            ids = self._busy_terminals() if current == TERMINAL else self._busy_hosts()
            cached = now, current, _listed(ids, {item["agent_id"]: item["name"] for item in self._agents()})
            with self._guard:
                self._busy_cache = cached
        return [dict(item) for item in cached[2]]

    def _busy_hosts(self) -> list:
        found = []
        for agent_id in self._hosts():
            try:
                shown = self._managed().snapshot(agent_id)
            except Exception:
                continue
            if shown.get("can_stop") or shown.get("pending"):
                found.append(agent_id)
        return sorted(found)

    def _busy_terminals(self) -> list:
        try:
            state = self._survey()
        except Exception:
            return []
        return sorted(view["agent_id"] for view in state["agents"] if view.get("turn") == "running")

    def view(self, principal_id) -> dict:
        self._require_owner(principal_id)
        with self._guard:
            progress, seen, last = self._progress and dict(self._progress), self._seen, self._last
        if progress is None or seen is None:
            agents = self._agents()
            seen = self._terminals_view(agents), self._busy()
            with self._guard:
                self._seen = seen
                last = self._last
        return {"mode": mode.current(self.paths), "recommended": MANAGED, "terminals": dict(seen[0]), "busy": list(seen[1]),
                "switching": progress, "last": mode.document(self.paths).get("last") or None if last is None else last}

    # ----- the request

    def start(self, principal_id, to, force=False, trust=False) -> dict:
        """Returns at once; the switch runs on a thread. ``trust``: the owner lets Qorqbot mark the agent folders as trusted."""
        self._require_owner(principal_id)
        if to not in mode.MODES or not isinstance(force, bool) or not isinstance(trust, bool):
            raise DomainError("validation_error", "Agents run as managed sessions or in terminals")
        if not self._lock.acquire(blocking=False):
            with self._guard:
                details = {"switching": dict(self._progress)} if self._progress else None
            raise DomainError("switch_running", SWITCH_RUNNING, retryable=True, details=details)
        flock = None
        try:
            if mode.current(self.paths) == to:
                shown = self.view(principal_id)
                self._lock.release()
                return {"changed": False, **shown}
            flock = self._flock()
            plan = self._check(to, force)
            plan["trust"] = trust and to == TERMINAL
            mark_begun()  # the journal and a failed end stay visible even when the thread is refused below
            mode.begin(self.paths, to, force=force)
        except BaseException:
            self._unlock(flock)
            raise
        with self._guard:
            self._progress = {"to": to, "step": "ending", "done": 0, "total": len(plan["ending"]), "current": None}
            self._seen = plan["terminals"], plan["busy"]
        try:
            self._spawn(lambda: self._work(to, force, plan, flock))
        except BaseException:
            self._finish(to, ok=False, message=f"{ABORTED} {UNEXPECTED}", flock=flock)
            raise
        return {"accepted": True, **self.view(principal_id)}

    def _flock(self):
        try:
            folder = mode.mode_file(self.paths).parent
            private_files.make_folder_path(folder, mode=0o700, parents=True)
            handle = locks.open_lock(folder, "switch.lock")
        except (OSError, AttributeError, TypeError) as error:
            raise DomainError("operation_unavailable", "Qorqbot could not start the switch. Try again in a few minutes.") from error
        try:
            handle.acquire(exclusive=True, wait=False)
        except OSError:
            handle.close()
            raise DomainError("switch_running", SWITCH_RUNNING, retryable=True) from None
        return handle

    def _unlock(self, flock) -> None:
        try:
            if flock is not None:
                try:
                    flock.release()
                finally:
                    flock.close()
        finally:
            self._lock.release()

    def _check(self, to, force) -> dict:
        """Refuse before anything is touched, or return the plan."""
        agents = self._agents()
        labels = {item["agent_id"]: item["name"] for item in agents}
        available = self._availability(True)
        terminals = self._terminals_view(agents)
        if to == TERMINAL:
            if not available.get("available"):
                raise DomainError("terminal_unavailable", available.get("detail")
                                  or "Terminals need tmux, which is not installed on this computer.")
            if terminals["reason"] == "codex_agents":
                raise _refusal("codex_agents", terminals["detail"], terminals["agents"])
        try:
            with self.runtime.database.read() as uow:
                self.runtime.application.ensure_writes_open(uow)
        except DomainError as error:
            raise DomainError("operation_unavailable", "Qorqbot is busy with a backup or maintenance. Try again in a few minutes.",
                              retryable=True) from error
        except AttributeError:
            pass
        if to == TERMINAL:
            plan = self._check_managed(labels)
        else:
            plan = self._check_terminals(labels, force) if available.get("available") else {"ending": [], "busy": [], "survey": None}
        if plan["busy"] and not force:
            raise _turns(plan["busy"])
        return {**plan, "terminals": terminals, "labels": labels}

    def _check_managed(self, labels) -> dict:
        ending = self._hosts()
        unverified = _listed(filter(self._unverified, sorted(labels)), labels)
        if unverified:
            raise _refusal("session_open", f"{_say([item['name'] for item in unverified], 'has a session', 'have sessions')} that cannot "
                           "be checked right now. Try again in a minute.", unverified)
        return {"ending": ending, "busy": _listed(self._busy_hosts(), labels)}

    def _unverified(self, agent_id) -> bool:
        managed = self._managed()
        if managed is None:
            return False
        from qorqut.managed_runtime.manager import HostUnverified
        try:
            managed.handle(agent_id)
        except HostUnverified:
            return True
        except Exception:
            pass
        return False

    def _check_terminals(self, labels, force) -> dict:
        state = self._survey()

        def listed(views):
            return [{"agent_id": view["agent_id"], "name": labels.get(view["agent_id"], view["name"])} for view in views]

        unclear = listed(view for view in state["agents"] if _cutover().refusals(view, force=force, allow_mismatch=False))
        if unclear:
            names = [item["name"] for item in unclear]
            holder, them = ((f"{names[0]}'s terminal holds", "it") if len(names) == 1
                            else (f"The terminals of {_names(names)} hold", "them"))
            raise _refusal("terminal_unclear", f"{holder} something Qorqbot does not recognise (for example a second program). "
                           f"Close {them} yourself, then try again.", unclear)
        return {"ending": [view["agent_id"] for view in state["agents"] if view["session_present"] or view["leftovers"]],
                "busy": listed(view for view in state["agents"] if view.get("turn") == "running"), "survey": state}

    # ----- the cutover tool

    def _tool_options(self) -> dict:
        return {"machine": self._machine, "tmux_factory": self._tmux_factory}

    def _environment(self) -> dict:
        return dict(os.environ if self._env is None else self._env)

    def _survey(self) -> dict:
        if self._survey_seam is not None:
            return self._survey_seam()
        return _cutover().survey(self.paths, self._environment(), **self._tool_options())

    def _apply(self, agent_id, force) -> dict:
        if self._apply_seam is not None:
            return self._apply_seam(agent_id, force)
        # The service holds the instance lock itself; without a wait, a turn that began since the check refuses the switch.
        return _cutover().run_apply(self.paths, self._environment(), only=agent_id, force=force, wait_seconds=0.0,
                                    lock=False, record=False, switching=True, **self._tool_options())

    # ----- the worker

    def _step(self, **changes) -> None:
        with self._guard:
            if self._progress is not None:
                self._progress.update(changes)

    def _work(self, to, force, plan, flock) -> None:
        closed, committed = [], False
        try:
            message = self._to_terminal(plan, closed) if to == TERMINAL else self._to_managed(force, plan, closed)
            committed = True
        except Exception as error:
            if not isinstance(error, Abort):
                LOGGER.exception("The switch to %s stopped", to)
            message = f"{ABORTED} {error if isinstance(error, Abort) else UNEXPECTED}{ENDED_BEFORE[to] if closed else ''}"
        self._finish(to, ok=committed, message=message, flock=flock, abort=not committed)

    def _finish(self, to, *, ok, message, flock, abort=True) -> None:
        try:
            if abort:
                with _or_warn("The switch journal could not be cleared", (OSError, ValueError)):
                    mode.abort(self.paths, to=to, message=message)
            with self._guard:
                self._last = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "to": to, "ok": bool(ok),
                              "message": str(message)[:400]}
                self._progress = self._busy_cache = None
        finally:
            self._unlock(flock)

    @contextmanager
    def _agent_locks(self, agent_id):
        """Taken in the product's order."""
        with ExitStack() as stack:
            admission = getattr(getattr(self.runtime, "application", None), "writer_admission", None)
            if admission is not None:
                stack.enter_context(admission.writer())
            managed, agent_locks = self._managed(), getattr(self._native(), "locks", None)
            if hasattr(managed, "hold"):
                stack.enter_context(managed.hold(agent_id))
            if callable(agent_locks):
                stack.enter_context(agent_locks(agent_id))
            yield

    def _end_each(self, ids, labels, closed, end, ended) -> None:
        self._step(step="ending", done=0, total=len(ids))
        for count, agent_id in enumerate(ids, 1):
            name = labels.get(agent_id, agent_id)
            self._step(current=name)
            try:
                with self._agent_locks(agent_id):
                    end(agent_id, name)
            except DomainError as error:
                raise Abort(f"{name} could not be {ended} ({error.message.rstrip('.')}).") from error
            except Exception as error:
                if isinstance(error, Abort) or ended == "closed":
                    raise
                raise Abort(f"{name} could not be {ended}.") from error  # the cutover tool's refusal
            closed.append(agent_id)
            self._step(done=count)

    def _to_terminal(self, plan, closed) -> str:
        labels = plan["labels"]
        self._end_each(sorted({*plan["ending"], *self._hosts()}), labels, closed, self._end_session, "closed")
        left = [labels.get(agent_id, agent_id) for agent_id in self._hosts()]
        if left:
            raise Abort(f"{_say(left, 'still has a session', 'still have sessions')} that did not close.")
        mode.commit(self.paths, TERMINAL, message=DONE[TERMINAL])
        self._settle(labels)
        # The switch is done; nothing below undoes it.
        if plan.get("trust"):
            with _or_warn("The agent folders could not be marked as trusted after the switch"):
                if self._grant_trust_seam is not None:
                    self._grant_trust_seam()
                else:
                    from qorqut import agent_trust
                    agent_trust.owner_view(self.runtime, {"granted": True})
        left = "Some agents could not be started; start them from their Terminals."
        with _or_warn("The terminals could not be started after the switch"):
            left = self._start_terminals()
        return f"{DONE[TERMINAL]} {left}".rstrip()

    def _wait(self, until, seconds) -> bool:
        deadline = self._clock() + seconds
        while not until():
            if self._clock() >= deadline:
                return False
            self._sleep(POLL_SECONDS)
        return True

    def _end_session(self, agent_id, name) -> None:
        managed = self._managed()

        def gone() -> bool:
            try:
                return managed.handle(agent_id) is None
            except Exception:
                return False

        if gone():
            return
        for how, seconds in ("graceful", CLOSE_GRACE), ("now", CLOSE_NOW):
            try:
                managed.close(agent_id, how)
            except DomainError:
                pass
            if self._wait(gone, seconds):
                return
        if self._force_stop_seam is not None:
            self._force_stop_seam(agent_id)
        else:
            from qorqut.managed_runtime import shutdown, state as layout
            directory = layout.agent_state(self.paths, agent_id)
            shutdown.end_by_pid(directory)
            shutdown.finish(directory)
        if not self._wait(gone, CLOSE_FORCE):
            raise Abort(f"{name} has a session that did not close.")

    def _start_terminals(self) -> str:
        """Returns what is left for the owner to do."""
        backend = self._backend_seam or getattr(self.runtime, "terminal_backend", None)
        # Not the Watcher: its runs do not start in a terminal, and the owner's screen has no control for it there.
        wanted = [item for item in self._agents() if item["on"] and item["resumable"] and item["client"] == "claude"
                  and not item.get("watcher")]
        if wanted and not self._trusted():
            return ("Claude Code asks once whether to trust each agent's folder, so no agent was started. "
                    "Open each agent's Terminal and run claude there.")
        self._step(step="starting", done=0, total=len(wanted), current=None)
        failed = []
        for count, item in enumerate(wanted, 1):
            self._step(current=item["name"])
            try:
                backend.start_agent(item["agent_id"])
            except Exception:
                LOGGER.warning("Agent %s could not be started in a terminal", item["agent_id"], exc_info=True)
                failed.append(item["name"])
            self._step(done=count)
        return (f"{_names(failed)} could not be started; start {_plural(failed, 'it from its Terminal', 'them from their Terminals')}."
                if failed else "")

    def _to_managed(self, force, plan, closed) -> str:
        labels = plan["labels"]

        def end(agent_id, name):
            outcome = self._apply(agent_id, force)
            stopped = outcome.get("stopped_at") if isinstance(outcome, dict) else None
            if stopped:
                raise Abort(f"{name} could not be ended: {ENDED_REASONS.get(stopped.get('code'), 'it did not end')}.")

        if self._availability().get("available") and plan.get("survey") is not None:
            self._end_each(plan["ending"], labels, closed, end, "ended")
            self._end_workspace_shells()
            left = [labels.get(view["agent_id"], view["name"]) for view in self._survey()["agents"]
                    if view["session_present"] or view["client"] != "none"]
            if left:
                raise Abort(f"{_say(left, 'still has a terminal', 'still have terminals')} that did not end.")
        mode.commit(self.paths, MANAGED, message=DONE[MANAGED])
        self._settle(labels)
        return DONE[MANAGED]

    def _end_workspace_shells(self) -> None:
        cutover, state = _cutover(), self._survey()
        folder = cutover.tmux_folder(self.paths.instance_root, self._environment())
        make = self._tmux_factory or (lambda name: cutover.Tmux(name, folder, env=self._environment()))
        try:
            for item in state.get("owner_shell_sessions", []):
                tmux = make(item["socket"])
                found = next((one for one in tmux.sessions() or [] if one["name"] == item["session"]), None)
                if found is not None:
                    tmux.kill_session(found["id"])
        except cutover.CutoverError as error:
            raise Abort("Your Workspace terminal could not be ended.") from error

    def _settle(self, labels) -> None:
        with _or_warn("The agents' views could not be refreshed after the switch"):
            (self._bump_seam or self._bump)(sorted(labels))
        with _or_warn("The observer could not be woken after the switch"):
            backend = getattr(self._native(), "backend", None)
            if backend is not None:
                backend.wake()

    def _bump(self, agent_ids) -> None:
        with self.runtime.database.transaction(operation="native_chat.runtime_switch") as uow:
            for agent_id in agent_ids:
                store.bump(uow.connection, agent_id)

    def recover(self):
        """At service start: drops and returns the journal of a switch a dead process left."""
        return mode.recover(self.paths)
