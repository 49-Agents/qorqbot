from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

from qorqut_operations.errors import DomainError
from .client import load_registration, path_has_symlink, write_json_private
from qorqut.release_worker.lifetime import local_instance
from qorqut_system import processes as _processes

MANAGED_HOST_RECORD = ".qorqut/managed-host.json"
HOST_MODULE = b"qorqut.managed_runtime.host"
CLIENT_NAMES = frozenset({"claude", "claude.exe"})
HEADLESS = {"claude-code": CLIENT_NAMES, "codex": frozenset({"codex"})}  # client process names by runtime
MAX_RECORD_BYTES = 4096
MAX_HOPS = 24
MAX_ARGUMENT = 4096
EXE_NAME = re.compile(r"python[0-9.]*(\.exe)?")
IDENTIFIER = re.compile(r"[A-Za-z0-9._:-]{1,64}")
TICKS = re.compile(r"[0-9]{1,20}")
LIVE_HOST_STATES = frozenset({"starting", "ready", "closing"})
# All a managed observation takes from the hook's marker; process facts come from the service-held identity.
MARKER_KEYS = ("agent_id", "registration_id", "session_id", "runtime", "workspace", "event", "host", "target",
               "target_instance", "boot_id", "pid_namespace")


class ProcessTable:
    @staticmethod
    def start_token(pid):
        return _processes.start_token(pid)

    @staticmethod
    def parent_pid(pid):
        return _processes.parent_pid(pid)

    @staticmethod
    def is_zombie(pid):
        return _processes.is_zombie(pid)

    @staticmethod
    def comm(pid):
        if sys.platform == "darwin":
            from qorqut import process_info
            return process_info.name(pid)
        return Path(f"/proc/{pid}/comm").read_text().strip()

    @staticmethod
    def argv(pid):
        if sys.platform == "darwin":
            from qorqut import process_info
            return [arg.encode() for arg in process_info.cmdline(pid)]
        return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")

    @staticmethod
    def exe(pid):
        """The executable's file name where the platform shows it."""
        if sys.platform == "darwin":
            return None
        try:
            return Path(os.readlink(f"/proc/{pid}/exe").removesuffix(" (deleted)")).name
        except OSError:
            return None


def runs_host_module(argv):
    """Exactly ``<interpreter> [-flags] -m qorqut.managed_runtime.host --state <dir>``, which a shell imitation is not."""
    argv = list(argv)
    if argv and argv[-1] == b"":
        argv.pop()
    if b"-m" not in argv:
        return False
    index = argv.index(b"-m")
    return (1 <= index <= 4 and argv[0] != b"" and all(flag.startswith(b"-") for flag in argv[1:index])
            and len(argv) == index + 4 and argv[index + 1:index + 3] == [HOST_MODULE, b"--state"]
            and 0 < len(argv[index + 3]) <= MAX_ARGUMENT)


def host_id_of(value, pid, ticks):
    return value if isinstance(value, str) and IDENTIFIER.fullmatch(value) else f"host:{pid}:{ticks}"


def managed_host(workspace, pid, agent_id=None, *, processes=None, runtime="claude-code"):
    """``{host_id, host_pid, host_ticks}`` of a managed host that plausibly drives the headless client ``pid``, else
    None; the walk up to it may pass no other client. A filter, not an authority."""
    processes = processes or ProcessTable()
    names = HEADLESS.get(runtime)
    if names is None:
        return None
    try:
        path = Path(workspace) / MANAGED_HOST_RECORD
        if path_has_symlink(path) or not path.is_file() or path.stat().st_size > MAX_RECORD_BYTES:
            return None
        record = json.loads(path.read_text())
        host_pid, ticks = record["host_pid"], record["host_ticks"]
        if not (type(host_pid) is int and host_pid > 1 and type(pid) is int and pid > 1 and isinstance(ticks, str)
                and TICKS.fullmatch(ticks) and (agent_id is None or record.get("agent_id", agent_id) == agent_id)):
            return None
        if (processes.is_zombie(host_pid) or processes.start_token(host_pid) != ticks
                or not runs_host_module(processes.argv(host_pid))):
            return None
        exe = getattr(processes, "exe", lambda _: None)(host_pid)
        if exe is not None and not EXE_NAME.fullmatch(exe.lower()):
            return None
        if processes.is_zombie(pid) or processes.comm(pid) not in names:
            return None
        if runtime == "codex":
            from .codex_session import runs_app_server
            if not runs_app_server(processes.argv(pid)):
                return None
        parent = processes.parent_pid(pid)
        for _ in range(MAX_HOPS):
            if parent == host_pid:
                return {"host_id": host_id_of(record.get("host_id"), host_pid, ticks), "host_pid": host_pid,
                        "host_ticks": ticks}
            if parent <= 1 or processes.comm(parent) in names:
                return None
            parent = processes.parent_pid(parent)
    except (OSError, ValueError, IndexError, KeyError, TypeError, AttributeError):
        pass
    return None


