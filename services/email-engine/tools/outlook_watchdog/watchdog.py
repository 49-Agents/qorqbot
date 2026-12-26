"""Small, bounded recovery for the dedicated Outlook browser; no email ledger writes.

Read-only probes never wait for the sender. The existing engine flock stays
held only during restart and verification.
Only two failed probes within two minutes can trigger recovery. An unsuccessful
restart latches until a healthy probe, and successful recoveries have a cooldown.
"""
import argparse
import contextlib
import fcntl
import json
import math
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit

ENGINE = "bazarlyk-email-engine.service"
BROWSER = "qorqut-outlook-browser.service"
STATE = Path("/var/lib/qorqut-outlook-watchdog/state.json")
HEALTH = STATE.with_name("health.json")
NOTIFY_CONFIG = Path("/etc/qorqut-email/outlook-watchdog-notify.json")
LOCK = Path("/var/lib/qorqut-email/fastmail.sqlite3.outlook.lock")
RUNTIME_ROOT = "/opt/qorqut-email/runtime/"
# Seconds.
COOLDOWN = 1800
FAILURE_WINDOW = 120
LOCK_ALERT_AFTER = 120
RECOVERABLE = {"connection_failed", "mailbox_not_ready"}
SETTLED = {"healthy", "login_required", "configuration_error"}
ATTENTION = {"needs_attention", "login_required", "configuration_error", "cooldown"}


def run(args, **options):
    return subprocess.run(args, capture_output=True, text=True, check=True, **options)


def unit_value(unit, field):
    return run(["/usr/bin/systemctl", "show", unit, "-p", field, "--value"], timeout=5).stdout.strip()


def runtime():
    """The probe's configuration, read from the running engine; None while a service is stopped on purpose."""
    if any(unit_value(unit, "ActiveState") != "active" for unit in (ENGINE, BROWSER)):
        return None
    pid = unit_value(ENGINE, "MainPID")
    if not pid.isdigit() or int(pid) < 1:
        raise ValueError("engine_not_running")
    process = Path("/proc", pid)
    env = dict(entry.split("=", 1) for entry in (process / "environ").read_text().split("\0") if "=" in entry)
    python, *arguments = (process / "cmdline").read_bytes().split(b"\0")
    python = python.decode()
    if (not python.startswith(RUNTIME_ROOT) or arguments[:3] != [b"-I", b"-m", b"engine_email"]
            or env.get("EMAIL_DATABASE") != str(LOCK).removesuffix(".outlook.lock")):
        raise ValueError("engine_identity_changed")
    # Asked of the running interpreter, so that a new release is followed without a change here.
    package = run([python, "-I", "-c", "import importlib.util, pathlib; "
        "print(pathlib.Path(importlib.util.find_spec('engine_email').origin).parent)"], timeout=5).stdout.strip()
    node = shutil.which("node", path=env.get("PATH", ""))
    if not package.startswith(RUNTIME_ROOT) or not node:
        raise ValueError("runtime_unavailable")
    config = json.loads(Path(env["EMAIL_OUTLOOK_WEB_FILE"]).read_text())
    return {"node": node, "bridge_root": package, **{key: config[key] for key in ("cdp_url", "address", "account_ref")}}


