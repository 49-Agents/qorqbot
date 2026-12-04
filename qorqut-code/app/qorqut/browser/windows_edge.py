"""Windows Edge access for native agents, scoped to a shared tab or an explicit installation grant."""
import json
import os
from pathlib import Path
import platform
import secrets
import socket
import threading

from qorqut_operations.contracts import DomainError
from . import live


def companion(op, **fields):
    # The packaged service sets HOME to the instance sandbox. WSL starts the relay as the OS user.
    import pwd
    path = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/qorqbot/edge/companion.sock"
    limit = 12 * 1024 * 1024
    submitted = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(16)
            sock.connect(str(path))
            submitted = True
            sock.sendall(json.dumps({"op": op, **fields}).encode() + b"\n")
            with sock.makefile("rb") as stream:
                data = stream.readline(limit)
            if not data.endswith(b"\n"):
                raise ValueError("Incomplete Edge response")
            reply = json.loads(data)
    except (AttributeError, OSError, ValueError) as error:
        if submitted and op in {"command", "tab-command"}:
            raise DomainError("browser_timeout", "The command may have reached Edge. Check the page before repeating it.") from error
        raise DomainError("browser_not_ready", "Could not reach Windows Edge. Start the Windows Edge companion for this WSL user and reconnect.") from error
    if "error" in reply:
        raise DomainError("browser_failed", str(reply["error"])[:500])
    return reply["result"]


