from qorqut_agentic.changes import Changes, entries_touching, event_dict, package_ids_of
from qorqut_agentic.store import Store, _verify_layout

from . import managed_files, managed_runtime_evidence
from .layout_inspection import load_memory_catalog
from .layout_intent import _conflict
from .layout_runtime import layer_context
from .support import digest


def _paths(intent):
    return [change["path"] for change in intent["plan"]["changes"]]


def _outcomes(intent):
    """``{path: SHA-256 after the update, None for a deleted file}``."""
    return {change["path"]: None if change["op"] == "delete" else change["desired_sha256"] for change in intent["plan"]["changes"]}


def _details(intent):
    return {"managed_plan_digest": intent["plan"]["plan_digest"]}


def expected(intent, commit):
    """The one event that the update adds to the feed, from the intent alone."""
    fixed, before, paths, outcomes = intent["fixed"], intent["runtime_before"], _paths(intent), _outcomes(intent)
    catalogue = load_memory_catalog({path: body for path, (body, _) in managed_files.target(intent).items()})
    return {"sequence": max(before["changes_sequence_before"] or 0, before["feed_head"]) + 1, "change_id": fixed["change_id"],
            "timestamp": fixed["created_at"], "kind": "external_scan", "attribution": intent["attribution"],
            "files": [{"path": change["path"], "action": change["op"], "before_sha256": change["expected_sha256"],
                       "after_sha256": outcomes[change["path"]], "commit": commit} for change in intent["plan"]["changes"]],
            "paths": paths, "package_ids": package_ids_of(paths), "entry_refs": entries_touching(catalogue, set(paths)),
            "commits": [commit],
            "details": {"observed": "net change between the recorded inventory and the files on disk", **_details(intent)}}


def verify_event(conn, intent, commit):
    return verify_recorded_event(conn, expected(intent, commit))


def verify_recorded_event(conn, event):
    """``event``, already proven to be the expected one, when the feed still holds exactly it."""
    if isinstance(event, dict) and isinstance(event.get("change_id"), str):
        rows = conn.execute("SELECT * FROM changes WHERE change_id=?", (event["change_id"],)).fetchall()
        if len(rows) == 1 and event_dict(conn, rows[0]) == event:
            return event
    raise _conflict("Managed feed event differs from fixed evidence")


def verify_effects(conn, intent, commit):
    """The event, after a proof that the update changed nothing else in the database."""
    event, before = verify_event(conn, intent, commit), intent["runtime_before"]
    after = managed_runtime_evidence.snapshot(conn, _paths(intent), event["change_id"], require_unused=False)
    if any(after[key] != before[key] for key in ("schema_sha256", "protected")):
        raise _conflict("Unrelated managed runtime evidence changed")
    if not after["feed_head"] == after["changes_sequence_before"] == event["sequence"]:
        raise _conflict("Managed feed sequence differs")
    final = managed_files.target(intent)
    if after["changed_inventory_before"] != {
            path: {"sha256": digest(final[path][0]), "bytes": len(final[path][0])} if path in final else None for path in _paths(intent)}:
        raise _conflict("Managed inventory effects differ")
    return event


def apply(paths, intent, commit):
    """Record the update in the feed in one transaction, or confirm that it is recorded; None for an update without files."""
    outcomes, fixed = _outcomes(intent), intent["fixed"]
    if not outcomes:
        return None
    store = Store(paths.agentic_runtime)
    changes = Changes(layer_context(paths, store))
    with store.transaction() as conn:
        _verify_layout(conn, "3")
        if not conn.execute("SELECT 1 FROM changes WHERE change_id=?", (fixed["change_id"],)).fetchone():
            if managed_runtime_evidence.snapshot(conn, list(outcomes), fixed["change_id"]) != intent["runtime_before"]:
                raise _conflict("Managed runtime changed before feed publication")
            scan = changes._scan_connection(conn, intent["attribution"], paths=set(outcomes), change_id=fixed["change_id"],
                                            created_at=fixed["created_at"], details=_details(intent))
            if scan["skipped"] or not scan["change"]:
                raise _conflict("Managed feed scan did not capture reviewed changes")
            if changes._link_commit_connection(conn, commit, outcomes, change_id=fixed["change_id"]) != len(outcomes):
                raise _conflict("Managed feed commit linkage is incomplete")
        return verify_effects(conn, intent, commit)