def attest(hook, registration_path, runtime):
    """Write the observation of a hook under a managed host's headless client or, in a folder prepared for Terminals
    mode, under an interactive Claude Code client (which the service checks against the agent's tmux pane)."""
    registration = load_registration(registration_path)
    workspace = Path(registration["workspace"])
    changed_cwd = Path(hook.get("cwd", "")).resolve() != workspace.resolve()
    if hook.get("agent_id") or hook.get("parent_session_id"):
        raise DomainError("inbox_binding_required", "A diagnostic or subagent hook cannot select the parent inbox")
    session = hook["session_id"]
    if runtime == "codex":
        from .codex_session import hosted_session_process
        hosted = hosted_session_process(session, registration["workspace"], registration["agent_id"])
        if hosted is None:
            raise DomainError("inbox_delivery_unavailable",
                              "Cannot identify a running managed Codex session for inbox delivery")
        owner, host = hosted
        pid, started = owner.split(":")[:2]
    else:
        from .terminal_chat import native_process
        process = native_process(runtime)
        if process is None:
            raise DomainError("inbox_binding_required", "No managed client ancestor is verified")
        pid, started = process["pid"], process["started"]
        argv = ProcessTable.argv(pid)
        headless = b"-p" in argv or b"--print" in argv
        subagent = b"--agent-id" in argv
        host = None
        if headless and not subagent:
            host = managed_host(registration["workspace"], int(pid), registration["agent_id"])
        if host is None and (registration.get("runtime_mode") != "terminal" or headless or subagent):
            raise DomainError("inbox_binding_required", "Diagnostic and subagent clients cannot own inbox delivery")
        if sys.platform == "darwin":
            from qorqut import process_info
            if process_info.start_token(pid) != started:
                raise DomainError("inbox_binding_required", "Native process changed during attestation")
        owner = f"{pid}:{started}"
    if changed_cwd:
        try:
            prior = json.loads((workspace / ".qorqut/native-binding.json").read_text())
            if (prior["session_id"] != session or prior["owner"] != owner
                    or prior["registration_id"] != registration["registration_id"]):
                raise ValueError("different native session")
        except (OSError, ValueError, KeyError):
            raise DomainError("registration_conflict",
                              "Changed working directory has no matching verified native session association")
    value = {"agent_id": registration["agent_id"], "registration_id": registration["registration_id"],
             "session_id": session, "runtime": runtime, "workspace": registration["workspace"],
             "pid": int(pid), "started": str(started), "owner": owner,
             "event": hook.get("source", "startup") if hook["hook_event_name"] == "SessionStart" else "prompt",
             **local_instance()}
    if host is not None:
        value["managed_host"] = host
    write_json_private(workspace / ".qorqut/native-binding.json", value)
    return value


# The probes are stdlib programs run with ``python -I``; they only refuse what disagrees with their arguments.
_PRELUDE = '''import json,sys
from pathlib import Path
mac=sys.platform=='darwin'
if mac:
 from qorqut import process_info
def fields(pid,**options):
 if mac: return process_info.fields(pid,**options)
 return Path('/proc/'+str(pid)+'/stat').read_text().rsplit(')',1)[1].split()
def comm(pid):
 if mac: return process_info.name(pid)
 return Path('/proc/'+str(pid)+'/comm').read_text().strip()
def argv(pid):
 if mac: return [arg.encode() for arg in process_info.cmdline(pid)]
 return Path('/proc/'+str(pid)+'/cmdline').read_bytes().split(b'\\0')
def shape(a):
 a=list(a)
 if a and a[-1]==b'': a.pop()
 if b'-m' not in a: return False
 i=a.index(b'-m')
 return (1<=i<=4 and a[0]!=b'' and all(f.startswith(b'-') for f in a[1:i]) and len(a)==i+4
  and a[i+1:i+3]==[b'qorqut.managed_runtime.host',b'--state'] and 0<len(a[i+3])<=4096)
def safe(path):
 if path.is_symlink() or any(p.is_symlink() for p in path.parents): raise ValueError('unsafe observation')
 return json.loads(path.read_text())
def locks(pid,fd):
 lines=Path('/proc/'+str(pid)+'/fdinfo/'+fd).read_text().splitlines()
 return any(l.split()[2:6]==['FLOCK','ADVISORY','WRITE',str(pid)] for l in lines if l.startswith('lock:'))
'''

