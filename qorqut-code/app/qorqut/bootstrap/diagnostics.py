from __future__ import annotations

from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import shlex
import subprocess
import time

LOG = logging.getLogger(__name__)
PREPARED_IMPORT_TIMEOUT = 5
# Preparation always generates .qorqut/agentic through the stable helper, so its client is required too.
HELPER_MODULES = ("qorqut.bootstrap.claude_session", "qorqut.bootstrap.mcp_reconnect",
                  "qorqut.bootstrap.transcript_snapshot", "qorqut.agentic.client")


def _not_ready(reason, **more):
    return {"ready": False, "reason": reason, **more}


def _runnable(path):
    return path.is_file() and os.access(path, os.X_OK)
def command_executables(value):
    """The absolute programs of the ``command`` strings in a projection, without their arguments."""
    found, pending = set(), [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if isinstance(command := item.get("command"), str):
                try:
                    words = shlex.split(command)
                    if words and words[0].startswith("/"):
                        found.add(words[0])
                except ValueError:
                    pass
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return sorted(found)




class _ImportProbeFailure(Exception):
    pass


@lru_cache(maxsize=32)
def _verified_imports(executable, inode, mtime, code):
    """Only successes are cached, so a transient failure recovers on the next check."""
    started = time.monotonic()
    script = ("import importlib,json,sys;" + (f"sys.path.insert(0,{code!r});" if code else "")
              + f"[importlib.import_module(name) for name in {list(HELPER_MODULES)!r}];"
              + 'print(json.dumps(sorted({m.__file__ for m in sys.modules.values() '
              + 'if getattr(m,"__file__",None) and not m.__file__.startswith("<")})))')
    try:
        result = subprocess.run([executable, "-I", "-B", "-c", script], capture_output=True, text=True,
                                timeout=PREPARED_IMPORT_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.warning("Native helper probe unavailable: interpreter=%s elapsed=%.3fs error=%s",
                    executable, time.monotonic() - started, type(exc).__name__)
        raise _ImportProbeFailure("helper_probe_unavailable") from exc
    try:
        imports = json.loads(result.stdout) if result.returncode == 0 else None
        if not isinstance(imports, list) or not imports or not all(isinstance(path, str) for path in imports):
            raise ValueError("Invalid helper import inventory")
    except ValueError as exc:
        LOG.warning("Native helper import failed: interpreter=%s elapsed=%.3fs exit=%s stderr=%s",
                    executable, time.monotonic() - started, result.returncode, result.stderr[-2000:])
        raise _ImportProbeFailure("helper_import_failed") from exc
    return {"ready": True, "reason": "helper_import_verified", "imports": imports}


def _imports_ready(python, code=None):
    stat = python.stat()
    try:
        result = _verified_imports(str(python), stat.st_ino, stat.st_mtime_ns, code)
    except _ImportProbeFailure as failure:
        return _not_ready(failure.args[0])
    if any(not Path(path).is_file() for path in result["imports"]):
        return _not_ready("helper_import_missing")
    return result


def prepared_helpers(projection, workspace=None):
    runtime = projection.get("helper_runtime")
    if not runtime:
        try:
            settings = json.loads(Path(workspace).joinpath(".claude/settings.json").read_text())
            selected = next(path for path in command_executables(settings)
                            if "python" in Path(path).name or Path(path).name == "agent-helper")
            runtime = {"executable": selected, "stable": Path(selected).name == "agent-helper"}
        except (OSError, ValueError, StopIteration, TypeError):
            return _not_ready("helper_runtime_unobserved")
    executable = Path(runtime["executable"])
    if not _runnable(executable):
        return _not_ready("missing_executable")
    if not runtime.get("stable"):
        return _imports_ready(executable)
    try:
        current = executable.parent.parent / "runtime/agent-tools/current"
        manifest = json.loads(current.resolve(strict=True).joinpath("manifest.json").read_text())
        # The launcher enforces this allowlist; read it every time so a corrected one recovers without a restart.
        modules = manifest.get("modules") if isinstance(manifest, dict) else None
        if not isinstance(modules, list) or not all(isinstance(name, str) for name in modules):
            return _not_ready("helper_manifest_invalid")
        if missing := sorted(set(HELPER_MODULES) - set(modules)):
            return _not_ready("helper_module_unsupported", missing_modules=missing)
        python = Path(manifest["python"])
        if not _runnable(python):
            return _not_ready("missing_executable")
        return _imports_ready(python, manifest["code"])
    except (OSError, ValueError, KeyError):
        return _not_ready("helper_import_failed")
