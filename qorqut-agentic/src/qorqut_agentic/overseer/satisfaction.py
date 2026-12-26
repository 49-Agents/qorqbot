from uuid import uuid4

from ..errors import AgenticError
from ..files import split_path
from ..util import matches, sha256_hex
from .appstate import application_dict, application_row, is_held, live_delta, uncertain_precheck
from .records import SHA256, must, mutate, saved_record, uuid, valid
from .repository import commit_of, committed, git_for, is_at, is_dirty


def _unavailable(ok, message, **details):
    must(ok, "evidence_unavailable", message, **details)


def _resolve(ctx, subjects, commit):
    """The references as the gateway of the host resolves them now."""
    gateway = getattr(ctx, "satisfaction_gateway", None)
    resolved = []
    for kind in ("source", "check_receipt"):
        refs = subjects[kind + "_refs"]
        _unavailable(not refs or gateway is not None, "trusted satisfaction gateway required")
        for ref in refs:
            try:
                item = gateway.resolve_satisfaction_reference(ref, kind=kind)
            except Exception as exc:
                raise AgenticError("satisfaction reference is unavailable", code="evidence_unavailable") from exc
            _unavailable(isinstance(item, dict) and set(item) == {"reference", "content_hash", "outcome", "checked_commit"}
                         and item["reference"] == ref and matches(SHA256, item["content_hash"]),
                         "satisfaction reference did not resolve exactly")
            _unavailable(kind == "source" or item["outcome"] == "passed" and item["checked_commit"] == commit,
                         "check receipt is failed, uncertain or stale")
            resolved.append({"kind": kind, **item})
    return resolved


def inspect_current(ctx, subjects, expected=None):
    """``(commit, digests, resolved references)`` of ``subjects`` now, which must be as ``expected`` if that is given."""
    git = git_for(ctx)
    commit = commit_of(git)
    must(not is_dirty(git), "active_tree_changed", "active tree is not clean")
    digests = {}
    for path in subjects["resource_paths"]:
        split_path(path)
        _unavailable(ctx.tree.kind(path) == "file", "inspected resource is unavailable", path=path)
        content = committed(git, commit, path, "evidence_unavailable", "inspected resource is not a regular committed file",
                            path=path)
        _unavailable(content is not None, "inspected resource is not in the active commit", path=path)
        digests[path] = ctx.tree.digest(path).sha256
        must(digests[path] == sha256_hex(content), "stale_revision", "inspected resource differs from active commit", path=path)
    found = commit, digests, _resolve(ctx, subjects, commit)
    must(expected in (None, found), "stale_revision", "inspected subjects changed")
    # The gateway may have taken its time.
    must(is_at(git, commit), "stale_revision", "active tree changed during inspection")
    must(all(ctx.tree.kind(path) == "file" and ctx.tree.digest(path).sha256 == sha for path, sha in digests.items()),
         "stale_revision", "inspected resource changed")
    return found


def load_inspection(conn, inspection_id):
    uuid(inspection_id, "satisfaction_inspection_id")
    record = saved_record(conn, "overseer_application_events", inspection_id)
    _unavailable(record, "satisfaction inspection not found")
    _unavailable(record.get("type") == "satisfaction_inspection", "invalid satisfaction inspection")
    return record


class SatisfactionExecutor:
    def inspect_satisfaction(self, application_id, *, resource_paths=None, source_refs=None, check_receipt_refs=None,
                             explanation, expected_revision, operation_id):
        self._configured()
        uuid(application_id, "application_id")
        subjects = {"resource_paths": resource_paths, "source_refs": source_refs, "check_receipt_refs": check_receipt_refs}
        for name, values in subjects.items():
            subjects[name] = values = [] if values is None else values
            valid(isinstance(values, list) and len(values) <= 100, name)
        for path in subjects["resource_paths"]:
            split_path(path)
        valid(len(set(subjects["resource_paths"])) == len(subjects["resource_paths"]) and any(subjects.values()),
              "satisfaction evidence")
        for ref in subjects["source_refs"] + subjects["check_receipt_refs"]:
            valid(isinstance(ref, dict) and ref, "satisfaction reference")
        valid(isinstance(explanation, str) and explanation.strip() and len(explanation) <= 8000, "explanation")
        payload = {"application_id": application_id, **subjects, "explanation": explanation,
                   "expected_revision": expected_revision}

        def write(conn):
            app = self._inspected(conn, application_id, expected_revision)
            self._event(conn, application_id, {
                "type": "satisfaction_inspection", "inspection": inspection, "resolved": resolved}, inspection["id"])
            return {"application": application_dict(app), "inspection": inspection}

        name = "applications.inspect_satisfaction"
        with self._claim(name, payload, operation_id, any_state=True) as saved:
            if saved:
                return saved
            with self.ctx.store.reader() as conn:
                app = self._inspected(conn, application_id, expected_revision)
            self.ctx.require_no_recovery()
            commit, digests, resolved = inspect_current(self.ctx, subjects)
            inspection = {
                "id": str(uuid4()), "application_id": application_id, "application_revision": expected_revision,
                "delta_id": app["delta_id"], "accepted_revision": app["accepted_revision"], "evidence": {
                    "observed_at": self.ctx.now(), "active_commit": commit, "resource_hashes": digests,
                    "source_refs": subjects["source_refs"], "check_receipt_refs": subjects["check_receipt_refs"],
                    "explanation": explanation}}
            return mutate(self.ctx, operation_id, name, payload, write)

    def _inspected(self, conn, application_id, expected_revision):
        app = application_row(conn, application_id)
        must(type(expected_revision) is int and app["revision"] == expected_revision, "stale_revision",
             "application revision changed")
        delta = live_delta(conn, app)
        must(delta and delta["current_revision"] == app["accepted_revision"] and app["phase"] == "planning"
             and app["merge"] is None, "invalid_transition", "current admitted planning application required")
        must(not is_held(conn, app) and not uncertain_precheck(conn, application_id), "owner_input_required",
             "application has an unresolved hold")
        self.ctx.guard_overseer_admission(conn, application_id=application_id)
        return app
