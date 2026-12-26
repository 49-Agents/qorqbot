#!/usr/bin/env python3
"""The managed agent host on this machine, with the real downloaded Claude Code and no account. No model is ever called.

    <runtime python> -I managed_host_check.py --output FOLDER --root FOLDER_ROOT

Starts the real host (``launcher.DetachedLauncher`` -> ``python -m qorqut.managed_runtime.host``) with the real ``claude`` binary
from ``--root`` (installed there by ``agent_cli_check.py``; downloaded here when missing) in a throwaway workspace whose
``.claude/settings.json`` has a ``UserPromptSubmit`` hook that blocks every prompt, so no prompt reaches a model and no sign-in is
needed. A signed-out ``claude`` may refuse earlier; whatever it does is recorded as it is.

Scenarios, each with its own state folder:

1. real ``claude``: the host reaches ``ready``; the control socket's peer credentials (macOS: LOCAL_PEERPID / LOCAL_PEERCRED);
   process identity, command line and ancestry helpers; the hook-side ``managed_host()`` filter; ``send`` and its outcome
   (``prompt_blocked`` or the signed-out error); ``close``; nothing left running.
2. idle close: a host with a short idle time closes itself, and its ``claude`` is gone.
3. hard kill: the host is killed with SIGKILL (macOS has no parent-death signal); whether its ``claude`` survives is recorded, and
   the next start must clean the orphan up. Done with the real ``claude`` (observation) and with a stand-in program that stays
   alive (required: it proves the clean-up).

``managed-host-check.json`` and ``.txt`` (and each host's ``host.log`` and ``events.jsonl``, which hold no secret) go to the
output folder. Exit status 1 when a required check failed.
"""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from types import SimpleNamespace
import uuid

BLOCK_HOOK = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command",
              "command": "printf '{\"decision\":\"block\",\"reason\":\"managed-host-check blocks every prompt\"}'"}]}]}}
STAND_IN = "#!/bin/sh\nexec sleep 3600\n"
TERMINAL_EVENTS = ("prompt_blocked", "turn_finished", "error", "exited")


class Report:
    def __init__(self, output: Path):
        self.output, self.data, self.failed = output, {"checks": [], "sections": {}}, False
        output.mkdir(parents=True, exist_ok=True)
        self.text = open(output / "managed-host-check.txt", "w", buffering=1)
        self.started = time.monotonic()

    def say(self, line=""):
        stamp = f"[{time.monotonic() - self.started:7.1f}s] "
        print(stamp + line, flush=True)
        self.text.write(stamp + line + "\n")

    def section(self, name, value):
        self.data["sections"][name] = value
        self.flush()

    def check(self, name, ok, detail="", required=True):
        self.data["checks"].append({"name": name, "ok": bool(ok), "required": required, "detail": detail})
        mark = "PASS " if ok else ("FAIL " if required else "NOTE ")
        self.say(mark + name + (": " + str(detail)[:400] if detail else ""))
        if required and not ok:
            self.failed = True
        self.flush()

    def flush(self):
        (self.output / "managed-host-check.json").write_text(json.dumps(self.data, indent=2, default=str) + "\n")


def _error(error):
    return f"{type(error).__name__}: {error}"


def _or_error(call):
    try:
        return call()
    except Exception as error:
        return _error(error)


def _tail(path, size=3000):
    try:
        return Path(path).read_bytes()[-size:].decode("utf-8", "replace")
    except OSError as error:
        return f"<{type(error).__name__}>"


def _bounded(value, limit=600):
    """A JSON-safe copy, or its text cut to `limit` characters."""
    text = json.dumps(value, default=str)
    return json.loads(text) if len(text) <= limit else text[:limit] + "..."


def _kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


class _Scenario:
    """One state folder, one workspace, one spec."""

    def __init__(self, context, name, executable, idle_seconds=0):
        self.executable, self.idle_seconds = executable, idle_seconds
        self.agent_id = str(uuid.uuid4())
        self.workspace = context.base / f"{name}-workspace"
        (self.workspace / ".claude").mkdir(parents=True)
        (self.workspace / ".claude/settings.json").write_text(json.dumps(BLOCK_HOOK))
        self.state = context.base / f"{name}-agents" / self.agent_id
        self.state.parent.mkdir(parents=True)
        self.state.mkdir(mode=0o700)
        removed = {variable: None for variable in context.sign_in.AUTH_OVERRIDE_VARIABLES}
        self.env = {**removed, "HOME": str(context.home), "CLAUDE_CONFIG_DIR": None, "DISABLE_TELEMETRY": "1",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    **context.install.launch_environment("claude")}

    def spec(self):
        return {"agent_id": self.agent_id, "folder": str(self.workspace), "executable": self.executable, "args": [],
                "env": self.env, "resume_session_id": None, "idle_seconds": self.idle_seconds}

    def start(self, context):
        launcher = context.launcher
        return launcher.start_host(self.state, self.spec(), launcher=launcher.DetachedLauncher(), timeout=60)


