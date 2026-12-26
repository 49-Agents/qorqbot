import importlib.util
import json
from pathlib import Path

# A standalone install without the instruction package must fail this import, so that the hook only records
# activity; the package itself is heavy and is imported where the recovery note is rendered.
if importlib.util.find_spec("qorqut_agentic") is None:
    raise ImportError("qorqut_agentic is not installed")

from qorqut.installation import installation_config
from . import handoff, recovery
from .client import load_registration, receipt_path as delivery_receipt_path, write_json_private


def emit(hook, registration_path, runtime, output, stream):
    """True when the response was handled here."""
    event = hook.get("hook_event_name")
    if (event not in ("PreToolUse", "PostToolUse", "PostToolUseFailure") or hook.get("agent_id")
            or hook.get("parent_session_id") or not (config := installation_config())):
        return False
    from .activity_hook import session_owner, with_context
    registration = load_registration(registration_path)
    session = hook["session_id"]
    owner = session_owner(runtime, session)
    if not owner:
        return False
    native = {"registration_id": registration["registration_id"], "session_id": session, "owner": owner,
              "runtime": runtime}
    path = handoff.result_path(Path(config["root"]), native)
    with recovery.locked(registration, session):
        item = handoff.read(path)
        if not handoff.same(item, native) or item.get("consumed") or item.get("error"):
            return False
        response = item["response"]
        previous = handoff.read(delivery_receipt_path(registration, session))
        episode = recovery.read(registration, session)
        # Only an unchanged configuration that an earlier receipt proves delivered.
        if (episode and episode.get("owner") not in (None, owner)
                or previous.get("registration_id") != registration["registration_id"]
                or previous.get("effective_config_id") != response["effective_config_id"]):
            return False
        if episode and episode.get("told"):
            from qorqut_agentic.behavior.instructions import from_prepared
            if text := from_prepared(registration_path).render("background-recovered"):
                output = with_context(output, event, text)
        stream.write(json.dumps(output, separators=(",", ":")) + "\n")
        stream.flush()
        write_json_private(path, {**item, "consumed": True})  # only after stdout succeeded
    if episode:
        recovery.clear(registration, session, failure_id=episode["failure_id"])
    return True
