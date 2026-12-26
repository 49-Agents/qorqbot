import hashlib
import json
from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut_system import locks, private_files

# never remove an id: progress saved with it would become unreadable
STEPS = ("assistant", "terminal", "start", "focus", "attention", "activity", "calendar", "journal",
         "projects", "signoffs", "learning", "context", "settings", "privacy", "connect-overview", "browser-setup",
         "chat", "connectors", "connect-more")
STATUSES = {"new", "in_progress", "skipped", "completed"}
HINTS = {"armed", "shown"}  # of signoff_hint: armed when a first walkthrough ends, shown once the dashboard showed it


def _read(path):
    if not path.exists():
        return None
    try:
        saved = json.loads(path.read_text())
        if (saved.get("version") == 1 and saved.get("status") in STATUSES and saved.get("step") in STEPS
                and saved.get("signoff_hint") in HINTS | {None}):
            return saved
    except (ValueError, AttributeError, TypeError):
        pass
    raise DomainError("configuration_unavailable", "Walkthrough progress could not be read")


def progress(runtime_directory, owner_id, change=None):
    """Read, or apply {"status", "step"} or {"signoff_hint": "shown"}; each keeps the other's part."""
    fresh = {"version": 1, "status": "new", "step": STEPS[0]}
    directory = Path(runtime_directory) / "dashboard-preferences"
    path = directory / (hashlib.sha256(owner_id.encode()).hexdigest() + "-onboarding.json")
    if change is None:
        return _read(path) or fresh
    walkthrough = (isinstance(change, dict) and set(change) == {"status", "step"}
                   and all(isinstance(value, str) for value in change.values())
                   and change["status"] in STATUSES and change["step"] in STEPS)
    if not walkthrough and not (isinstance(change, dict) and change == {"signoff_hint": "shown"}):
        raise DomainError("validation_error", "Supply a valid walkthrough status and step")
    directory.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        locks.acquire(lock)
        try:
            before = _read(path) or fresh
        except DomainError:
            before = fresh
        saved = {"version": 1, "status": before["status"], "step": before["step"]}
        if before.get("signoff_hint"):
            saved["signoff_hint"] = before["signoff_hint"]
        saved.update(change)
        if (walkthrough and before["status"] in ("new", "in_progress")
                and change["status"] in ("skipped", "completed")):
            saved.setdefault("signoff_hint", "armed")
        private_files.replace_entry(directory, path.name, json.dumps(saved).encode(), prefix=".onboarding-",
                                    chmod=False)
        private_files.sync_folder(directory)
    return saved