def _run_real(context, scenario, label):
    report, layout, client_module = context.report, context.layout, context.client
    native_binding, process_info = context.native_binding, context.process_info
    out = {"state_directory": str(scenario.state), "workspace": str(scenario.workspace)}
    started = time.monotonic()
    try:
        verified = scenario.start(context)
    except context.launcher.LaunchError as error:
        failed = out["start_failed"] = {
            "reason": error.reason, "detail": error.detail, "seconds": round(time.monotonic() - started, 1),
            "host_log": _tail(scenario.state / "host.log"), "host_json": layout.read_host(scenario.state),
            "events_file": layout.read_events_file(scenario.state)[-12:]}
        report.check(f"{label}: the host reaches ready with the real claude", False,
                     f"{error.reason}: {error.detail} after {failed['seconds']}s; "
                     f"host.log: {failed['host_log'][-300:]!r}")
        return out, None
    out["ready_after_seconds"] = round(time.monotonic() - started, 1)
    host_pid, claude_pid = verified.host_pid, verified.claude_pid
    record = layout.read_host(scenario.state)
    out["host_record"] = {k: record.get(k) for k in ("state", "host_pid", "claude_pid", "socket_path",
                                                     "socket_fallback", "session_id", "protocol")}
    report.check(f"{label}: the host reaches ready with the real claude", True,
                 f"{out['ready_after_seconds']}s, host pid {host_pid}, claude pid {claude_pid}")
    report.say(f"{label}: host record {out['host_record']}; claude is "
               f"{process_info.name(claude_pid) if claude_pid else None}")

    peer = {}
    try:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(5)
        connection.connect(record["socket_path"])
        peer["client_side"] = dict(zip(("pid", "uid"), layout.peer_credentials(connection)))
        connection.close()
        pair = socket.socketpair()
        peer["socketpair"] = dict(zip(("pid", "uid"), layout.peer_credentials(pair[0])))
        for end in pair:
            end.close()
    except OSError as error:
        peer["error"] = _error(error)
    out["peer_credentials"] = peer
    uid = os.getuid()
    report.check(f"{label}: peer credentials of the control socket name the host process and this user",
                 peer.get("client_side") == {"pid": host_pid, "uid": uid}, json.dumps(peer))
    report.check(f"{label}: peer credentials of a socketpair name this process",
                 peer.get("socketpair") == {"pid": os.getpid(), "uid": uid},
                 json.dumps(peer.get("socketpair")), required=False)
    # The product's client verifies the peer itself on every call.
    try:
        hello = client_module.HostClient(scenario.state, expect_instance=verified.instance, verify_peer=True).hello()
        out["hello_with_peer_check"] = {k: hello.get(k) for k in ("status", "state", "host_pid", "claude_pid")}
        report.check(f"{label}: HostClient with the peer check on gets a hello", hello.get("status") == "ok",
                     json.dumps(out["hello_with_peer_check"]))
    except client_module.HostUnavailable as error:
        report.check(f"{label}: HostClient with the peer check on gets a hello", False, f"{error.reason} {error}")

    identity = out["identity"] = {}
    for key, call in (
            ("host_identity", lambda: layout.process_identity(host_pid)),
            ("host_alive", lambda: layout.process_alive(host_pid, verified.host_identity)),
            ("host_command", lambda: layout.host_command(host_pid)),
            ("host_command_matches", lambda: layout.host_command_matches(host_pid, scenario.state)),
            ("claude_identity", lambda: layout.process_identity(claude_pid)),
            ("claude_alive", lambda: layout.process_alive(claude_pid, verified.claude_identity)),
            ("claude_parent", lambda: layout.parent_of(claude_pid)),
            ("claude_descends_from_host", lambda: layout.descends_from(claude_pid, host_pid)),
            ("claude_name", lambda: process_info.name(claude_pid)),
            ("claude_cmdline", lambda: process_info.cmdline(claude_pid)[:3]),
            ("claude_fields_length", lambda: len(process_info.fields(claude_pid))),
            ("claude_start_token", lambda: process_info.start_token(claude_pid)),
            ("host_ticks_from_fields", lambda: process_info.fields(host_pid)[19]),
            ("host_ticks_from_identity", lambda: layout.process_ticks(verified.host_identity))):
        identity[key] = _or_error(lambda: _bounded(call()))
    report.check(f"{label}: host identity, command line and the claude ancestry are readable and agree",
                 identity["host_alive"] is True and identity["host_command_matches"] is True
                 and identity["claude_alive"] is True and identity["claude_parent"] == host_pid
                 and identity["claude_descends_from_host"] is True
                 and identity["host_ticks_from_fields"] == identity["host_ticks_from_identity"],
                 json.dumps(identity)[:500])
    report.check(f"{label}: the real claude process is named 'claude' (the name the filters compare)",
                 identity["claude_name"] == "claude", str(identity["claude_name"]))

    record_file = scenario.workspace / native_binding.MANAGED_HOST_RECORD
    exists = record_file.is_file()
    hook = out["hook_side"] = {"record_exists": exists,
                               "record_mode": oct(record_file.stat().st_mode & 0o777) if exists else None}
    for key, pid in (("managed_host_for_claude", claude_pid), ("managed_host_for_this_process", os.getpid()),
                     ("managed_host_for_the_host_itself", host_pid)):
        hook[key] = _or_error(lambda: native_binding.managed_host(scenario.workspace, pid, scenario.agent_id))
    accepted = hook["managed_host_for_claude"]
    report.check(f"{label}: managed_host() accepts the real claude as the host's client",
                 isinstance(accepted, dict) and accepted.get("host_pid") == host_pid,
                 json.dumps(hook, default=str)[:400])
    others = ("managed_host_for_this_process", "managed_host_for_the_host_itself")
    report.check(f"{label}: managed_host() refuses a process that is not a claude",
                 all(hook[k] is None for k in others), json.dumps({k: hook[k] for k in others}, default=str))

    client = verified.client(timeout=15)
    message = str(uuid.uuid4())
    sent_at = time.monotonic()
    try:
        reply = client.send("Reply with the single word ok.", message, confirm_seconds=8, timeout=30)
    except client_module.HostUnavailable as error:
        reply = {"status": "unavailable", "reason": error.reason, "message": str(error)}
    out["send_reply"] = reply
    report.say(f"{label}: send -> {reply}")
    events, outcome, deadline = [], None, time.monotonic() + 90
    seen = 0
    while time.monotonic() < deadline:
        try:
            batch = client.events(since=seen, limit=200)
        except client_module.HostUnavailable as error:
            events.append({"type": "client_error", "reason": error.reason})
            break
        for event in batch.get("events", []):
            events.append({k: _bounded(v, 300) for k, v in event.items()
                           if k not in ("input", "suggestions", "result_text")})
            seen = max(seen, event["seq"])
            if event.get("type") in TERMINAL_EVENTS and outcome is None:
                outcome = event
        if outcome is not None:
            break
        time.sleep(0.3)
    out["events"], out["outcome_seconds"] = events, round(time.monotonic() - sent_at, 1)
    try:
        out["lookup"] = client.lookup(message)
        out["status_after_send"] = _bounded(client.status(), 1500)
    except client_module.HostUnavailable as error:
        out["lookup"] = {"unavailable": error.reason}
    kind, detail = "none", ""
    if outcome is not None:
        kind = outcome.get("type")
        shown = ("reason", "status", "text", "code", "message", "exit_code", "subtype", "num_turns", "duration_ms",
                 "blocked_message_uuids")
        detail = json.dumps({k: v for k, v in outcome.items() if k in shown}, default=str)[:300]
    types = [e.get("type") for e in events]
    out["outcome"] = {"type": kind, "detail": detail, "types_seen": types}
    report.say(f"{label}: outcome after {out['outcome_seconds']}s: {kind} {detail}; events {types}")
    report.check(f"{label}: sending a message ends in prompt_blocked or a recorded error (no model call)",
                 outcome is not None and kind in TERMINAL_EVENTS, f"{kind} {detail}")
    # Claude 2.1.269 blocks without a prompt_blocked event and ends a turn of zero turns instead.
    if kind == "prompt_blocked":
        out["hook_block"] = "prompt_blocked event"
    elif kind == "turn_finished" and outcome.get("num_turns") == 0:
        out["hook_block"] = "turn_finished with 0 turns and no prompt_blocked event"
    else:
        out["hook_block"] = "not seen"
    report.check(f"{label}: the hook blocked the prompt and the host reported prompt_blocked",
                 kind == "prompt_blocked", f"{out['hook_block']}: {kind} {detail}", required=False)
    return out, verified


