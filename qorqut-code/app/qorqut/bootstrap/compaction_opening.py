"""Bound a managed replacement's first turn to the opening its controller prepared."""
import hashlib
import json
from pathlib import Path

from qorqut_system import locks

from .client import path_has_symlink, write_json_private

PENDING = ".qorqut/compaction-opening.json"
WAIT = "This replacement is waiting for its Qorqut handoff opening. Work resumes when that opening arrives."


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read(path):
    if path_has_symlink(path):
        raise OSError("The compaction opening cannot follow symlinks")
    try:
        with path.open("rb") as stream:
            limit = 8 << 20
            payload = stream.read(limit + 1)
        if len(payload) > limit:
            raise ValueError("Oversized compaction opening marker")
        value = json.loads(payload)
    except FileNotFoundError:
        return None
    if (not isinstance(value, dict) or any(not isinstance(value.get(key), str) or not value[key]
                                          for key in ("handoff", "closed", "prompt", "text"))
            or value["prompt"] != _digest(value["text"]) or not isinstance(value.get("unanswered"), list)
            or not all(isinstance(item, str) for item in value["unanswered"])
            or any(key in value and type(value[key]) is not bool for key in ("paused", "published", "auto_rearmed"))
            or "paused_at" in value and not isinstance(value["paused_at"], str)
            or value.get("published") and not value.get("received")
            or "received" in value and (not isinstance(value["received"], str) or not value["received"])):
        raise ValueError("Invalid compaction opening marker")
    return value


def stage(workspace, handoff, closed, text, unanswered=()):
    """Publish the gate before the successor's native client can open."""
    path = Path(workspace) / PENDING
    with locks.lock(path.parent, path.name + ".lock", mode=0o600):
        write_json_private(path, {"handoff": handoff, "closed": closed, "prompt": _digest(text),
                                  "text": text, "unanswered": list(unanswered)})


def pending(workspace, session, prompt):
    """None for ordinary sessions, False while waiting, or the exact marker the opening can release."""
    marker = _read(Path(workspace) / PENDING)
    if marker is None or marker["closed"] == session:
        return None
    matches = isinstance(prompt, str) and _digest(prompt) == marker["prompt"]
    if marker.get("received"):
        return False if matches or not marker.get("published") else None
    return marker if matches else False


def release(workspace, marker, session):
    """Record native prompt admission. A hook cannot release a newer compaction's guard."""
    path = Path(workspace) / PENDING
    with locks.lock(path.parent, path.name + ".lock", mode=0o600):
        if _read(path) != marker:
            return False
        write_json_private(path, {**marker, "received": session})
        return True


def publish(workspace, handoff, session):
    """Confirm that the completed hook response was published or observed natively."""
    path = Path(workspace) / PENDING
    with locks.lock(path.parent, path.name + ".lock", mode=0o600):
        marker = staged(workspace, handoff)
        if marker and marker.get("received") == session:
            write_json_private(path, {**marker, "published": True})


def waiting(workspace, session):
    """Whether the normal input path must retain messages for this pending successor."""
    try:
        marker = _read(Path(workspace) / PENDING)
    except (OSError, ValueError, KeyError, TypeError):
        return True
    return bool(marker and marker["closed"] != session and not marker.get("published"))


def staged(workspace, handoff):
    marker = _read(Path(workspace) / PENDING)
    return marker if marker and marker["handoff"] == handoff else None


def pause(workspace, handoff, at=None):
    """Stop trying to deliver the opening after automatic retries are exhausted; ``at`` is when."""
    path = Path(workspace) / PENDING
    with locks.lock(path.parent, path.name + ".lock", mode=0o600):
        marker = staged(workspace, handoff)
        if marker:
            write_json_private(path, {**marker, "paused": True, **({"paused_at": at} if at else {})})


def date_pause(workspace, handoff, at):
    """Give a paused opening that holds no usable pause time one, so its wait has a start."""
    path = Path(workspace) / PENDING
    with locks.lock(path.parent, path.name + ".lock", mode=0o600):
        marker = staged(workspace, handoff)
        if marker and marker.get("paused"):
            write_json_private(path, {**marker, "paused_at": at})


def rearm_once(workspace, handoff):
    """The one automatic retry of a paused opening no native prompt has taken up: the marker to deliver, or None."""
    path = Path(workspace) / PENDING
    with locks.lock(path.parent, path.name + ".lock", mode=0o600):
        marker = staged(workspace, handoff)
        if not marker or not marker.get("paused") or marker.get("received") or marker.get("auto_rearmed"):
            return None
        marker = {**marker, "paused": False, "auto_rearmed": True}
        write_json_private(path, marker)
        return marker


def rearm(workspace):
    """An owner retry may restart delivery when no native prompt has taken up the opening."""
    path = Path(workspace) / PENDING
    try:
        with locks.lock(path.parent, path.name + ".lock", mode=0o600):
            marker = _read(path)
            if marker and marker.get("paused") and not marker.get("received"):
                write_json_private(path, {**marker, "paused": False})
    except (OSError, ValueError, KeyError, TypeError):
        return


def _paused_uncertain(marker):
    return bool(marker and marker.get("paused") and marker.get("received") and not marker.get("published"))


def paused_uncertain(workspace):
    """Whether normal input can offer explicit owner replacement instead of delivery retry."""
    try:
        return _paused_uncertain(_read(Path(workspace) / PENDING))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def discard_paused(workspace):
    """Honor an explicit owner's New conversation: remove an opening that is paused and not published, whether or not a
    prompt ever took it up. A published opening and one that is still being tried are left alone."""
    path = Path(workspace) / PENDING
    try:
        with locks.lock(path.parent, path.name + ".lock", mode=0o600):
            marker = _read(path)
            if marker and marker.get("paused") and not marker.get("published"):
                path.unlink()
                return True
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return False


def abandon(workspace, handoff):
    path = Path(workspace) / PENDING
    with locks.lock(path.parent, path.name + ".lock", mode=0o600):
        marker = _read(path)
        if marker and marker["handoff"] == handoff:
            path.unlink()
