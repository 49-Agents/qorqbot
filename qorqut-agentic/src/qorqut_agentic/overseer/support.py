from ..errors import NotFoundError
from ..util import ensure, is_int, loads, matches
from .appstate import PHASES, application_row, blocking_inputs, evidenced_check, on_target
from .deltas import delta_revision, delta_row
from .records import (COMMIT, array, canonical, get_record, hashes, must, mutate, namespace, number, obj, one, record_once,
                      saved_record, text, texts, uuid, valid, version)
from .satisfaction import load_inspection

# What an answer may do, for each purpose of a question.
ACTIONS = {purpose: {*actions, "later"} for purpose, actions in {
    "clarify": ["clarify"], "review": ["accept", "reject", "revise"], "select": ["select"], "plan": ["proceed", "revise"],
    "failure": ["retry_checks", "repair", "revert", "leave"], "reopen": ["reopen"],
    "close_satisfied": ["close_satisfied"]}.items()}


class ImmutableRecords:
    def __init__(self, ctx, table, name):
        self.ctx, self.table, self.name = ctx, table, name

    def record(self, record: dict, operation_id: str):
        obj(record, self.name, ("schema_version", "id"))
        version(record)
        uuid(record["id"], "id")
        return record_once(self.ctx, operation_id, self.name + ".record", record, self.table)

    def get(self, id: str):
        return get_record(self.ctx, self.table, id)


def _check_binding(record):
    obj(record, "binding", ("schema_version", "id", "purpose", "run_id", "targets", "owner_scope", "request_key",
                            "request_ref", "choice_actions"))
    version(record)
    uuid(record["id"], "id")
    texts(record, "", "run_id", "request_key")
    purpose, targets, ref, choices = (record[name] for name in ("purpose", "targets", "request_ref", "choice_actions"))
    valid(purpose in list(ACTIONS), "purpose")
    checks = {"delta_id": uuid, "application_id": uuid, "delta_revision": number, "plan_revision": number}
    obj(targets, "targets", checks)
    for name, check in checks.items():
        if targets[name] is not None:
            check(targets[name], name)
    of_plan = purpose in ("plan", "failure")
    valid(purpose in ("clarify", "select") or targets["delta_id"] is not None and targets["delta_revision"] is not None,
          "targets")
    valid(not of_plan or targets["application_id"] is not None and targets["plan_revision"] is not None, "targets")
    if of_plan or purpose == "close_satisfied":
        valid(targets["application_id"] is not None and is_int(targets.get("application_revision"), 1),
              "targets.application_revision")
    namespace(record["owner_scope"], "owner_scope")
    if ref is not None:
        obj(ref, "request_ref", ("provider", "signoff_id", "proposal_revision", "payload_hash"))
        text(ref["provider"], "provider")
        uuid(ref["signoff_id"], "signoff_id")
        number(ref["proposal_revision"], "proposal_revision")
        text(ref["payload_hash"], "payload_hash")
    valid(isinstance(choices, dict), "choice_actions")
    for choice, action in choices.items():
        text(choice, "choice_id")
        text(action, "choice_action")
        valid(action in ACTIONS[purpose], "choice_actions")
    if "choice_targets" in record:
        valid(purpose == "select" and isinstance(record["choice_targets"], dict), "choice_targets")
        for choice, target in record["choice_targets"].items():
            valid(choices.get(choice) == "select", "choice_targets")
            obj(target, "choice_target", ("application_id",))
            uuid(target["application_id"], "choice_target.application_id")
    resolved = record.get("resolves_input_ids", [])
    array(resolved, "resolves_input_ids")
    for input_id in resolved:
        uuid(input_id, "resolves_input_ids")
    valid(len({*resolved, record["id"]}) == len(resolved) + 1, "resolves_input_ids")
    if purpose == "failure":
        _check_failure(record.get("failure_evidence"), choices)
    if purpose == "close_satisfied":
        uuid(record.get("satisfaction_inspection_id"), "satisfaction_inspection_id")
        _check_satisfaction(record.get("satisfaction_evidence"))


def _check_failure(evidence, choices):
    obj(evidence, "failure_evidence", ("check_run_id", "phase", "uncertain"))
    uuid(evidence["check_run_id"], "failure_evidence.check_run_id")
    valid(evidence["phase"] in PHASES and isinstance(evidence["uncertain"], bool), "failure_evidence")
    valid(evidence["phase"] == "post_merge" or "revert" not in choices.values(), "choice_actions",
          "revert is unavailable before merge")


def _check_satisfaction(evidence):
    field = "satisfaction_evidence"
    lists = ("source_refs", "check_receipt_refs")
    obj(evidence, field, ("observed_at", "active_commit", "resource_hashes", "explanation", *lists))
    texts(evidence, field + ".", "observed_at", "explanation")
    valid(matches(COMMIT, evidence["active_commit"]), field + ".active_commit")
    hashes(evidence["resource_hashes"], field + ".resource_hashes")
    for name in lists:
        array(evidence[name], f"{field}.{name}")
    refs = evidence["source_refs"] + evidence["check_receipt_refs"]
    valid(all(ref.strip() if isinstance(ref, str) else isinstance(ref, dict) and ref for ref in refs), field,
          "requires concrete references")
    valid(evidence["resource_hashes"] or refs, field, "requires concrete evidence")