def _exit_record(layout, scenario):
    record = layout.read_host(scenario.state) or {}
    return record, {"state": record.get("state"), "exit": record.get("exit")}


def _alive(layout, verified):
    """(claude alive, host alive)"""
    return (bool(verified.claude_pid and layout.process_alive(verified.claude_pid, verified.claude_identity)),
            layout.process_alive(verified.host_pid, verified.host_identity))


def _close_and_check(context, scenario, verified, label):
    layout = context.layout
    out = {}
    started = time.monotonic()
    try:
        out["close_reply"] = verified.client(timeout=15).close("graceful")
    except context.client.HostUnavailable as error:
        out["close_reply"] = {"unavailable": error.reason}
    gone = context.launcher.wait_until_gone(scenario.state, 40)
    out["gone"], out["seconds"] = gone, round(time.monotonic() - started, 1)
    record, out["final_record"] = _exit_record(layout, scenario)
    for _ in range(100):  # the lock is released a moment before the process is gone
        out["claude_alive_after_close"], out["host_alive_after_close"] = _alive(layout, verified)
        if not out["claude_alive_after_close"] and not out["host_alive_after_close"]:
            break
        time.sleep(0.1)
    out["socket_left"] = os.path.exists(record.get("socket_path") or "")
    out["token_left"] = (scenario.state / layout.TOKEN_FILE).exists()
    clean = (gone and not out["claude_alive_after_close"] and not out["host_alive_after_close"]
             and not out["token_left"])
    context.report.check(f"{label}: close ends the host, its claude and removes the credentials", clean,
                         json.dumps(out, default=str)[:500])
    return out


