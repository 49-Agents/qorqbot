import json

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.contracts import DomainError

SUMMARY = {
    "type": "string", "minLength": 1, "maxLength": 500, "pattern": r"\S",
    "description": instruction_text("conversations-separate-summary-of-the-accompanying-full-message-use"),
}


def author(note, uow):
    """Adds who speaks and who recorded it to ``note`` itself."""
    principals = uow.repository("principals")
    speaker = note.get("author_id") or note["created_by"]
    recorder = note.get("recorder_id") or note["created_by"]
    speaking, recording = principals.get(speaker), principals.get(recorder)
    installation = uow.repository("installation").get("service")
    kind = speaking and speaking["kind"]
    note.update(created_by_name=speaking["display_name"] if speaking else "Unknown", author_kind=kind,
                is_owner=bool(installation and installation["owner_principal_id"] == speaker))
    if kind == "agent":
        registered = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (speaker,)).fetchone()
        if registered:
            note["presentation"] = json.loads(registered["profile_json"]).get("presentation", {})
    note.update(recorder_id=recorder, recorder_kind=recording and recording["kind"],
                recorder_name=recording["display_name"] if recording else "Unknown")
    return note


def participants(uow, identities):
    return [author({"created_by": identity}, uow) for identity in sorted(set(identities) - {None})]


def normalize_summary(value):
    if value is None:
        return None
    if isinstance(value, str) and len(value) <= 500 and (words := value.split()):
        return " ".join(words)
    raise DomainError("validation_error", "Message summary must contain nonblank text of at most 500 characters")
