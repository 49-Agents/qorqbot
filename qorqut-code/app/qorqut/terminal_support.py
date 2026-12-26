from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time

TMUX_MISSING, TMUX_BROKEN = "tmux_missing", "tmux_broken"
CACHE_SECONDS = 30.0
VERSION_TIMEOUT = 5
REASONS = {TMUX_MISSING: "Terminals need tmux, which is not installed on this computer.",
           TMUX_BROKEN: "The tmux on this computer does not start, so Terminals cannot be used."}

_lock = threading.Lock()
_cached: tuple[float, dict] | None = None


def find_tmux():
    return shutil.which("tmux")


def _probe(which=find_tmux, run=subprocess.run) -> dict:
    path, printed = which() or None, ""
    if path:
        try:
            done = run([path, "-V"], capture_output=True, text=True, timeout=VERSION_TIMEOUT, check=False)
            if done.returncode == 0:
                printed = (done.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            pass
    reason = None if printed else TMUX_BROKEN if path else TMUX_MISSING
    number = re.search(r"[0-9][0-9A-Za-z.\-]*", printed)
    return {"available": reason is None, "reason": reason, "detail": REASONS.get(reason), "path": path,
            "version": number[0] if number else printed or None}


def availability(*, refresh=False, which=find_tmux, run=subprocess.run, clock=time.monotonic) -> dict:
    """Cached for `CACHE_SECONDS`, so a Settings read does not start a process each time."""
    global _cached
    now = clock()
    with _lock:
        if _cached and not refresh and now - _cached[0] < CACHE_SECONDS:
            return dict(_cached[1])
    result = _probe(which, run)
    with _lock:
        _cached = (now, result)
    return dict(result)
