from __future__ import annotations

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from . import state as layout
from .client import HostClient, HostUnavailable

DEFAULT_TIMEOUT = 30.0
CLOSE_REQUEST_TIMEOUT = 5.0
POLL_SECONDS = 0.1


def _lock_free(directory):
    return not layout.lock_held(directory / layout.LOCK_FILE)


def _record(directory):
    return layout.read_json(directory / layout.HOST_FILE) or {}


def _ask_to_close(directory, timeout):
    try:
        reply = HostClient(directory, timeout=timeout).close("graceful", timeout=timeout)
    except HostUnavailable as error:
        return {"asked": error.sent, "error": error.reason}
    return {"asked": True, "error": None if reply["status"] == "ok" else reply.get("reason")}


def end_by_pid(directory) -> dict:
    directory = Path(directory)
    record = _record(directory)
    verified = layout.recorded_alive(record, "host") and layout.host_command_matches(record["host_pid"], directory)
    host = verified and layout.terminate_process(record["host_pid"], record["host_identity"])
    client = (layout.recorded_alive(record, "claude")
              and layout.terminate_process(record["claude_pid"], record["claude_identity"]))
    return {"host": host, "client": client, "verified_host": verified}


def finish(directory) -> dict:
    try:
        return {"stale_client": bool(layout.clean_stale(directory))}
    except (OSError, ValueError):
        return {"stale_client": False}


def _without_host(directory):
    record = _record(directory)
    known = layout.read_host(directory)
    if any((directory / name).exists() for name in (layout.TOKEN_FILE, layout.SOCKET_FILE)) \
            or known and known["state"] in layout.LIVE_STATES or layout.recorded_alive(record, "claude"):
        return {"result": "cleaned", **finish(directory)}
    return {"result": "absent"}


def _at_once(work, directories):
    if not directories:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(directories))) as pool:
        return dict(zip(directories, pool.map(work, directories)))


def shutdown(instance_root, timeout: float = DEFAULT_TIMEOUT, *, close_timeout: float = CLOSE_REQUEST_TIMEOUT,
             sleep=time.sleep, clock=time.monotonic) -> dict:
    root = layout.state_root(SimpleNamespace(runtime=Path(instance_root, "operations", ".runtime")))

    def wait_for_locks(directories, seconds):
        deadline = clock() + seconds
        while (held := [item for item in directories if not _lock_free(item)]) and clock() < deadline:
            sleep(POLL_SECONDS)
        return held

    try:
        directories = [item for item in sorted(root.iterdir()) if item.is_dir() and not item.is_symlink()]
    except OSError:
        directories = []
    results, alive, orphaned = {}, [], []
    for directory in directories:
        if _lock_free(directory):
            results[directory] = _without_host(directory)
        else:       # held without its host: by a client that outlived it, and nobody is left to answer
            (alive if layout.recorded_alive(_record(directory), "host") else orphaned).append(directory)

    asked = _at_once(lambda item: _ask_to_close(item, close_timeout), alive)
    held = wait_for_locks(alive, max(0.0, float(timeout)))
    for directory in alive:
        if directory not in held:
            result = "closed" if asked[directory]["asked"] else "cleaned"
            results[directory] = {"result": result, "asked": asked[directory], **finish(directory)}
    for directory, ended in _at_once(end_by_pid, [*held, *orphaned]).items():
        entry = {"asked": asked.get(directory, {"asked": False, "error": "host_gone"}), **ended}
        if wait_for_locks([directory], 3.0):
            entry.update(result="remaining", reason="host_not_ended" if ended["verified_host"] else "host_unverified")
        else:
            gone_before = directory in orphaned and not ended["client"]
            entry.update(result="cleaned" if gone_before else "ended", **finish(directory))
        results[directory] = entry

    agents = [{"agent_id": item.name, **results[item]} for item in directories]
    remaining = [entry["agent_id"] for entry in agents if entry["result"] == "remaining"]
    return {"state_root": str(root), "ok": not remaining, "agents": agents, "remaining": remaining}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Close every managed agent host of one installation.")
    parser.add_argument("--instance-root", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    options = parser.parse_args(argv)
    if not 0 <= options.timeout <= 3600:
        parser.error("--timeout must be between 0 and 3600 seconds")
    report = shutdown(options.instance_root, options.timeout)
    print(json.dumps(report, sort_keys=True), flush=True)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
