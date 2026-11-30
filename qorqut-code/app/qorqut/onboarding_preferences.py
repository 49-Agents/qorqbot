"""Installation-local walkthrough progress, separate from operational records."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile

from qorqut_operations.contracts import DomainError

# Saved step ids, in walkthrough order. Removing an id makes saved progress unreadable, so ids are not removed. "terminal" and
# "start" belong to steps the walkthrough no longer has; they stay so progress saved earlier still loads (the dashboard resumes
# such progress at the next existing step), and nothing new is added for them.
STEPS = ("assistant", "terminal", "start", "focus", "attention", "activity", "calendar", "journal",
         "projects", "signoffs", "learning", "context", "settings", "privacy", "connect-overview", "browser-setup", "chat",
         "connectors", "connect-more")
STATUSES = {"new", "in_progress", "skipped", "completed"}
# The pointer at the first Signoff: "armed" when a first walkthrough ends (skipped or completed), "shown" once the dashboard has
# shown it. Installations whose walkthrough ended before this existed are never armed, so they never see it.
HINTS = {"armed", "shown"}


def _read(path):
    """The saved record, or None when nothing is saved; a record that cannot be read is an error."""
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
    """Read the walkthrough record, or apply ``change``: ``{"status", "step"}`` (walkthrough progress) or
    ``{"signoff_hint": "shown"}``. Each keeps the other's part."""
    default = {"version": 1, "status": "new", "step": STEPS[0]}
    directory = Path(runtime_directory) / "dashboard-preferences"
    path = directory / (hashlib.sha256(owner_id.encode()).hexdigest() + "-onboarding.json")
    if change is None:
        return _read(path) or default
    walkthrough = (isinstance(change, dict) and set(change) == {"status", "step"}
                   and isinstance(change["status"], str) and change["status"] in STATUSES
                   and isinstance(change["step"], str) and change["step"] in STEPS)
    hint = isinstance(change, dict) and change == {"signoff_hint": "shown"}
    if not walkthrough and not hint:
        raise DomainError("validation_error", "Supply a valid walkthrough status and step")
    directory.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            before = _read(path) or default
        except DomainError:
            before = default
        saved = {"version": 1, "status": before["status"], "step": before["step"]}
        if before.get("signoff_hint"):
            saved["signoff_hint"] = before["signoff_hint"]
        if walkthrough:
            saved.update(status=change["status"], step=change["step"])
            if (before["status"] in {"new", "in_progress"} and change["status"] in {"skipped", "completed"}
                    and "signoff_hint" not in saved):
                saved["signoff_hint"] = "armed"
        else:
            saved["signoff_hint"] = "shown"
        fd, temporary = tempfile.mkstemp(dir=directory, prefix=".onboarding-")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(saved, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return saved
