import json
import os
from pathlib import Path
import tempfile
import time

from qorqut.atomic_write import atomic_write as _atomic_write
from qorqut_system.errors import LayerError
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import locks, private_files

CONSENT_FILE = "agent-trust.json"
WRITE_ATTEMPTS = 3  # the CLI rewrites its file while it runs
TRUSTED, ALREADY, UNAVAILABLE = "trusted", "already_trusted", "unavailable"


def marker_path(runtime_directory) -> Path:
    return Path(runtime_directory) / CONSENT_FILE


def consent(runtime_directory, change=None) -> dict:
    """Read, or with `change` = {"granted": bool} grant or revoke."""
    path = marker_path(runtime_directory)
    if change is not None:
        if not isinstance(change, dict) or set(change) != {"granted"} or not isinstance(change["granted"], bool):
            raise DomainError("validation_error", "Supply granted: true or false")
        if change["granted"]:
            _atomic_write(path, json.dumps({"version": 1, "granted_at": utc_now()}).encode(), mode=0o600)
        else:
            path.unlink(missing_ok=True)
    granted_at = None
    if path.exists():
        try:
            saved = json.loads(path.read_text())
            if saved.get("version") == 1:
                granted_at = saved["granted_at"]
        except (ValueError, AttributeError, KeyError, OSError):
            pass
        if not isinstance(granted_at, str):
            raise DomainError("configuration_unavailable", "Agent trust consent could not be read")
    return {"version": 1, "granted": granted_at is not None, "granted_at": granted_at}


def user_environment(environ=None) -> dict:
    """The invoking user's HOME and CLAUDE_CONFIG_DIR (the Mac app's service has a HOME of its own)."""
    environ = os.environ if environ is None else environ
    try:
        native = json.loads(environ.get("QORQUT_NATIVE_USER_ENV") or "{}")
    except ValueError:
        native = None
    native = native if isinstance(native, dict) else {}
    home, config = (native.get(key, environ.get(key)) for key in ("HOME", "CLAUDE_CONFIG_DIR"))
    return {"HOME": home or str(Path.home()), "CLAUDE_CONFIG_DIR": config}


def claude_file(env) -> Path:
    return Path(env["CLAUDE_CONFIG_DIR"] or env["HOME"]) / ".claude.json"


def folder_keys(folder) -> list[str]:
    """The folder as given and, if different, resolved; never an enclosing repository."""
    lexical = os.path.abspath(str(folder))
    return list(dict.fromkeys((lexical, os.path.realpath(lexical))))


def trust_claude(path: Path, folders) -> str:
    """UNAVAILABLE also for a missing file: Claude Code has not been signed in yet."""
    path = Path(os.path.realpath(path))
    for _ in range(WRITE_ATTEMPTS):
        try:
            before, data = path.stat(), json.loads(path.read_bytes())
        except (OSError, ValueError):
            return UNAVAILABLE
        projects = data.setdefault("projects", {}) if isinstance(data, dict) else None
        if not isinstance(projects, dict):
            return UNAVAILABLE
        changed = False
        for key in folders:
            entry = projects.get(key)
            entry = entry if isinstance(entry, dict) else {}
            if entry.get("hasTrustDialogAccepted") is not True:
                projects[key], changed = {**entry, "hasTrustDialogAccepted": True}, True
        if not changed:
            return ALREADY
        if _replace_if_unchanged(path, before, (json.dumps(data, indent=2) + "\n").encode()):
            return TRUSTED
        time.sleep(0.05)
    return UNAVAILABLE


def ensure(runtime_directory, folder, environ=None) -> dict | None:
    if not marker_path(runtime_directory).exists():
        return None
    env, keys = user_environment(environ), folder_keys(folder)
    return {"claude": trust_claude(claude_file(env), keys)}


def owner_view(runtime, change=None, agent_id=None, environ=None) -> dict:
    """Granting also records trust for every active global agent now; `agent_id` is accepted and unused."""
    from qorqut.agents.global_scope import active_global
    from qorqut.composition.locations import agent_workspace
    saved = consent(runtime.paths.runtime, change)
    recorded = {}
    if change is not None and saved["granted"]:
        with runtime.database.read() as uow:
            agents = [row["agent_id"] for row in uow.connection.execute(
                "SELECT agent_id FROM agent_profiles WHERE status='active'")
                if active_global(uow.connection, row["agent_id"]) is not None]
        for agent in agents:
            recorded[agent] = ensure(runtime.paths.runtime, agent_workspace(runtime.paths, agent), environ)
    return {**saved, "clients": clients(environ), **({"recorded": recorded} if recorded else {})}


def clients(environ=None) -> dict:
    return {"claude": claude_file(user_environment(environ)).is_file()}


def _own_stat(path: Path):
    try:
        holder = private_files.open_folder(path.parent)
        try:
            return private_files.stat_entry(holder, path.name)
        finally:
            holder.close()
    except (OSError, LayerError):
        return None


def _replace_if_unchanged(path: Path, before, content: bytes) -> bool:
    """Atomic replace unless the file changed since the stat `before` (None: it did not exist)."""
    def stamp(found):
        return found and (found.st_mtime_ns, found.st_size)

    # serializes Qorqbot's own writers; the CLI takes no part, hence the comparison
    lock_path = Path(tempfile.gettempdir()) / f"qorqbot-cli-trust-{private_files.user_key()}.lock"
    with lock_path.open("a") as lock, locks.held(lock):
        try:
            current = path.stat()
        except FileNotFoundError:
            current = None
        if stamp(current) != stamp(before):
            return False
        mode = 0o600
        if before is not None:
            mode = private_files.mode_of(before)
            own = _own_stat(path)
            if own is not None and private_files.is_private(own):
                mode &= 0o700  # keeps the layer's private access list where a mode cannot say it
        _atomic_write(path, content, mode=mode)
    return True


def main(argv=None) -> int:
    """`ensure`, run by an agent shell before claude: it never stands in the way of the launch."""
    import argparse
    parser = argparse.ArgumentParser(prog="qorqut.agent_trust")
    parser.add_argument("command", choices=["ensure"])
    parser.add_argument("--runtime", required=True)
    parser.add_argument("--folder", required=True)
    args = parser.parse_args(argv)
    try:
        ensure(args.runtime, args.folder)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
