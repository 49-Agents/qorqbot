import json

from ..errors import NotFoundError
from ..util import ensure, loads, matches, unpack
from .deltas import delta_row
from .records import (COMMIT, SHA256, array, canonical, hashes, list_rows, must, mutate, number, obj, one, saved_records, text,
                      uuid, valid, version)
from .runs import admitted_run

PHASES = ("pre_merge", "post_merge")


def application_row(conn, application_id):
    row = one(conn, "SELECT * FROM delta_applications WHERE id=?", application_id)
    ensure(row, "application not found", NotFoundError)
    return row


def application_dict(row):
    data = unpack(row, "acceptance_ref", "invocation_ref", "agreement_ref", "waiting_input_ref", "external_tasks", "merge",
                  "checks", "satisfaction_evidence")
    merged = data["merge"] is not None
    return {**data, "refresh": {
        "required": merged, "state": "unknown" if merged else "not_required",
        "detail": "Native consumers have not been verified against this merged revision." if merged else None},
        "schema_version": 1}


def plan_row(conn, application_id, revision):
    return one(conn, "SELECT record FROM overseer_plan_revisions WHERE application_id=? AND revision=?", application_id,
               revision)


def on_target(app, targets):
    """Whether the application is as an input binding saw it."""
    return (app["delta_id"] == targets["delta_id"] and app["plan_revision"] == targets["plan_revision"]
            and targets.get("application_revision") in (None, app["revision"]))


def events(conn, application_id):
    return saved_records(conn, "overseer_application_events", "application_id", application_id)


def last_run(history, **wanted):
    return next((event["check_run"] for event in reversed(history) if event.get("type") == "check_run"
                 and all(event["check_run"].get(name) == value for name, value in wanted.items())), None)


def evidenced_check(conn, application_id, plan_revision, evidence):
    """The event of the check run that failure evidence names, or ``None`` if the run was not as the evidence says."""
    for event in events(conn, application_id):
        run = event.get("check_run", {})
        if event.get("type") == "check_run" and run["id"] == evidence["check_run_id"]:
            agrees = (run["phase"] == evidence["phase"] and run["plan_revision"] == plan_revision
                      and (run["state"] == "uncertain") == evidence["uncertain"])
            return event if agrees else None
    return None


def is_reconciled(history, run_id):
    """Whether the receipts of its tools have shown later that a check run did pass."""
    return any(event.get("type") == "check_receipts_reconciled" and event["check_run_id"] == run_id
               and event.get("effective_passed") for event in history)


def is_settled(history, run_id):
    return is_reconciled(history, run_id) or any(
        event.get("type") == "owner_authorized_replan" and event["check_run_id"] == run_id for event in history)


def uncertain_precheck(conn, application_id):
    """Whether a check before the merge may have had effects that nobody has answered for."""
    history = events(conn, application_id)
    retried = {event.get("previous_check_run_id") for event in history if event.get("type") == "retry_consumed"}
    runs = [event["check_run"] for event in history if event.get("type") == "check_run"]
    return any(run["phase"] == "pre_merge" and run["state"] == "uncertain" and run["id"] not in retried
               and not is_settled(history, run["id"]) for run in runs)


def unresolved_need(conn, application_id):
    """The newest input that an operation asked the owner for and that no answer settles."""
    for event in reversed(events(conn, application_id)):
        need = event.get("required_input")
        if not need:
            continue
        settling = {"failure": ("retry_checks", "repair"), "clarify": ("clarify",)}.get(need["purpose"], ())
        answers = [json.loads(row[0]) for row in conn.execute(
            "SELECT COALESCE(later.result, r.result) FROM overseer_inputs i JOIN overseer_owner_responses r ON "
            "r.binding_id=i.id LEFT JOIN overseer_input_resolutions x ON x.input_id=i.id LEFT JOIN overseer_owner_responses "
            "later ON later.response_key=x.response_key WHERE json_extract(i.record, '$.request_key')=?",
            (need["request_key"],))]
        if not any(answer["status"] == "applied" and answer["action"] in settling for answer in answers):
            return need
    return None


def blocking_inputs(conn, delta_id, resolving_ids=()):
    """Whether a question about the delta is open, apart from those that ``resolving_ids`` name."""
    return one(conn, "SELECT 1 FROM overseer_inputs i LEFT JOIN overseer_owner_responses r ON r.binding_id=i.id WHERE "
               "json_extract(i.record, '$.targets.delta_id')=? AND i.id NOT IN (SELECT value FROM json_each(?)) AND NOT "
               "EXISTS (SELECT 1 FROM overseer_input_resolutions WHERE input_id=i.id) AND ("
               "json_extract(i.record, '$.purpose')='clarify' AND json_extract(r.result, '$.action') IS NOT 'clarify' OR "
               "json_extract(r.result, '$.status')='needs_clarification')", delta_id, json.dumps(list(resolving_ids))) is not None


def is_waiting(conn, app):
    return bool(app["waiting_input_ref"] or unresolved_need(conn, app["id"]))


def is_held(conn, app):
    return is_waiting(conn, app) or blocking_inputs(conn, app["delta_id"])


def live_delta(conn, app):
    """The delta of an application whose acceptance stands and whose admitted run is running, or ``None``."""
    delta = delta_row(conn, app["delta_id"])
    run = one(conn, "SELECT 1 FROM runs WHERE run_id=? AND control='running' AND completed_at IS NULL AND cancelled_at IS NULL",
              app["run_id"])
    if (run and delta["decision"] == "accepted" and delta["accepted_revision"] == app["accepted_revision"]
            and admitted_run(conn, app["run_id"], "application")):
        return delta
    return None


