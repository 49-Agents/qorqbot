import json
from pathlib import Path

from qorqut_system import platform
from .client import path_has_symlink
from .codex_session import owner_alive
from .terminal_chat import native_process


class BridgeBinding:
    def __init__(self, registration, *, ancestor=native_process, proc=Path("/proc"), processes=None):
        self.registration, self.ancestor, self.proc = registration, ancestor, proc
        self.bound = self.parent = None
        self.reason = "native_session_association_unavailable"
        for runtime in ("codex", "claude-code"):
            try:
                process = ancestor(runtime)
                if not process:
                    continue
                if self._eligible(runtime, process["pid"], processes):
                    self.parent = (runtime, f"{process['pid']}:{process['started']}")
                break
            except (OSError, ValueError):
                continue

    def _eligible(self, runtime, pid, processes):
        if platform.family() == "mac":
            from qorqut import process_info
            argv = [arg.encode() for arg in process_info.cmdline(pid)]
        else:
            argv = (self.proc / str(pid) / "cmdline").read_bytes().split(b"\0")
        shared = b"app-server" in argv
        if not shared:
            if {b"exec", b"queue", b"--agent-id"} & set(argv):
                return False
            if not {b"--print", b"-p"} & set(argv):
                return True
        # Server and headless clients are bound only under a verified managed runtime host of this agent.
        try:
            from .native_binding import managed_host
        except ImportError:
            return False
        workspace, agent = self.registration["workspace"], self.registration["agent_id"]
        if not shared:
            return runtime == "claude-code" and managed_host(workspace, pid, agent, processes=processes) is not None
        from .codex_session import runs_app_server
        if (runtime == "codex" and runs_app_server(argv)
                and managed_host(workspace, pid, agent, processes=processes, runtime="codex") is not None):
            return True
        self.reason = "shared_app_server_without_thread_provenance"
        return False

    def unbound(self):
        return {"X-Qorqut-Binding-Reason": self.reason}

    def headers(self):
        if self.parent is None:
            return self.unbound()
        if not owner_alive(self.parent[1]):
            self.reason = "native_process_binding_lost"
            return self.unbound()
        self.bound = None  # a client can change conversations: never keep authority from an older receipt
        path = Path(self.registration["workspace"]) / ".qorqut/session-binding.json"
        observation = path.with_name("native-binding.json")
        try:
            if path_has_symlink(path) or path_has_symlink(observation):
                return self.unbound()
            value, native = json.loads(path.read_text()), json.loads(observation.read_text())
            generation = value["generation"]
            if ((value["registration_id"], value["runtime"], value["owner"])
                    != (self.registration["registration_id"], *self.parent)
                    or any(native[key] != value[key] for key in ("session_id", "owner", "runtime", "registration_id"))
                    or type(generation) is not int or not 1 <= generation < 2**63):
                return self.unbound()
            self.bound = (value["session_id"], generation)
        except (OSError, ValueError, KeyError, TypeError):
            return self.unbound()
        return {"X-Qorqut-Native-Session": self.bound[0], "X-Qorqut-Binding-Generation": str(self.bound[1])}