def _run_idle(context, executable, label):
    report = context.report
    scenario = _Scenario(context, "idle", executable, idle_seconds=3)
    try:
        verified = scenario.start(context)
    except context.launcher.LaunchError as error:
        report.check(f"{label}: the host starts", False, f"{error.reason}: {error.detail}")
        return {"start_failed": error.reason}
    started = time.monotonic()
    gone = context.launcher.wait_until_gone(scenario.state, 60)
    record, final = _exit_record(context.layout, scenario)
    out = {"gone": gone, "seconds_until_gone": round(time.monotonic() - started, 1), "final_record": final}
    out["claude_alive"], out["host_alive"] = _alive(context.layout, verified)
    reason = (record.get("exit") or {}).get("reason")
    report.check(f"{label}: an idle host closes itself (reason 'idle') and leaves no claude behind",
                 gone and reason == "idle" and not out["claude_alive"] and not out["host_alive"],
                 json.dumps(out, default=str)[:400])
    return out


def _run_hard_kill(context, executable, label, required):
    report, layout, launcher = context.report, context.layout, context.launcher
    scenario = _Scenario(context, "kill-" + label.split()[0], executable)
    try:
        first = scenario.start(context)
    except launcher.LaunchError as error:
        report.check(f"{label}: the first host starts", False, f"{error.reason}: {error.detail}", required=required)
        return {"start_failed": error.reason}
    old_claude, old_identity = first.claude_pid, first.claude_identity

    def orphan_runs():
        return bool(old_claude and layout.process_alive(old_claude, old_identity))

    os.kill(first.host_pid, signal.SIGKILL)
    free = launcher.wait_until_gone(scenario.state, 15)
    time.sleep(1.0)
    survived = orphan_runs()
    out = {"host_killed": True, "lock_free": free, "orphan_claude_pid": old_claude,
           "orphan_survived_the_host": survived}
    report.say(f"{label}: after SIGKILL of the host the lock is {'free' if free else 'still held'} and its claude "
               f"{'is still running' if survived else 'is gone'}")
    started = time.monotonic()
    second = None
    try:
        second = scenario.start(context)
    except launcher.LaunchError as error:
        out["second_start_failed"] = f"{error.reason}: {error.detail}"
        report.check(f"{label}: the next start after a hard kill succeeds", False, out["second_start_failed"],
                     required=required)
    out["second_start_seconds"] = round(time.monotonic() - started, 1)
    orphan_alive = out["orphan_alive_after_next_start"] = orphan_runs()
    if second is not None:
        out["new_claude_pid"] = second.claude_pid
        _close_and_check(context, scenario, second, label + " (second host)")
    seen = ("orphan_survived_the_host", "orphan_alive_after_next_start", "second_start_seconds",
            "second_start_failed")
    report.check(f"{label}: after a hard kill the next start leaves no orphaned claude",
                 second is not None and not orphan_alive, json.dumps({k: out.get(k) for k in seen}), required=required)
    if orphan_alive:
        _kill(old_claude)
    return out