@contextlib.contextmanager
def browser_lock(path=LOCK, wait=8):
    """Yields whether the engine's own lock was taken within wait seconds. The file is never created: another inode
    would not keep the sender out."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        deadline, acquired = time.monotonic() + wait, False
        while not acquired:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        if acquired and os.fstat(descriptor).st_ino != path.stat().st_ino:
            raise ValueError("lock_replaced")
        yield acquired
    finally:
        os.close(descriptor)


def probe(config):
    try:
        reply = run([config["node"], str(Path(__file__).with_name("probe.mjs"))], input=json.dumps(config), timeout=17)
        status = json.loads(reply.stdout)["status"]
    except subprocess.TimeoutExpired:
        return "connection_failed"
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError):
        return "configuration_error"
    return status if status in RECOVERABLE | SETTLED else "configuration_error"


def load_state(path):
    if not path.exists():
        return {}
    state = json.loads(path.read_text())
    if not isinstance(state, dict) or not all(type(state[key]) in {int, float} and 0 <= state[key] < math.inf
            for key in ("failures", "last_failure_at", "last_restart_at") if key in state):
        raise ValueError("invalid_state")
    return state


def save_state(state, path=STATE, mode=0o600):
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fresh = path.with_suffix(".new")
    descriptor = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    with os.fdopen(descriptor, "w") as file:
        os.fchmod(descriptor, mode)
        file.write(json.dumps(state, sort_keys=True) + "\n")
        file.flush()
        os.fsync(descriptor)
    os.replace(fresh, path)


def decide(previous, status, now):
    """(next state, whether to restart the browser)"""
    state = {**previous, "checked_at": now, "probe": status}
    if status not in RECOVERABLE:
        state.update(failures=0, status=status, restart_attempted=status != "healthy")
        if status == "healthy":
            state.pop("lock_wait_since", None)
        return state, False
    recent = 0 <= now - previous.get("last_failure_at", 0) <= FAILURE_WINDOW
    failures = min(2, previous.get("failures", 0) + 1) if recent else 1
    if previous.get("restart_attempted"):  # One restart per outage: only a healthy probe allows the next.
        verdict = "needs_attention"
    elif failures < 2:
        verdict = "first_failure"
    elif "last_restart_at" in previous and now - previous["last_restart_at"] < COOLDOWN:
        verdict = "cooldown"
    else:
        verdict = "recovery_wait"
    state.update(failures=failures, last_failure_at=now, status=verdict)
    return state, verdict == "recovery_wait"


def restart_and_verify(config):
    try:
        run(["/usr/bin/systemctl", "restart", BROWSER], timeout=65)
    except (OSError, subprocess.SubprocessError):
        return "restart_failed"
    deadline, status = time.monotonic() + 30, None
    while status is None or status not in SETTLED and time.monotonic() < deadline:
        time.sleep(2)
        status = probe(config)
    return status


def tick(config, previous, save=save_state, check=probe, restart=restart_and_verify, now=None, lock=browser_lock,
        clock=time.time):
    status = check(config)
    now = clock() if now is None else now
    state, due = decide(previous, status, now)
    save(state)
    if not due:
        return state
    with lock() as acquired:
        if not acquired:
            if now - state.setdefault("lock_wait_since", now) >= LOCK_ALERT_AFTER:
                state["status"] = "needs_attention"
        elif (status := check(config)) not in RECOVERABLE:  # It recovered while the sender finished.
            state, _ = decide(state, status, clock())
        else:
            state.update(status="restarting", restart_attempted=True, last_restart_at=clock())
            state.pop("lock_wait_since", None)
            save(state)  # Before the restart, so that a crash cannot lead to a second one.
            status = restart(config)
            state.update(probe=status, checked_at=clock(), failures=0)
            if status == "healthy":
                state.update(status=status, restart_attempted=False, recovered_at=clock())
            else:
                state["status"] = status if status == "login_required" else "needs_attention"
        save(state)
    return state


def publish_health(state, account_ref, path=HEALTH):
    """Readable by the engine's user, so it holds no address and no secret."""
    reason = state.get("probe")
    status = {"healthy": "healthy", "login_required": "login_required", "maintenance": "unknown"}.get(reason, "unavailable")
    save_state({"account_ref": account_ref, "status": status, "checked_at": state["checked_at"], "reason": reason,
        "recovery": state["status"], "notification": state.get("notification_status", "none")}, path, mode=0o644)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def load_service(path):
    """(origin of the local service, agent id)"""
    config = json.loads(path.read_text())
    origin, agent = config["qorqbot_url"], config["ordubashy_agent_id"]
    if not isinstance(origin, str) or not isinstance(agent, str):
        raise ValueError("notification_config_invalid")
    origin = origin.rstrip("/")
    url = urlsplit(origin)
    if (url.scheme not in {"http", "https"} or not url.hostname or url.path or url.query or url.fragment
            or url.username is not None or url.password is not None):
        raise ValueError("notification_config_invalid")
    url.port  # Raises ValueError for a malformed port.
    return origin, str(uuid.UUID(agent))