def _check_plan(plan):
    obj(plan, "plan", ("schema_version", "delta_id", "delta_revision", "replaces_accepted_revision", "intended_outcome",
                       "changes", "base", "external_requirements", "checks"))
    version(plan)
    uuid(plan["delta_id"], "delta_id")
    number(plan["delta_revision"], "delta_revision")
    if plan["replaces_accepted_revision"] is not None:
        number(plan["replaces_accepted_revision"], "replaces_accepted_revision")
    text(plan["intended_outcome"], "intended_outcome")
    array(plan["changes"], "changes")
    for change in plan["changes"]:
        obj(change, "change", ("kind", "action", "description", "expected_sha256"))
        valid(change["kind"] in ("file", "entry", "tool", "workflow", "instruction")
              and change["action"] in ("create", "edit", "delete"), "change")
        text(change["description"], "change.description")
        targets = [change.get(name) for name in ("target_ref", "path", "target_description")]
        valid(any(isinstance(target, str) and target.strip() for target in targets), "change", "requires a target")
        sha = change["expected_sha256"]
        valid(sha is None if change["action"] == "create" else matches(SHA256, sha), "change.expected_sha256")
    obj(plan["base"], "base", ("commit", "resource_hashes"))
    valid(matches(COMMIT, plan["base"]["commit"]), "base.commit")
    hashes(plan["base"]["resource_hashes"], "base.resource_hashes", "base.resource_hashes.path")
    array(plan["external_requirements"], "external_requirements")
    seen = set()
    for requirement in plan["external_requirements"]:
        obj(requirement, "external_requirement", ("id", "summary", "required_for_completion"))
        text(requirement["id"], "external_requirement.id")
        text(requirement["summary"], "external_requirement.summary")
        valid(requirement["id"] not in seen and isinstance(requirement["required_for_completion"], bool),
              "external_requirement")
        seen.add(requirement["id"])
    array(plan["checks"], "checks")
    valid(len(plan["checks"]) <= 100, "checks", "must contain at most 100 definitions")
    seen = set()
    for check in plan["checks"]:
        obj(check, "check", ("id", "phase", "kind", "arguments"))
        text(check["id"], "check.id")
        valid(check["id"] not in seen and check["phase"] in PHASES and check["kind"] in ("catalog", "tool", "command"),
              "check")
        seen.add(check["id"])
        valid(isinstance(check["arguments"], dict), "check.arguments")
        if check["kind"] == "tool":
            text(check.get("tool_ref"), "check.tool_ref")
        if check["kind"] == "command":
            array(check.get("argv"), "check.argv")
            valid(check["argv"], "check.argv")
            for argument in check["argv"]:
                text(argument, "check.argv")


class ApplicationState:
    def __init__(self, ctx):
        self.ctx = ctx

    def get(self, id: str, plan_revision: int | None = None):
        uuid(id, "id")
        if plan_revision is not None:
            number(plan_revision, "plan_revision")
        with self.ctx.store.reader() as conn:
            app = application_row(conn, id)
            revision = plan_revision or app["plan_revision"]
            plan = plan_row(conn, id, revision)
            ensure(plan or revision is None, "plan revision not found", NotFoundError)
        return {**application_dict(app), "plan": plan and loads(plan["record"])}

    def list(self, limit: int = 50, cursor: str | None = None):
        return list_rows(self.ctx, "delta_applications", limit, cursor, lambda conn, row: application_dict(row))

    def save_plan(self, application_id: str, plan: dict, *, expected_revision: int, operation_id: str):
        uuid(application_id, "application_id")
        _check_plan(plan)
        number(expected_revision, "expected_revision")

        def write(conn):
            app = application_row(conn, application_id)
            must(app["revision"] == expected_revision, "stale_revision", "application revision changed")
            must(app["phase"] == "planning" and admitted_run(conn, app["run_id"], "application"), "owner_input_required",
                 "admitted application planning is required")
            must(one(conn, "SELECT 1 FROM runs WHERE run_id=? AND control='running'", app["run_id"]), "invalid_transition",
                 "application workflow is not running")
            delta = delta_row(conn, app["delta_id"])
            must(delta["decision"] == "accepted" and plan["delta_id"] == app["delta_id"]
                 and plan["delta_revision"] == delta["current_revision"], "stale_revision", "delta revision changed")
            replaced = plan["replaces_accepted_revision"]
            if plan["delta_revision"] == app["accepted_revision"]:
                valid(replaced is None, "replaces_accepted_revision")
            else:
                must(replaced == app["accepted_revision"], "stale_revision", "replaced acceptance is not current")
            revision = (app["plan_revision"] or 0) + 1
            stored = {**plan, "application_id": application_id, "revision": revision, "created_at": self.ctx.now()}
            conn.execute("INSERT INTO overseer_plan_revisions VALUES (?,?,?)", (application_id, revision, canonical(stored)))
            conn.execute("UPDATE delta_applications SET plan_revision=?, agreement_ref=NULL, revision=revision+1, "
                         "updated_at=? WHERE id=?", (revision, self.ctx.now(), application_id))
            return {"application": application_dict(application_row(conn, application_id)), "plan": stored}
        return mutate(self.ctx, operation_id, "applications.save_plan",
                      {"application_id": application_id, "plan": plan, "expected_revision": expected_revision}, write)
