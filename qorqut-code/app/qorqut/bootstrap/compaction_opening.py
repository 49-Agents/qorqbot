from contextlib import contextmanager
import hashlib
import json
from pathlib import Path

from qorqut_system import locks

from .client import path_has_symlink, write_json_private

PENDING = ".qorqut/compaction-opening.json"
WAIT = "This replacement is waiting for its Qorqut handoff opening. Work resumes when that opening arrives."
_UNREADABLE = (OSError, ValueError, KeyError, TypeError)
_LIMIT = 8 << 20


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read(path):
    if path_has_symlink(path):
        raise OSError("The compaction opening cannot follow symlinks")
    try:
        with path.open("rb") as stream:
            payload = stream.read(_LIMIT + 1)
    except FileNotFoundError:
        return None
    if len(payload) > _LIMIT:
        raise ValueError("Oversized compaction opening marker")
    value = json.loads(payload)

    def text(key):
        return isinstance(value.get(key), str) and value[key]

    if not (isinstance(value, dict) and all(map(text, ("handoff", "closed", "prompt", "text")))
            and value["prompt"] == _digest(value["text"]) and isinstance(value.get("unanswered"), list)
            and all(isinstance(item, str) for item in value["unanswered"])
            and all(type(value[key]) is bool for key in ("paused", "published", "auto_rearmed") if key in value)
            and isinstance(value.get("paused_at", ""), str)
            and (not value.get("published") or value.get("received"))
            and ("received" not in value or text("received"))):
        raise ValueError("Invalid compaction opening marker")
    return value


@contextmanager
def _guarded(workspace):
    path = Path(workspace) / PENDING
    with locks.lock(path.parent, path.name + ".lock", mode=0o600):
        yield path


def _amend(workspace, change):
    """Under the lock, merge what ``change(marker)`` returns into the marker; the new marker, or None."""
    with _guarded(workspace) as path:
        marker = _read(path)
        changes = change(marker) if marker else None
        if not changes:
            return None
        marker = {**marker, **changes}
        write_json_private(path, marker)
        return marker


def _remove(workspace, wanted):
    with _guarded(workspace) as path:
        marker = _read(path)
        if marker and wanted(marker):
            path.unlink()
            return True
        return False


def stage(workspace, handoff, closed, text, unanswered=()):
    """Publish the gate before the successor's native client can open."""
    with _guarded(workspace) as path:
        write_json_private(path, {"handoff": handoff, "closed": closed, "prompt": _digest(text),
                                  "text": text, "unanswered": list(unanswered)})


def pending(workspace, session, prompt):
    """None for an ordinary session, False while waiting, or the marker this prompt can release."""
    marker = _read(Path(workspace) / PENDING)
    if marker is None or marker["closed"] == session:
        return None
    matches = isinstance(prompt, str) and _digest(prompt) == marker["prompt"]
    if marker.get("received"):
        return False if matches or not marker.get("published") else None
    return marker if matches else False


def release(workspace, marker, session):
    """Record native prompt admission, unless a newer compaction replaced the marker."""
    return bool(_amend(workspace, lambda found: found == marker and {"received": session}))


def publish(workspace, handoff, session):
    _amend(workspace, lambda marker: marker["handoff"] == handoff and marker.get("received") == session
           and {"published": True})


def waiting(workspace, session):
    """Whether normal input must keep messages back for this pending successor."""
    try:
        marker = _read(Path(workspace) / PENDING)
    except _UNREADABLE:
        return True
    return bool(marker and marker["closed"] != session and not marker.get("published"))


def staged(workspace, handoff):
    marker = _read(Path(workspace) / PENDING)
    return marker if marker and marker["handoff"] == handoff else None


def pause(workspace, handoff, at=None):
    """Stop delivering after the automatic retries; ``at`` is when."""
    _amend(workspace, lambda marker: marker["handoff"] == handoff
           and {"paused": True, **({"paused_at": at} if at else {})})


def date_pause(workspace, handoff, at):
    _amend(workspace, lambda marker: marker["handoff"] == handoff and marker.get("paused") and {"paused_at": at})


def rearm_once(workspace, handoff):
    """The one automatic retry of a paused opening no prompt took up: the marker to deliver, or None."""
    return _amend(workspace, lambda marker: marker["handoff"] == handoff and marker.get("paused")
                  and not marker.get("received") and not marker.get("auto_rearmed")
                  and {"paused": False, "auto_rearmed": True})


def rearm(workspace):
    try:
        _amend(workspace, lambda marker: marker.get("paused") and not marker.get("received") and {"paused": False})
    except _UNREADABLE:
        pass


def paused_uncertain(workspace):
    """Paused after admission but unpublished: offer replacement instead of a delivery retry."""
    try:
        marker = _read(Path(workspace) / PENDING)
        return bool(marker and marker.get("paused") and marker.get("received") and not marker.get("published"))
    except _UNREADABLE:
        return False


def discard_paused(workspace):
    """An explicit New conversation removes a paused, unpublished opening."""
    try:
        return _remove(workspace, lambda marker: marker.get("paused") and not marker.get("published"))
    except _UNREADABLE:
        return False


def abandon(workspace, handoff):
    _remove(workspace, lambda marker: marker["handoff"] == handoff)
