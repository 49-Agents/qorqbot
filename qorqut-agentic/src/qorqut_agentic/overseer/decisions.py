import json
from uuid import uuid4

from ..errors import AgenticError, NotFoundError
from ..util import ensure, loads
from .appstate import blocking_inputs, events, evidenced_check, is_held, live_delta, on_target, plan_row, uncertain_precheck
from .deltas import delta_row, read_delta
from .records import array, canonical, digest, must, mutate, number, obj, one, saved_record, text, texts, uuid, valid
from .runs import admitted_run, take_application
from .satisfaction import inspect_current, load_inspection
from .support import ACTIONS


class _Refused(Exception):
    """The answer is recorded, with this status and without an effect."""


def _need(ok, status="invalid_transition"):
    if not ok:
        raise _Refused(status)


def _chosen_action(binding, answer, interpretation):
    """What the owner clearly asked for, or ``None``. Notes need an interpretation, which cannot overrule a choice."""
    choices = answer["selected_choice_ids"]
    actions = {binding["choice_actions"].get(choice) for choice in choices}
    if None in actions or len(actions) > 1 or len(choices) > 1 and binding["purpose"] != "select":
        return None
    chosen = next(iter(actions), None)
    if chosen and interpretation is None and not answer["notes"].strip():
        return chosen
    if not isinstance(interpretation, dict) or set(interpretation) != {"clarity", "action", "rationale"}:
        return None
    action, rationale = interpretation["action"], interpretation["rationale"]
    clear = (interpretation["clarity"] == "explicit" and isinstance(rationale, str) and rationale.strip()
             and isinstance(action, str) and action in ACTIONS[binding["purpose"]] and chosen in (None, action))
    return action if clear else None


def _resolve_answer(binding, response, gateway):
    obj(response, "response", ("reference", "interpretation"))
    ref, request = response["reference"], binding["request_ref"]
    same = ("provider", "signoff_id", "proposal_revision", "payload_hash")
    obj(ref, "reference", (*same, "status_revision"))
    must(request is not None and all(ref[name] == request.get(name) for name in same), "stale_revision",
         "response does not match the binding request")
    number(ref["status_revision"], "status_revision")
    answer = gateway.resolve_response(binding, ref)
    obj(answer, "gateway result", ("reference", "state", "superseded_by_id", "owner_principal_id", "response_key",
                                   "message_ref", "selected_choice_ids", "notes", "answered_at"))
    must(answer["reference"] == ref and answer["state"] == "answered" and answer["superseded_by_id"] is None,
         "stale_revision", "canonical response is stale or not answered")
    texts(answer, "", "owner_principal_id", "response_key", "answered_at")
    array(answer["selected_choice_ids"], "selected_choice_ids")
    for choice in answer["selected_choice_ids"]:
        text(choice, "selected_choice_id")
    valid(isinstance(answer["notes"], str), "notes")
    return answer