def call_service(origin, operation, arguments):
    # The service knows its owner by the Origin of a local request, so there is no key to send.
    request = urllib.request.Request(f"{origin}/api/root/operations/{operation}", method="POST",
        data=json.dumps(arguments).encode(), headers={"Content-Type": "application/json", "Origin": origin})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    try:
        with opener.open(request, timeout=5) as response:
            body = response.read(65537)
    except urllib.error.HTTPError as error:
        error.close()
        raise ValueError("notification_rejected") from None
    reply = json.loads(body) if len(body) <= 65536 else None
    if not isinstance(reply, dict) or reply.get("status") != "ok":
        raise ValueError("notification_rejected")
    return reply.get("data")


def notify_owner(event, path=NOTIFY_CONFIG):
    origin, agent = load_service(path)
    call_service(origin, "agents_message_send", {"to_agent_id": agent,
        "message": "\n\n".join((event["title"], event["text"], event["reason"],
            f"Alert {event['event_key']} ({event['state']}).")),
        "idempotency_key": f"outlook-watchdog:{event['event_key']}:{event['alert_id']}"})


def check_notifications(path=NOTIFY_CONFIG):
    origin, agent = load_service(path)
    data = call_service(origin, "agents_message_recipients", {})
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not any(isinstance(item, dict) and item.get("agent_id") == agent for item in items):
        raise ValueError("notification_recipient_missing")


def report_attention(state, send=notify_owner, save=lambda state: None):
    """Sends one alert per change between firing and resolved; a failed one is repeated with the same id."""
    known, pending = state.get("alert_state"), state.get("alert_pending")
    if state["status"] in ATTENTION:
        target, title, text = "firing", "Outlook sender unavailable", (
            "Outlook is not responding or requires attention. Approved emails may remain queued. "
            "Inspect the Outlook desktop and watchdog health.")
    elif state["status"] == "healthy" and (known == "firing" or pending is not None):
        target, title, text = "resolved", "Outlook sender recovered", (
            "The Outlook mailbox responds again. Check send receipts for delivery progress.")
    else:
        return state
    if target == known and pending is None:
        return state
    if pending != target or not state.get("alert_id"):
        state["alert_id"] = uuid.uuid4().hex
    state["alert_pending"] = target
    save(state)  # Before the call, so that a lost answer is followed up.
    try:
        send({"event_key": "outlook-browser-health", "state": target, "alert_id": state["alert_id"], "title": title,
            "text": text, "reason": "Email sending depends on this mailbox; queued does not mean sent."})
    except Exception:
        state["notification_status"] = "failed"
    else:
        state.update(alert_state=target, notification_status="queued")
        del state["alert_pending"], state["alert_id"]
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true", help="probe only; never restart or save state")
    parser.add_argument("--check-notifications", action="store_true",
        help="ask the service for its recipients; never send, restart or save state")
    args = parser.parse_args()
    previous, config = {}, None

    def persist(state):
        save_state(state)
        publish_health(state, config["account_ref"])

    try:
        if args.check_notifications:
            check_notifications(NOTIFY_CONFIG)
            print(json.dumps({"notification_gateway": "reachable"}))
            return
        config = runtime()
        if config is None:
            if not args.check_only:
                publish_health({"probe": "maintenance", "status": "maintenance_skip", "checked_at": time.time()}, None)
            print(json.dumps({"status": "maintenance_skip"}))
            return
        if args.check_only:
            print(json.dumps({"status": probe(config)}))
            return
        previous = load_state(STATE)
        state = tick(config, previous, save=persist)
        report_attention(state, save=persist)
        persist(state)
        if any(state.get(key) != previous.get(key) for key in ("status", "last_restart_at")):
            print(json.dumps(state, sort_keys=True))
        if state["status"] in ATTENTION or state.get("notification_status") == "failed":
            raise SystemExit(1)
    except Exception:
        # The exception itself may name paths or accounts and is never printed.
        if not args.check_only and not args.check_notifications:
            with contextlib.suppress(Exception):  # Without a new health file the old one expires.
                state = {**previous, "status": "configuration_error", "probe": "configuration_error",
                    "checked_at": time.time(), "restart_attempted": True}
                report_attention(state, save=save_state)
                save_state(state)
                publish_health(state, config.get("account_ref") if config else None)
        print(json.dumps({"status": "configuration_error", "action": "no_restart"}))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