# Terminals mode: the interactive Claude Code client in the foreground of the agent's one tmux pane.
PROBE = _PRELUDE + '''workspace,session,pane,agent,registration=sys.argv[1:]
v=safe(Path(workspace)/'.qorqut/native-binding.json')
assert (v['session_id'],v['agent_id'],v['registration_id'],v['workspace'])==(session,agent,registration,workspace)
assert v['runtime']=='claude-code'
pid=int(v['pid']);native=fields(pid,terminal=True);name=comm(pid)
assert native[0]!='Z' and native[19]==v['started']
assert name in {'claude','claude.exe'}
assert not any(a in argv(pid) for a in (b'exec',b'queue',b'--print',b'-p',b'--agent-id'))
assert pane and native[2]==fields(pane,terminal=True)[5]
ancestor=pid
for _ in range(24):
 if str(ancestor)==pane: break
 ancestor=int(fields(ancestor,terminal=True)[1])
else: raise ValueError('not registered pane ancestry')
if mac: assert process_info.start_token(pid)==v['started']
print(json.dumps(v))
'''

# The service passes pid and start ticks of client and host from its verified host identity; an optional ninth
# argument names the client's runtime.
MANAGED_PROBE = _PRELUDE + '''import re,uuid
workspace,session,agent,registration,cpid,cstarted,hpid,hticks=sys.argv[1:9]
runtime=sys.argv[9] if len(sys.argv)>9 else 'claude-code'
assert runtime in ('claude-code','codex')
names=('codex',) if runtime=='codex' else ('claude','claude.exe')
host,pid=int(hpid),int(cpid)
def trimmed(a): return a[:-1] if a and a[-1]==b'' else a
v=safe(Path(workspace)/'.qorqut/native-binding.json')
assert (v['session_id'],v['agent_id'],v['registration_id'],v['workspace'])==(session,agent,registration,workspace)
assert (v['runtime'],v['pid'],v['started'])==(runtime,pid,cstarted)
record=Path(workspace)/'.qorqut/managed-host.json'
assert record.stat().st_size<=4096
h=safe(record)
assert h.get('agent_id',agent)==agent and h['host_pid']==host and h['host_ticks']==hticks
assert host>1 and pid>1 and host!=pid
state=fields(host)
assert state[0]!='Z' and state[19]==hticks and shape(argv(host))
if not mac:
 try: exe=Path('/proc/'+str(host)+'/exe').readlink().name
 except OSError: exe=None
 assert exe is None or re.fullmatch(r'python[0-9.]*(\\.exe)?',exe.lower().replace(' (deleted)',''))
native=fields(pid)
assert native[0]!='Z' and native[19]==cstarted and comm(pid) in names
command=argv(pid)
assert not any(x in command for x in (b'exec',b'queue',b'--agent-id'))
if runtime=='codex':
 assert trimmed(command)[-3:]==[b'app-server',b'--listen',b'stdio://']
 if not mac:
  lock=str(uuid.UUID(session))+'.lock';held=False
  for d in Path('/proc/'+str(pid)+'/fd').iterdir():
   try: target=d.readlink()
   except OSError: continue
   if target.name==lock and target.parent.name=='thread-writer-locks': held=held or locks(pid,d.name)
  assert held
parent=int(native[1])
for _ in range(24):
 if parent==host: break
 assert parent>1 and comm(parent) not in names
 parent=int(fields(parent)[1])
else: raise ValueError('not a managed host child')
if mac: assert process_info.start_token(pid)==cstarted
print(json.dumps(v))
'''

DEAD_PROBE = _PRELUDE + '''pid,started,owner=sys.argv[1:]
try:
 state=fields(pid)
 dead=state[0]=='Z' or state[19]!=started
 parts=owner.split(':')
 if not dead and len(parts)==5:
  if mac:
   print('unknown');sys.exit(0)
  info=Path('/proc/'+pid+'/fd/'+parts[2]).stat()
  dead=(info.st_dev,info.st_ino)!=(int(parts[3]),int(parts[4])) or not locks(pid,parts[2])
 print('dead' if dead else 'alive')
except (FileNotFoundError,ProcessLookupError): print('dead')
except (OSError,IndexError,ValueError): print('unknown')
'''