class _Decision:
    """One answer to one question. Each purpose has a method that changes the records or refuses."""

    def __init__(self, ctx, conn, binding, answer, action, unsatisfied):
        self.conn, self.binding, self.answer, self.action = conn, binding, answer, action
        self.ctx, self.now, self.unsatisfied = ctx, ctx.now(), unsatisfied
        self.targets = binding["targets"]
        self.delta_id, self.revision = self.targets["delta_id"], self.targets["delta_revision"]
        self.app_id = self.targets["application_id"]
        self.reference = {"response_key": answer["response_key"], "reference": answer["reference"]}
        self.delta = self.app = None

    def outcome(self):
        purpose, action = self.binding["purpose"], self.action
        try:
            if self.delta_id:
                self.delta = delta_row(self.conn, self.delta_id)
                _need(self.delta["current_revision"] == self.revision, "stale_revision")
            if self.app_id is not None:
                self.app = one(self.conn, "SELECT * FROM delta_applications WHERE id=?", self.app_id)
                _need(self.app and on_target(self.app, self.targets), "stale_revision")
            _need(action is not None, "needs_clarification")
            _need(action not in ("accept", "reject", "proceed") or not blocking_inputs(
                self.conn, self.delta_id, self.binding.get("resolves_input_ids", [])), "needs_clarification")
            more = {}
            if purpose == "failure" or action not in ("later", "revise"):
                more = getattr(self, "_" + purpose)() or {}
        except _Refused as refused:
            return {"status": str(refused), "action": None}
        answered = {"status": "applied", "action": action}
        if purpose == "select" and more:
            return {**answered, **more}
        return {**answered, "delta": read_delta(self.conn, self.delta_id) if self.delta_id else None, **more}

    def _update(self, table, record_id, changes, *values):
        self.conn.execute(f"UPDATE {table} SET {changes}, updated_at=? WHERE id=?", (*values, self.now, record_id))

    def _update_app(self, changes, *values):
        self._update("delta_applications", self.app_id, changes + ", revision=revision+1", *values)

    def _event(self, record):
        self.conn.execute("INSERT INTO overseer_application_events VALUES (?,?,?,?)",
                          (str(uuid4()), self.app_id, canonical(record), self.now))

    def _answers_waiting(self, binding_ids):
        waiting = loads(self.app["waiting_input_ref"]) if self.app else None
        return waiting and waiting.get("binding_id") in binding_ids and waiting

    def _review(self):
        _need(self.delta["decision"] == "undecided")
        if self.action == "reject":
            self._update("deltas", self.delta_id, "decision='rejected'")
            return None
        _need(not one(self.conn, "SELECT 1 FROM delta_applications WHERE delta_id=? AND phase != 'complete'", self.delta_id))
        reference, application_id = canonical(self.reference), str(uuid4())
        self._update("deltas", self.delta_id, "decision='accepted', accepted_revision=?, acceptance_ref=?", self.revision,
                     reference)
        self.conn.execute(
            "INSERT INTO delta_applications (id, delta_id, accepted_revision, acceptance_ref, phase, external_tasks, checks, "
            "created_at, updated_at) VALUES (?,?,?,?,'queued','[]',?,?,?)",
            (application_id, self.delta_id, self.revision, reference, canonical({"state": "not_run", "receipts": []}),
             self.now, self.now))
        return {"application_id": application_id}

    def _reopen(self):
        _need(self.delta["decision"] == "rejected")
        self._update("deltas", self.delta_id, "decision='undecided'")

    def _plan(self):
        app, plan_revision = self.app, self.targets["plan_revision"]
        _need(app and self.delta["decision"] == "accepted" and app["phase"] in ("queued", "planning"))
        _need(not any(event.get("type") == "replan" and event.get("plan_revision") == plan_revision
                      for event in events(self.conn, self.app_id)))
        plan = plan_row(self.conn, self.app_id, plan_revision)
        _need(plan and json.loads(plan["record"])["delta_revision"] == self.revision, "stale_revision")
        _need(one(self.conn, "SELECT 1 FROM runs WHERE run_id=? AND control='running'", app["run_id"]))
        reference = canonical(self.reference)
        self._update("deltas", self.delta_id, "accepted_revision=?, acceptance_ref=?", self.revision, reference)
        self._update_app("accepted_revision=?, acceptance_ref=?, agreement_ref=?, phase='planning'", self.revision, reference,
                         reference)

    def _select(self):
        choices, run_id = self.answer["selected_choice_ids"], self.binding["run_id"]
        offered = self.binding.get("choice_targets", {})
        _need(len(choices) == 1 and choices[0] in offered, "needs_clarification")
        selected = offered[choices[0]]["application_id"]
        run = admitted_run(self.conn, run_id, "application")
        _need(run and one(self.conn, "SELECT 1 FROM runs WHERE run_id=? AND workflow_ref='overseer/apply' AND "
                          "control='running'", run_id))
        _need(one(self.conn, "SELECT 1 FROM delta_applications WHERE id=? AND run_id IS NULL", selected))
        try:
            take_application(self.ctx, self.conn, selected, run_id, run["invocation"]["reference"])
        except AgenticError as exc:
            raise _Refused(exc.code) from exc
        return {"application_id": selected}

    def _clarify(self):
        if self._answers_waiting([self.binding["id"], *self.binding.get("resolves_input_ids", [])]):
            self._update_app("waiting_input_ref=NULL")

    def _failure(self):
        evidence, plan_revision = self.binding["failure_evidence"], self.targets["plan_revision"]
        before = evidence["phase"] == "pre_merge"
        _need(self.app and self.app["phase"] == ("prepared" if before else "merged")
              and not (before and self.action == "revert"))
        waiting = self._answers_waiting([self.binding["id"]])
        _need(waiting and waiting.get("request_ref") == self.binding["request_ref"]
              or self._answers_waiting(self.binding.get("resolves_input_ids", [])))
        event = evidenced_check(self.conn, self.app_id, plan_revision, evidence)
        _need(event and event["check_run"]["state"] != "passed", "stale_revision")
        self._event({"type": "failure_response", "binding_id": self.binding["id"], "action": self.action,
                     "owner_response": self.reference, "failure_evidence": evidence})
        allowed = "retry" if self.action == "retry_checks" else "replan" if before and self.action == "repair" else None
        if allowed:
            self._event({"type": "owner_authorized_" + allowed, "check_run_id": evidence["check_run_id"],
                         "plan_revision": plan_revision, "response_key": self.answer["response_key"],
                         "uncertain": evidence["uncertain"]})
        self._update_app("waiting_input_ref=NULL")

    def _close_satisfied(self):
        app = self.app
        _need(app and app["phase"] == "planning" and app["merge"] is None and app["accepted_revision"] == self.revision
              and live_delta(self.conn, app)
              and one(self.conn, "SELECT 1 FROM runs WHERE run_id=? AND workflow_ref='overseer/apply'", app["run_id"])
              and not is_held(self.conn, app) and not uncertain_precheck(self.conn, self.app_id))
        _need(not self.unsatisfied, self.unsatisfied)
        self._update_app("phase='complete', outcome='already_satisfied', satisfaction_evidence=?", canonical(
            {"evidence": self.binding["satisfaction_evidence"], "owner_response": self.reference}))


