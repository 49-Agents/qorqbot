"""Workflow runs that a trusted gateway of the host has admitted."""
import json

from ..util import check_operation_id
from .records import canonical, digest, is_reserved, must, obj, one, text, texts, uuid, valid

# The workflow of each kind of run, and the arguments it may have.
_KINDS = {"extraction": ("overseer/extract", {"selection"}), "review": ("overseer/review", set()),
          "application": ("overseer/apply", {"application_id"})}


def _admission(gateway, kind, invocation, arguments):
    """What the gateway says of the invocation, refused unless it allows this kind of run."""
    def admit(ok, message):
        must(ok, "owner_input_required", message)

    admit(gateway is not None, "trusted invocation gateway is required")
    valid(isinstance(kind, str) and kind in _KINDS, "kind")
    obj(invocation, "invocation", ("reference",))
    ref = invocation["reference"]
    obj(ref, "reference", ("provider", "kind", "id", "revision"))
    texts(ref, "", "provider", "id", "revision")
    valid(ref["kind"] in ("owner_message", "signoff_response", "extraction_due"), "reference.kind")
    found = gateway.resolve_invocation(kind, ref)
    obj(found, "gateway invocation", ("invocation_key", "reference", "allowed_kinds", "origin", "owner_principal_id",
                                      "conversation_id", "executor", "arguments", "source_text", "source_hash"))
    texts(found, "", "invocation_key", "conversation_id", "source_hash")
    valid(isinstance(found["source_text"], str), "source_text")
    kinds, owner = found["allowed_kinds"], found["owner_principal_id"]
    admit(found["reference"] == ref and isinstance(kinds, list) and kind in kinds,
          "invocation is not admitted for this workflow")
    if found["origin"] == "routine":
        admit(kinds == ["extraction"] and ref["kind"] == "extraction_due" and owner is None,
              "routine invocation cannot authorize this workflow")
    else:
        admit(found["origin"] == "owner", "invocation origin is not admitted")
        admit(ref["kind"] != "extraction_due" and owner, "owner invocation is not admitted")
    obj(found["executor"], "executor", ("actor_id", "actor_kind"))
    admit(found["executor"]["actor_kind"] == "agent", "executor must be the admitted agent")
    text(found["executor"]["actor_id"], "executor.actor_id")
    must(isinstance(found["arguments"], dict) and arguments in (None, found["arguments"]), "operation_conflict",
         "caller arguments differ from admitted invocation")
    return found


def take_application(ctx, conn, application_id, run_id, reference):
    """Gives a queued application to a run; without ``run_id`` it only checks that this is possible."""
    app = one(conn, "SELECT a.run_id FROM delta_applications a JOIN deltas d ON d.id=a.delta_id WHERE a.id=? AND "
              "a.phase='queued' AND d.decision='accepted' AND a.accepted_revision=d.accepted_revision", application_id)
    must(app and (run_id is None or app["run_id"] in (None, run_id)), "invalid_transition",
         "application is not available for selection")
    if run_id is not None:
        conn.execute("UPDATE delta_applications SET run_id=?, invocation_ref=?, phase='planning', revision=revision+1, "
                     "updated_at=? WHERE id=?", (run_id, canonical(reference), ctx.now(), application_id))


def start(ctx, workflows, kind, invocation, *, operation_id, gateway=None, arguments=None):
    found = _admission(gateway, kind, invocation, arguments)
    check_operation_id(operation_id)
    valid(not is_reserved(operation_id), "operation_id", "uses the reserved invocation namespace")
    values = found["arguments"]
    workflow, allowed = _KINDS[kind]
    valid(values.keys() <= allowed, "arguments")
    application_id = values.get("application_id")
    if application_id is not None:
        uuid(application_id, "application_id")
    # An invocation starts one run, whatever operation IDs it comes with: the key stands for the invocation.
    identity = digest([found["invocation_key"], kind])
    key, runner_operation = "run:" + identity, "overseer-run-" + identity
    fingerprint = digest({"kind": kind, "gateway": found})
    saved = "SELECT fingerprint, result FROM overseer_operations WHERE operation_id=?"
    with ctx.store.lock(exclusive=True), ctx.store.transaction() as conn:
        ctx.guard_overseer_admission(conn, application_id=application_id)
        rows = [one(conn, saved, name) for name in (operation_id, key)]
        must(all(row is None or row["fingerprint"] == fingerprint for row in rows), "operation_conflict",
             "invocation or operation ID reused with different content")
        reservation = json.loads(rows[1]["result"]) if rows[1] else {
            "state": "reserved", "kind": kind, "invocation": found, "runner_operation_id": runner_operation}
        linked = reservation["state"] == "linked"
        if application_id is not None and not linked:
            take_application(ctx, conn, application_id, None, None)
        for name in (operation_id, key):
            conn.execute("INSERT OR IGNORE INTO overseer_operations VALUES (?,?,?,?)",
                         (name, fingerprint, canonical(reservation), ctx.now()))
    if linked:
        return reservation
    run_id = workflows.start(
        workflow, found["executor"], operation_id=runner_operation,
        arguments={name: {"value": value, "source": "admitted_invocation"} for name, value in values.items()})["run"]["run_id"]
    ctx.hook("overseer_after_run_start", run_id=run_id)
    with ctx.store.lock(exclusive=True), ctx.store.transaction() as conn:
        ctx.guard_overseer_admission(conn, application_id=application_id)
        reservation = json.loads(one(conn, saved, key)["result"])
        if reservation["state"] != "linked":
            if application_id is not None:
                take_application(ctx, conn, application_id, run_id, found["reference"])
            reservation = {"state": "linked", "kind": kind, "invocation": found, "runner_operation_id": runner_operation,
                           "run_id": run_id}
        conn.execute("UPDATE overseer_operations SET result=? WHERE operation_id IN (?,?)",
                     (canonical(reservation), key, operation_id))
    return reservation


def admitted_run(conn, run_id, kind):
    row = one(conn, "SELECT result FROM overseer_operations WHERE operation_id GLOB 'run:*' AND json_extract(result, "
              "'$.state')='linked' AND json_extract(result, '$.kind')=? AND json_extract(result, '$.run_id')=?", kind, run_id)
    return row and json.loads(row[0])