class NativeBindingAdapter:
    def __init__(self, runtime):
        self.runtime = runtime

    def publish_local(self, profile, selected):
        """Publish the committed owner generation to its still-current local hook; never invent one."""
        from . import binding as local_binding, handoff
        from .codex_session import owner_alive
        binding = selected.binding
        if binding.get("execution_target") != "local" or not owner_alive(binding["owner"]):
            return False
        path = Path(profile["workspace"]) / ".qorqut/registration.json"
        registration = load_registration(path)
        if (registration["agent_id"] != profile["agent_id"]
                or registration["registration_id"] != binding["registration_id"]):
            return False
        native = handoff.observation(registration)
        if not handoff.same(native, binding):
            return False
        return local_binding.register(path, native, {"inbox_generation": selected.generation,
                                                     "inbox_desired_state": selected.desired_state})

    def verify_terminal(self, profile, agent_id, registration_id, session_id):
        terminals = self.runtime.terminals
        execution = terminals.execution(None)
        _, terminal, _ = terminals.binding(profile, execution.broker)
        code, pane = execution.broker.tmux("list-panes", "-t", "=" + terminal, "-F", "#{pane_pid}")
        if code or len(pane.strip().splitlines()) != 1:
            pane = ""
        return json.loads(self.run(PROBE, [profile["workspace"], session_id, pane.strip(), agent_id, registration_id]))

    def selected(self, agent_id):
        with self.runtime.database.read() as uow:
            return dict(uow.connection.execute("SELECT * FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone())

    @staticmethod
    def run(script, arguments):
        return subprocess.check_output([sys.executable, "-I", "-c", script, *map(str, arguments)], text=True, timeout=1)

    def managed_identity(self, agent_id, session_id):
        """The token-verified identity of the agent's running managed host, or None; a conversation the host already
        knows must be this one."""
        try:
            from qorqut.managed_runtime.manager import managed_of
            managed = managed_of(self.runtime)
            if managed is None:
                return None
            identity = managed.identity(agent_id)
        except Exception:  # a runtime that cannot answer is no authority
            return None
        if (not isinstance(identity, dict) or identity.get("agent_id", agent_id) != agent_id
                or identity.get("state") not in LIVE_HOST_STATES):
            return None
        pid, started, host_pid, host_started = map(identity.get, ("pid", "started", "host_pid", "host_started"))
        if (not all(type(number) is int and number > 1 for number in (pid, host_pid)) or pid == host_pid
                or not all(isinstance(ticks, str) and TICKS.fullmatch(ticks) for ticks in (started, host_started))
                or identity.get("conversation_id") not in (None, session_id)):
            return None
        return {"pid": pid, "started": started, "host_pid": host_pid, "host_started": host_started,
                "runtime": "codex" if identity.get("provider") == "codex" else "claude-code",
                "host_id": host_id_of(identity.get("instance"), host_pid, host_started)}

    def verify_managed(self, profile, agent_id, registration_id, session_id):
        """The observation of a managed agent's headless client, or None. Process and host facts come from the service's
        identity; from the workspace only the short ``MARKER_KEYS`` texts are taken."""
        try:
            known = self.managed_identity(agent_id, session_id)
            if known is None:
                return None
            record = Path(profile["workspace"]) / MANAGED_HOST_RECORD
            if path_has_symlink(record) or not record.is_file():
                return None
            marker = json.loads(self.run(MANAGED_PROBE, [
                profile["workspace"], session_id, agent_id, registration_id,
                known["pid"], known["started"], known["host_pid"], known["host_started"], known["runtime"]]))
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            return None
        value = {key: marker[key] for key in MARKER_KEYS if isinstance(marker.get(key), str) and len(marker[key]) <= 256}
        value.update(pid=known["pid"], started=known["started"], owner=f"{known['pid']}:{known['started']}",
                     managed_host={"host_id": known["host_id"], "host_pid": known["host_pid"],
                                   "host_ticks": known["host_started"]})
        return value

    def verify(self, agent_id, registration_id, session_id, *, previous=None):
        """``(observation, state of the previous owner)``."""
        try:
            profile = self.selected(agent_id)
            from qorqut.managed_runtime import mode
            # How agents run is the owner's Settings choice, not the profile's.
            terminal = mode.is_terminal(getattr(self.runtime, "paths", None))
            check = self.verify_terminal if terminal else self.verify_managed
            value = check(profile, agent_id, registration_id, session_id)
            if value is None:
                raise DomainError("inbox_binding_ambiguous", "The agent has no verified managed session to bind",
                                  retryable=True)
            value["execution_target"] = value["target"] = "local"
            old_state = "unknown"
            if previous and previous.get("execution_target") == "local":
                old_state = self.run(DEAD_PROBE, [previous["pid"], previous["started"], previous["owner"]]).strip()
            return value, old_state
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, DomainError) as exc:
            raise DomainError("inbox_binding_ambiguous", "Native process binding cannot be verified",
                              retryable=True) from exc