class WindowsEdge:
    def __init__(self, call=companion, *, instance_root=None):
        self.supported = platform.system() == "Linux" and "microsoft" in platform.release().lower()
        self.call = call
        self.lock = threading.RLock()
        self.selections = {}
        self.default_agent = None
        self.browser_agent = None
        if self.supported and instance_root is not None:
            config = Path(instance_root) / "config"
            def setting(name):
                try:
                    return (config / name).read_text().strip() or None
                except FileNotFoundError:
                    return None
            self.browser_agent = setting("windows-edge-browser-agent")
            self.default_agent = setting("windows-edge-default-agent") or self.browser_agent
        self.use_shared = set()

    def preferred(self, agent):
        with self.lock:
            return self.supported and agent == self.default_agent and agent not in self.use_shared

    def state(self, agent):
        with self.lock:
            return self.selections.get(agent)

    def reserved_tabs(self, agent):
        return [value["tab"]["id"] for key, value in self.selections.items() if key != agent]

    def connect_browser(self, agent, current):
        tab = self.call("browser-acquire", tab=current["tab"]["id"] if current else None, exclude=self.reserved_tabs(agent))
        state = {**current, "tab":tab} if current and current.get("whole") else {
            "tab":tab, "paused":False, "handle":"e" + secrets.token_hex(6), "whole":True}
        self.selections[agent] = state
        return state

    def update(self, agent, action, expected, tab=None):
        if not isinstance(action, str) or action not in {"select", "pause", "resume", "disconnect", "shared", "connect"}:
            raise DomainError("validation_error", "Unknown Edge control")
        with self.lock:
            current = self.selections.get(agent)
            if (current and current["handle"]) != expected:
                raise DomainError("revision_conflict", "The Edge selection changed. Reconnect to see its current state.")
            if action == "connect":
                if agent != self.browser_agent:
                    raise DomainError("forbidden", "Browser-wide Edge access is not enabled for this agent.")
                state = self.connect_browser(agent, current)
                self.use_shared.discard(agent)
                return state
            if action == "shared" or action == "disconnect" and current and current.get("whole"):
                self.selections.pop(agent, None)
                if agent == self.default_agent:
                    self.use_shared.add(agent)
                return None
            if action == "select":
                selected = next((page for page in self.call("tabs") if page["id"] == tab), None)
                if not selected:
                    raise DomainError("not_found", "That Edge tab is closed. Refresh the tab list.")
                if any(key != agent and value["tab"]["id"] == tab for key, value in self.selections.items()):
                    raise DomainError("busy", "Another agent is using this Edge tab. Disconnect that session first.")
                self.use_shared.discard(agent)
            elif not current:
                raise DomainError("not_found", "Select an Edge tab first.")
            if action == "disconnect":
                self.selections.pop(agent, None)
                return None
            if action == "pause":
                # Drain any Windows action whose reply was lost before confirming the handoff.
                self.call("barrier", tab=current["tab"]["id"], whole=bool(current.get("whole")))
            state = {"tab": selected if action == "select" else current["tab"], "paused": action == "pause",
                     "handle": "e" + secrets.token_hex(6), "whole": bool(current and current.get("whole") and action != "select")}
            self.selections[agent] = state
            return state

    def require(self, agent, handle):
        state = self.selections.get(agent)
        if not state or state["handle"] != handle:
            raise DomainError("stale_browser_handle", "The Edge selection changed. Acquire the browser again.")
        return state

    def tool(self, actor, action, body):
        agent = actor.principal.id
        handle = body.get("handle")
        edge_handle = isinstance(handle, str) and handle.startswith("e")
        explicit = body.get("browser_id") == "windows-edge"
        if actor.delegation_assignment_id is not None:
            if explicit or edge_handle:
                raise DomainError("forbidden", "This Edge tab is shared with its selected native agent.")
            return None
        with self.lock:
            state = self.selections.get(agent)
            default_acquire = action == "acquire" and not handle and body.get("project_id") is None and self.preferred(agent)
            if not explicit and not edge_handle and (not (state or default_acquire) or body.get("browser_id") or body.get("browser_key")):
                return None
            if not actor.registration_id or not actor.credential_id or body.get("project_id") is not None:
                raise DomainError("forbidden", "This Edge selection requires the registered agent in Global scope.")
            if ((explicit and body.get("browser_key")) or (edge_handle and body.get("browser_id") not in (None, "windows-edge"))
                    or any(body.get(key) is not None for key in ("turn_id", "lease_id", "turn_token"))):
                raise DomainError("validation_error", "Edge browser selectors cannot be changed.")
            if action == "acquire" and not handle:
                if (agent == self.browser_agent and self.preferred(agent)
                        and (not state or state.get("whole") and not state["paused"])):
                    state = self.connect_browser(agent, state)
                if not state:
                    raise DomainError("browser_not_ready", "Ask the owner to choose a Windows Edge tab in your Browser panel. "
                                      "If the tab list is unavailable, open edge://inspect/#remote-debugging in Windows Edge "
                                      "and allow remote debugging, then refresh the list.")
                scope = ("You control Windows Edge. Use tab-list, tab-new [URL], tab-select ID, or tab-close [ID]. "
                         if state.get("whole") else "The owner selected one Windows Edge tab. ")
                return {"status": "owning", "handle": state["handle"], "browser_id": "windows-edge",
                        "paused": state["paused"], "message": scope + "Use observe overview "
                        "for element refs, read or get title/url, goto, click, fill, press or scroll. For manual input the "
                        "owner uses Take over. After Resume agent, acquire a fresh handle."}
            state = self.require(agent, handle)
            if action in {"release", "status", "renew"}:
                return {"status": "released" if action == "release" else "owning", "paused": state["paused"]}
            if action != "command":
                raise DomainError("validation_error", "This action is unavailable for an Edge tab.")
        batch = body.get("commands")
        commands = [body.get("command")] if batch is None else batch
        if (batch is not None and body.get("command") is not None or not isinstance(commands, list)
                or not 1 <= len(commands) <= 10 or any(not isinstance(c, list) or not 1 <= len(c) <= 32
                or any(not isinstance(s, str) or len(s) > 2000 for s in c) for c in commands)):
            raise DomainError("validation_error", "Give one Edge command or a batch of up to ten commands.")
        results = []
        if batch is not None:
            with self.lock:
                state = self.require(agent, handle)
                if state["paused"]:
                    raise DomainError("busy", "The owner has taken over this tab.")
                self.call("validate", tab=state["tab"]["id"], args=commands, whole=bool(state.get("whole")))
        for cmd in commands:
            try:
                with self.lock:
                    state = self.require(agent, handle)
                    if state["paused"]:
                        raise DomainError("busy", "The owner has taken over this tab. Wait for Resume agent.")
                    if state.get("whole") and cmd[0].startswith("tab-"):
                        reply = self.call("tab-command", tab=state["tab"]["id"], args=cmd, exclude=self.reserved_tabs(agent))
                        if reply.get("tab"):
                            self.selections[agent] = {**state, "tab":reply["tab"]}
                        output = reply["output"]
                    else:
                        output = self.call("command", tab=state["tab"]["id"], args=cmd, whole=bool(state.get("whole")))
                result = {"exit_code": 0, "stdout": output}
            except DomainError as error:
                if not results:
                    raise
                unstarted = len(commands) - len(results) - 1
                if error.code in {"busy", "stale_browser_handle"}:
                    unstarted += 1
                return {"results": results, "exit_code": 1, "stopped": {"index": len(results), "reason": error.code,
                        "message": error.message, "not_run": unstarted}}
            if batch is None:
                break
            results.append({**result, "command": cmd})
        outcome = result if batch is None else {"results": results, "exit_code": 0}
        action_id = body.get("action_id") or body.get("idempotency_key")
        if action_id:
            outcome["action"] = {"action_id": action_id, "state": "succeeded"}
        return outcome

    def open_view(self, agent, handle, tab, width):
        with self.lock:
            state = self.require(agent, handle)
            if tab != state["tab"]["id"]:
                raise DomainError("not_found", "This Edge tab is no longer selected.")
            view = live.View(agent, None, tab, width=width, foreground=False,
                             connect=lambda _port, _tab: EdgeSocket(self, agent, state))
            view.edge_binding = handle
            return view

    def listed(self, agent, handle):
        with self.lock:
            return [self.require(agent, handle)["tab"]]


class EdgeSocket:
    """The existing live view's page connection, transported across the private WSL socket."""
    def __init__(self, edge, agent, state):
        self.edge, self.agent, self.handle = edge, agent, state["handle"]
        self.tab = state["tab"]["id"]
        self.view = edge.call("attach", tab=self.tab)

    def current(self):
        state = self.edge.require(self.agent, self.handle)
        if state["tab"]["id"] != self.tab:
            raise DomainError("stale_browser_handle", "The agent switched Edge tabs. Reconnect the live view.")
        return state

    def send(self, message):
        command = json.loads(message)
        with self.edge.lock:
            state = self.current()
            if command["method"].startswith("Input.") and not state["paused"]:
                raise DomainError("busy", "Choose Take over before typing or clicking.")
            self.edge.call("send", tab=self.tab, view=self.view, method=command["method"], params=command["params"])

    def recv(self, timeout):
        with self.edge.lock:
            self.current()
        data = self.edge.call("next", tab=self.tab, view=self.view, timeout=round(timeout * 1000))
        if data is None:
            raise TimeoutError
        return json.dumps({"method": "Page.screencastFrame", "params": data})

    def close(self):
        self.edge.call("detach", tab=self.tab, view=self.view)