def request_keys(conn, binding):
    """The request keys of a binding and of those it resolves."""
    earlier = [saved_record(conn, "overseer_inputs", input_id) for input_id in binding.get("resolves_input_ids", [])]
    return {item["request_key"] for item in (binding, *filter(None, earlier))}


class Inputs:
    def __init__(self, ctx):
        self.ctx = ctx

    def bind(self, record: dict, operation_id: str):
        _check_binding(record)

        def write(conn):
            saved = saved_record(conn, "overseer_inputs", record["id"])
            if saved:
                known, given = saved["request_ref"], record["request_ref"]
                must({**saved, "request_ref": given} == record and known in (None, given), "operation_conflict",
                     "binding cannot be repointed")
                if known != given:
                    conn.execute("UPDATE overseer_inputs SET record=? WHERE id=?", (canonical(record), record["id"]))
                return record if known != given else saved
            self._check_subjects(conn, record)
            conn.execute("INSERT INTO overseer_inputs VALUES (?,?)", (record["id"], canonical(record)))
            return record
        return mutate(self.ctx, operation_id, "inputs.bind", record, write)

    @staticmethod
    def _check_subjects(conn, record):
        """Refuses a new binding whose subjects are not as it says."""
        targets = record["targets"]
        must(not one(conn, "SELECT 1 FROM overseer_inputs WHERE json_extract(record, '$.request_key')=?",
                     record["request_key"]), "operation_conflict", "request key already bound")
        for input_id in record.get("resolves_input_ids", []):
            earlier = saved_record(conn, "overseer_inputs", input_id)
            ensure(earlier, "resolved input binding not found", NotFoundError)
            must(earlier["owner_scope"] == record["owner_scope"], "invalid_transition", "input resolution scope differs")
            must(all(earlier["targets"].get(name) == targets.get(name) for name in ("delta_id", "application_id")),
                 "invalid_transition", "input resolution target differs")
        if record["purpose"] == "close_satisfied":
            seen = load_inspection(conn, record["satisfaction_inspection_id"])["inspection"]
            must([seen[name] for name in ("application_id", "application_revision", "delta_id", "accepted_revision", "evidence")]
                 == [targets["application_id"], targets["application_revision"], targets["delta_id"],
                     targets["delta_revision"], record["satisfaction_evidence"]],
                 "stale_revision", "satisfaction inspection does not match binding")
        if record["purpose"] == "failure":
            event = evidenced_check(conn, targets["application_id"], targets["plan_revision"], record["failure_evidence"])
            need = event and event.get("required_input")
            must(need and need["request_key"] in request_keys(conn, record), "stale_revision",
                 "failure evidence does not match check attempt")
        if targets["delta_id"] is not None:
            must(delta_row(conn, targets["delta_id"])["current_revision"] == targets["delta_revision"], "stale_revision",
                 "delta revision changed")
        if targets["application_id"] is not None:
            must(on_target(application_row(conn, targets["application_id"]), targets), "stale_revision",
                 "plan revision changed")

    def get(self, id: str, include_response: bool = False):
        binding = get_record(self.ctx, "overseer_inputs", id)
        if not include_response:
            return binding
        with self.ctx.store.reader() as conn:
            answer = one(conn, "SELECT digest, record, result FROM overseer_owner_responses WHERE binding_id=?", id)
            resolution = one(conn, "SELECT resolving_input_id, response_key FROM overseer_input_resolutions WHERE input_id=?",
                             id)
        digest, response, result = answer or (None, None, None)
        return {"binding": binding, "response": loads(response), "canonical_digest": digest, "result": loads(result),
                "resolution": resolution and dict(resolution)}


class Review:
    def __init__(self, ctx):
        self.ctx = ctx

    def save_batch(self, record: dict, operation_id: str):
        obj(record, "batch", ("schema_version", "id", "run_id", "items", "presentation_ref", "created_at"))
        version(record)
        uuid(record["id"], "id")
        texts(record, "", "run_id", "created_at")
        items = record["items"]
        array(items, "items")
        valid(len(items) <= 5, "items", "must contain at most five items")
        seen = set()
        for item in items:
            obj(item, "item", ("delta_id", "revision", "ranking_reason"))
            uuid(item["delta_id"], "delta_id")
            valid(item["delta_id"] not in seen, "items", "cannot repeat a delta")
            seen.add(item["delta_id"])
            valid(is_int(item["revision"], 1) and isinstance(item["ranking_reason"], str)
                  and len(item["ranking_reason"].split()) <= 50, "item")

        def write(conn):
            must(not saved_record(conn, "overseer_batches", record["id"]), "operation_conflict", "batch already exists")
            for item in items:
                delta = delta_row(conn, item["delta_id"])
                must(delta["current_revision"] == item["revision"], "stale_revision", "delta revision changed")
                must(delta["decision"] == "undecided"
                     and delta_revision(conn, item["delta_id"], item["revision"])["proposal_ids"], "invalid_transition",
                     "delta is not actionable")
                must(not blocking_inputs(conn, item["delta_id"]), "owner_input_required", "delta awaits clarification")
            conn.execute("INSERT INTO overseer_batches VALUES (?,?)", (record["id"], canonical(record)))
            return record
        return mutate(self.ctx, operation_id, "review.save_batch", record, write)

    def get_batch(self, id: str):
        return get_record(self.ctx, "overseer_batches", id)