def _unsatisfied(ctx, binding):
    """The status to refuse with when what was inspected is no longer so, else ``None``."""
    try:
        with ctx.store.reader() as conn:
            saved = load_inspection(conn, binding["satisfaction_inspection_id"])
        evidence = saved["inspection"]["evidence"]
        inspect_current(ctx, {"resource_paths": list(evidence["resource_hashes"]), "source_refs": evidence["source_refs"],
                              "check_receipt_refs": evidence["check_receipt_refs"]},
                        (evidence["active_commit"], evidence["resource_hashes"], saved["resolved"]))
        return None
    except AgenticError as exc:
        return "evidence_unavailable" if exc.code == "evidence_unavailable" else "stale_revision"


def apply(ctx, binding_id, response, *, operation_id, gateway=None):
    with ctx.store.lock(exclusive=True):
        return _apply(ctx, binding_id, response, operation_id, gateway)


def _apply(ctx, binding_id, response, operation_id, gateway):
    must(gateway is not None, "owner_input_required", "trusted owner input gateway is required")
    uuid(binding_id, "binding_id")
    with ctx.store.reader() as conn:
        binding = saved_record(conn, "overseer_inputs", binding_id)
    ensure(binding, "binding not found", NotFoundError)
    answer = _resolve_answer(binding, response, gateway)
    key, sha = answer["response_key"], digest(answer)
    full = {"canonical": answer, "interpretation": response["interpretation"]}
    action = _chosen_action(binding, answer, response["interpretation"])
    unsatisfied = _unsatisfied(ctx, binding) if action == "close_satisfied" else None

    def write(conn):
        old = one(conn, "SELECT * FROM overseer_owner_responses WHERE response_key=?", key)
        if old:
            must(old["binding_id"] == binding_id and old["digest"] == sha and json.loads(old["record"]) == full,
                 "operation_conflict", "canonical response identity reused with different content")
            return json.loads(old["result"])
        must(not one(conn, "SELECT 1 FROM overseer_owner_responses WHERE binding_id=?", binding_id), "operation_conflict",
             "binding already has a canonical response")
        must(saved_record(conn, "overseer_inputs", binding_id) == binding, "stale_revision",
             "binding changed during response reconciliation")
        outcome = _Decision(ctx, conn, binding, answer, action, unsatisfied).outcome()
        conn.execute("INSERT INTO overseer_owner_responses VALUES (?,?,?,?,?)",
                     (key, binding_id, sha, canonical(full), canonical(outcome)))
        if outcome["status"] == "applied" and outcome["action"] not in ("later", "revise"):
            conn.executemany("INSERT OR IGNORE INTO overseer_input_resolutions VALUES (?,?,?)",
                             [(earlier, binding_id, key) for earlier in binding.get("resolves_input_ids", [])])
        return outcome

    outcome = mutate(ctx, operation_id, "owner_response", {
        "binding_id": binding_id, "response": response, "canonical_digest": sha}, write)
    must(outcome["status"] not in ("stale_revision", "invalid_transition", "evidence_unavailable"), outcome["status"],
         "owner response cannot change current state")
    return outcome
