import json

from qorqut.installation import app_manifest


def _integration(uow, row):
    from qorqut.bootstrap.codex_session import owner_alive
    from qorqut.bootstrap.diagnostics import prepared_helpers
    binding = json.loads(row["binding_json"])
    owner, target, registered = (binding.get(key) for key in ("owner", "execution_target", "registration_id"))
    registration = uow.repository("machine_registrations").get(registered) if registered else None
    helper = {"ready": False, "reason": "registration_unverified"}
    if registration:
        projection = registration["projection_json"]
        helper = prepared_helpers(projection if isinstance(projection, dict) else json.loads(projection),
                                  registration["workspace"])
    verified = target == "local" and owner_alive(owner or "")
    latest = uow.connection.execute(
        "SELECT state FROM native_inputs WHERE agent_id=? ORDER BY sequence DESC LIMIT 1", (row["agent_id"],)).fetchone()
    delivery = {"waiting": "waiting", "submitting": "waiting", "uncertain": "uncertain"}.get(
        latest["state"] if latest else None, "available" if verified else "unknown")
    return {
        "session_id": row["consumer_id"], "generation": row["generation"], "native_owner": owner, "target": target,
        "desired_state": row["desired_state"], "helper": helper,
        "native_process": "verified" if verified else "unknown", "delivery": delivery, "backend_connection": "connected",
        "healthy": row["status"] == "active" and row["desired_state"] == "running" and helper["ready"] and verified,
    }


def snapshot(runtime):
    with runtime.database.read() as uow:
        rows = uow.connection.execute(
            "SELECT n.*,p.status FROM native_session_owners n "
            "JOIN agent_profiles p ON p.agent_id=n.agent_id LIMIT 1000").fetchall()
        integrations = {row["agent_id"]: _integration(uow, row) for row in rows}
    manifest = app_manifest() or {"components": {}}
    return {"release_id": manifest.get("release_id"), "integrations": integrations,
            "components": {name: component["commit"] for name, component in manifest["components"].items()}}