def _processes_matching(markers):
    """(pid, ppid, command) of other processes whose command line contains a marker."""
    done = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True, timeout=30)
    found = []
    for line in done.stdout.splitlines():
        parts = line.split(None, 2)
        if (len(parts) == 3 and parts[0].isdigit() and int(parts[0]) != os.getpid()
                and any(marker in parts[2] for marker in markers)):
            found.append((int(parts[0]), int(parts[1]), parts[2][:300]))
    return found


def _scenarios(context, root):
    report, install = context.report, context.install
    if not install.installed("claude", root):
        report.say("claude is not installed in the folder: downloading it")
        install.start_download("claude")
        deadline = time.monotonic() + 900
        while install.status("claude", describe=False)["phase"] == "downloading" and time.monotonic() < deadline:
            time.sleep(1)
    real = str(install.stable_path("claude", root)) if install.installed("claude", root) else None
    report.check("the managed claude is installed", real is not None, str(real))
    stand_in = context.base / "stand-in-claude"
    stand_in.write_text(STAND_IN)
    stand_in.chmod(0o755)
    stand_in = str(stand_in)
    try:
        if real:
            scenario = _Scenario(context, "real", real)
            run, verified = _run_real(context, scenario, "real claude")
            report.section("real_claude", run)
            if verified is not None:
                report.section("real_claude_close", _close_and_check(context, scenario, verified, "real claude"))
            for name, copy in (("host.log", "real-host.log"), ("events.jsonl", "real-events.jsonl")):
                if (scenario.state / name).exists():
                    shutil.copy(scenario.state / name, report.output / copy)
            if verified is not None:
                report.section("idle_close", _run_idle(context, real, "idle close (real claude)"))
            else:
                report.section("idle_close", _run_idle(context, stand_in,
                                                       "idle close (stand-in; the real claude did not start)"))
            report.section("hard_kill_real", _run_hard_kill(context, real, "real claude hard kill", required=False))
        else:
            report.section("idle_close", _run_idle(context, stand_in, "idle close (stand-in)"))
        report.section("hard_kill_stand_in", _run_hard_kill(context, stand_in, "stand-in hard kill", required=True))
    except Exception:
        report.check("the scenarios run to the end", False, traceback.format_exc()[-800:])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path,
                        help="the Qorqbot folder the managed claude is (or will be) installed in")
    args = parser.parse_args()
    report = Report(args.output.resolve())
    root = args.root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    os.environ["QORQUT_FOLDER_ROOT"] = str(root)
    os.environ.pop("QORQUT_CLAUDE_EXECUTABLE", None)
    # Resolved: /tmp is a link on macOS and the hook-side check refuses linked paths.
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="qh-", dir="/tmp")))
    home = base / "home"
    home.mkdir()
    machine = {"platform": sys.platform, "machine": platform.machine(), "mac_version": platform.mac_ver()[0],
               "python": sys.version.split()[0], "work": str(base)}
    report.say("machine: " + json.dumps(machine))
    report.section("machine", machine)
    try:
        from qorqut import agent_cli_install as install, agent_cli_sign_in as sign_in, process_info
        from qorqut.bootstrap import native_binding
        from qorqut.managed_runtime import client as client_module, launcher, state as layout
    except Exception:
        report.check("the application's modules import", False, traceback.format_exc()[-600:])
        return 1
    _scenarios(SimpleNamespace(report=report, base=base, home=home, install=install, sign_in=sign_in,
                               process_info=process_info, native_binding=native_binding, client=client_module,
                               launcher=launcher, layout=layout), root)
    time.sleep(1.5)
    left = _processes_matching([str(base), "qorqut.managed_runtime.host", str(root / "tools")])
    report.section("processes_left", left)
    report.check("nothing is left running afterwards", not left, json.dumps(left)[:600])
    for pid, _, _ in left:
        _kill(pid)
    shutil.rmtree(base, ignore_errors=True)
    report.say("result: " + ("FAILED" if report.failed else "passed"))
    report.flush()
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
