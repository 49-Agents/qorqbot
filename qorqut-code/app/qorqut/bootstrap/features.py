from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess


def _stamp(path):
    info = path.stat()
    return str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def executable_identity(executable):
    path = Path(shutil.which(str(executable)) or executable).resolve(strict=True)
    companions = []
    if path.name == "codex.js":  # the npm launcher runs a platform binary beside it
        companions = [_stamp(binary) for binary in
                      sorted(path.parent.parent.glob("node_modules/@openai/codex-*/vendor/*/bin/codex"))]
    return (*_stamp(path), json.dumps(companions))


@lru_cache(maxsize=32)
def _probe(identity):
    def usage(*arguments):
        try:
            result = subprocess.run([identity[0], *arguments, "--help"], stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=2, env={**os.environ, "NO_COLOR": "1"})
            return result.stdout if result.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    root = usage()
    if "codex" in root.lower():
        execute, resume, queue = usage("exec"), usage("exec", "resume"), usage("queue")
        found = {"json_events": "--json" in execute, "resume": "--json" in resume,
                 "isolated_configuration": "--ignore-user-config" in execute,
                 "queue": "--thread" in queue and "--message" in queue,
                 "hooks": "--dangerously-bypass-hook-trust" in root, "scoped_mcp": "--strict-config" in root}
    else:
        found = {"hooks": "--settings" in root and "--print" in root,
                 "scoped_mcp": "--mcp-config" in root and "--strict-mcp-config" in root,
                 "resume": "--resume" in root,
                 "json_events": "--output-format" in root and "stream-json" in root,
                 "isolated_configuration": all(
                     flag in root for flag in ("--setting-sources", "--tools", "--permission-mode", "--allowedTools"))}
    return {**found, "identity": list(identity), "verification": "executable_feature_surface",
            "native_session_observed": False}


def probe(executable):
    try:
        return _probe(executable_identity(executable))
    except OSError:
        return {"verification": "executable_unavailable", "native_session_observed": False}


def _contract(executable, records):
    identity = executable_identity(executable)
    return identity, Path(records) / (hashlib.sha256(json.dumps(identity).encode()).hexdigest() + ".json")


def checkpoint_supported(executable, records=None):
    # Help text cannot show correction lineage: only recorded evidence for this exact build counts.
    if records is None:
        from qorqut.installation import installation_config
        config = installation_config()
        records = Path(config["root"]) / "state/native-contracts" if config else None
    if records is None:
        return False
    try:
        identity, path = _contract(executable, records)
        value = json.loads(path.read_text())
        return value["identity"] == list(identity) and value["stop_hook_correction"] is True
    except (OSError, ValueError, KeyError):
        return False


def record_contract(executable, records, **features):
    from qorqut.release_worker.lifetime import atomic_json
    identity, path = _contract(executable, records)
    atomic_json(path, {"identity": list(identity), **features})


@lru_cache(maxsize=32)
def _browser_probe(identity):
    try:
        result = subprocess.run([identity[0], "--help"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=2)
        return result.returncode == 0 and all(word in result.stdout.lower() for word in
            ("snapshot", "connect", "eval", "--session", "--cdp", "--config"))
    except (OSError, subprocess.SubprocessError):
        return False


def browser_supported(executable, runtime):
    try:
        runtime = Path(runtime)
        parts = (Path(executable), runtime / "node/bin/node", runtime / "node_modules/agent-browser/package.json",
                 runtime / "node_modules/agent-browser/bin/agent-browser.js")
        stamps = [(name, inode, size, mtime) for name, _, inode, size, mtime in
                  (_stamp(path) for path in parts if path.exists())]
        return _browser_probe((str(executable), json.dumps(stamps)))
    except OSError:
        return False
