from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import threading

from qorqut_operations.contracts import DomainError, canonical_hash, new_id, plain, utc_now
from qorqut_operations.storage.repositories import decode_row
from qorqut.atomic_write import atomic_write as _atomic_write
from qorqut.management.identity import installation_owner

TOOL = re.compile(r"^mcp__claude_ai_([A-Za-z0-9_-]{1,80}?)__([A-Za-z0-9_-]{1,120})$")
APPROVAL_LIFETIME = timedelta(hours=24)
MAX_SHOWN = 7000
USED_FILE = "connector-gate-used.json"
_lock = threading.Lock()


def _time(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def decide(rows, owner, used, now):
    """(outcome, row) from the first row that counts; rows are those of one exact call, newest first."""
    for row in rows:
        if row["id"] in used:
            continue
        if row["state"] == "pending":
            return "pending", row
        if row["state"] == "answered":
            answer = row["decision_json"] or {}
            at = _time(answer.get("at"))
            if at is not None and now - at <= APPROVAL_LIFETIME and owner and answer.get("by") == owner:
                return "approved" if answer.get("selected_choices") == ["approve"] else "declined", row
    return "none", None


# shown first, in this order; the other fields follow by name
FIRST_FIELDS = ("to", "cc", "bcc", "channel", "recipient", "subject", "title", "text", "message", "body")


def _line(key, value):
    if not isinstance(value, str):
        joinable = isinstance(value, list) and value and all(isinstance(i, str) and "," not in i for i in value)
        value = ", ".join(value) if joinable else json.dumps(value, ensure_ascii=False, sort_keys=True)
    # Indented continuation lines cannot pose as another field.
    return f"{key.replace('_', ' ').capitalize()}: " + value.replace("\n", "\n    ")


def readable(tool_input):
    rank = {name: place for place, name in enumerate(FIRST_FIELDS)}
    order = sorted(tool_input, key=lambda key: (rank.get(key.lower(), len(rank)), key))
    return "\n".join(_line(key, tool_input[key]) for key in order) or "(no details)"


def _used(path, now):
    try:
        saved = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    return {key: value for key, value in saved.items()
            if (at := _time(value)) is not None and now - at <= APPROVAL_LIFETIME * 2}


def _deny(reason):
    return {"decision": "deny", "reason": reason}


def check(runtime, context, tool_name, tool_input):
    match = TOOL.fullmatch(tool_name) if isinstance(tool_name, str) else None
    if match is None or not isinstance(tool_input, dict):
        raise DomainError("validation_error", "This is not a Claude connector call")
    service, action = (part.replace("_", " ") for part in match.groups())
    shown = readable(tool_input)
    if len(shown) > MAX_SHOWN:
        return _deny(f"This {service} action is too long for the owner to review in a Signoff, so it was blocked. "
                     "Shorten it and try again.")
    request_key = "connector-gate:" + canonical_hash({"tool": tool_name, "input": plain(tool_input)})
    path = Path(runtime.paths.runtime) / USED_FILE
    with _lock:
        now = datetime.now(timezone.utc)
        used = _used(path, now)
        with runtime.database.read() as uow:
            owner = installation_owner(uow)
            found = uow.connection.execute(
                "SELECT * FROM signoffs WHERE proposer_principal_id=? AND request_key=? AND category='input_request' "
                "AND superseded_by_id IS NULL ORDER BY created_at DESC LIMIT 20",
                (context.principal_id, request_key)).fetchall()
        outcome, row = decide([decode_row(item) for item in found], owner, used, now)
        if outcome == "approved":
            # Recorded before the release: a lost reply costs a new approval, never a second send.
            _atomic_write(path, json.dumps({**used, row["id"]: utc_now()}).encode(), mode=0o600)
            return {"decision": "allow"}
        if outcome == "declined":
            return _deny(f"The owner did not approve this {service} action (Signoff {row['id']}). "
                         "Do not try it another way. Read their response with signoffs_get.")
        if outcome == "none":
            form = {
                "title": f"Approve {service}: {action}"[:200], "kind": "request", "selection_mode": "single",
                "response_policy": "owner_only", "selection_required": True,
                "explanation": f"An agent wants to use {service} ({action}). Nothing happens unless you approve. "
                               f"Exactly what it will submit:\n\n{shown}",
                "choices": [{"id": "approve", "label": "Approve", "explanation": "Allow this exact action once."},
                            {"id": "decline", "label": "Decline", "explanation": "Do not do this."}]}
            result = runtime.application.invoke(context, "signoffs_input_create",
                                                {"request_key": request_key, "scope": "global", "form": form},
                                                {"idempotency_key": "connector-gate:" + new_id()})
            if result.status != "ok":
                return _deny(f"This {service} action was blocked because Qorqbot could not ask the owner to approve "
                             "it. Tell the owner and try again later.")
            row = result.data["signoff"]
    return _deny(f"This {service} action needs the owner's approval, so it was blocked. Signoff {row['id']} shows "
                 "them exactly what it will submit. Tell the owner in Chat, and do something else until they answer. "
                 "After they approve, make this identical call again. A changed call needs a new approval.")
