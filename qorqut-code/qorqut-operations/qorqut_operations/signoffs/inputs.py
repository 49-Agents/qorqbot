"""The requests that ask the owner for something, and the coordinator's right to answer some of them. An answer approves nothing.

Two kinds are for the coordinator alone. ``acknowledge`` is a report or document for the owner to read: it asks for no answer, nothing
waits for it, and it may name the Task it is about. ``browser_action`` asks the owner to act in one open tab of an agent's browser and
is answered as a question with the two fixed choices of ``BROWSER_ACTION_ANSWERS``."""

from dataclasses import replace
from datetime import datetime
import re

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.plans import UUID, PlanBuilder, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import ChangeSet, DomainError, canonical_hash, new_id, plain, utc_text
from qorqut_operations.conversations import SUMMARY
from qorqut_operations.errors import require
from qorqut_operations.records.locate import ScopeReach, marks, named_record_scope, namespace
from qorqut_operations.records.references import Ref, References, _bound
from qorqut_operations.roles import ORDUBASHY_ROLE
from qorqut_operations.storage.repositories import decode_row
from . import questions
from .lookup import LOCATED
from .ports import ABSENT
from .prefix import SIGNOFF_ID, complete_signoff_id
from .questions import CHOICE, MAXIMUM_CHOICES, TEXT, TITLE, unique_ids
from .reports import REPORT_TASK
from .sources import BRIEF_SUBMIT, COMMON, SCOPE, SOURCE, in_scope

MANAGEMENT_UNAVAILABLE = "The management domain is not installed"
TABS_UNAVAILABLE = "Browser actions need the agents' browser, which this installation does not have"
NOT_FOUND = "Proposal does not exist in this review scope"
NOT_DELEGATED = "Only the configured management coordinator can answer delegated input"
BRIEF_KEY = "brief:"  # how the request key of an old private brief begins
ACKNOWLEDGE = "acknowledge"
BROWSER_ACTION = "browser_action"
# With the Signoff as ``s``.
ACKNOWLEDGE_SQL = "(s.category='input_request' AND json_extract(s.preview_json,'$.input.kind')='acknowledge')"
# An agent's id and Chrome's id of the tab; the host has the same pattern.
TAB_REFERENCE = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:[0-9A-F]{32}$"
BROWSER_ACTION_ANSWERS = {
    "selection_mode": "single", "selection_required": True, "notes_required": False, "response_policy": "owner_only", "choices": [
        {"id": "done", "label": "Done", "explanation": "The owner did what the page needed."},
        {"id": "not_done", "label": "Could not do it", "explanation": "The owner could not do it; the note may say why."}]}
# Links that open nothing for a reader outside the app.
APP_LINK = re.compile(r"open_task=|/files/view|/tables/view|/signoffs/")

_BOOLEAN = {"type": "boolean"}
ATTENTION = schema({"notify": _BOOLEAN, "urgent": _BOOLEAN, "blocking": _BOOLEAN, "reason": {"type": "string", "maxLength": 2000},
                    "deadline": {"type": ["string", "null"], "format": "date-time"}})
DRAFT_FIELD = schema({"id": {"type": "string", "pattern": "^[a-zA-Z][a-zA-Z0-9_-]{0,39}$"}, "label": {**TEXT, "maxLength": 100},
                      "value": {"type": "string", "maxLength": 16000}, "multiline": _BOOLEAN, "required": _BOOLEAN}, ("id", "label", "value"))
LEGACY_FORM = schema({
    "title": TITLE, "explanation": TEXT, "kind": {"enum": ["question", "request", "draft_review", ACKNOWLEDGE, BROWSER_ACTION]},
    "selection_mode": {"enum": ["none", "single", "multiple"]}, "tab": {"type": "string", "pattern": TAB_REFERENCE},
    "response_policy": {"enum": ["management_allowed", "owner_only"]},
    "choices": {"type": "array", "items": CHOICE, "maxItems": MAXIMUM_CHOICES}, "selection_required": _BOOLEAN, "notes_required": _BOOLEAN,
    "draft_fields": {"type": "array", "minItems": 1, "maxItems": 12, "items": DRAFT_FIELD}, "audience": {"enum": ["internal", "external"]},
    "previous_review_id": UUID}, ("title", "explanation", "kind", "selection_mode"))
FORM = {"oneOf": [LEGACY_FORM, questions.FORM]}
# By the type of a source: its table, the operation that reads it, and its name.
SOURCES = {"task": ("tasks", "tasks_get", "Task"), "table": ("data_tables", "tables_get", "Table"),
           "project": ("projects", "project_record_get", "Project"), "reference": ("focus_cards", "focus_get", "Reference")}


def _is_kind(form, kind):
    return isinstance(form, dict) and form.get("kind") == kind


def acknowledges(form):
    return _is_kind(form, ACKNOWLEDGE)


def browser_action(form):
    return _is_kind(form, BROWSER_ACTION)


def _input(row):
    return row["preview_json"].get("input")


def normalize_attention(values, *, acknowledge=False):
    result = {"notify": acknowledge, "urgent": False, "blocking": False, "reason": "", "deadline": None, **values}
    pressing = result["urgent"] or result["blocking"]
    require(not (acknowledge and pressing),
            "A read-and-acknowledge request is never urgent or blocking; ask a question when work waits on the owner")
    require(not pressing or result["reason"].strip(), "Urgent or blocking signoffs require a reason")
    if result["deadline"]:
        result["deadline"] = utc_text(datetime.fromisoformat(result["deadline"]))
    return result


def validate_form(form):
    """The form as it is stored. The same request always gives the same form, so that a repeat is recognized."""
    if "schema_version" in form or "questions" in form:
        return questions.validate_form(form)
    form = {"choices": [], "selection_required": False, "notes_required": False, "response_policy": "management_allowed", **form}
    choices, plain_text, kind = form["choices"], form["selection_mode"] == "none", form["kind"]
    require(unique_ids(choices), "Choice IDs must be unique")
    require(not (choices or form["selection_required"]) if plain_text else len(choices) >= 2, "Selection mode and choices disagree")
    unasked = plain_text and not form["notes_required"]
    if kind == ACKNOWLEDGE:
        require(unasked, "A read-and-acknowledge request takes no choices and no written answer")
        form["response_policy"] = "owner_only"
    if kind == BROWSER_ACTION:
        require(form.get("tab"), "A browser action names its tab: put the reference tab-reference printed in tab")
        require(unasked, "A browser action takes no choices and no required note: send selection_mode none; "
                "the owner answers Done or Could not do it")
        form |= plain(BROWSER_ACTION_ANSWERS)
    else:
        require("tab" not in form, "tab belongs only to a browser_action request")
    if kind != "draft_review":
        require(not form.keys() & {"draft_fields", "previous_review_id", "audience"},
                "Draft fields, audience and previous reviews require draft_review kind")
        return form
    fields = form.get("draft_fields")
    require(fields, "Draft review requires editable fields")
    require(unique_ids(fields), "Draft field IDs must be unique")
    require(sum(len(field["value"]) for field in fields) <= 32000, "Draft content must contain at most 32000 characters")
    require(all(field.get("multiline", True) or not {*"\r\n"} & {*field["value"]} for field in fields),
            "Single-line draft fields cannot contain line breaks")
    if form.get("audience") == "external":
        for field in fields:
            require(not APP_LINK.search(field["value"]), f"{field['label']} links into Qorqbot, which an external reader cannot open: "
                    "say in plain words what the owner asked for")
    form["response_policy"] = "owner_only"
    return form


def validate_response(form, notes, selected):
    """The notes and the sorted choices. A written answer also does where a choice is required: it may say what no choice does."""
    require("schema_version" not in form and "questions" not in form, "This form requires all question answers in one submission")
    require(isinstance(notes, str) and len(notes) <= 8000, "Notes must contain at most 8000 characters")
    require(isinstance(selected, list) and all(isinstance(choice, str) for choice in selected) and len(selected) == len({*selected}),
            "Selected choices must be unique IDs")
    require(not (selected and acknowledges(form)), "Acknowledging takes no choices; write a comment in the notes instead")
    require({*selected} <= {choice["id"] for choice in form["choices"]} and (form["selection_mode"] != "single" or len(selected) <= 1),
            "Select only choices belonging to this question")
    written = notes.strip()
    require(selected or written or not form["selection_required"], "Select an answer or provide a written answer before submitting")
    require(written or not form["notes_required"], "A written answer is required")
    return notes, sorted(selected)


def _brief_arguments(row):
    """What an old private brief was called with, or None when its stored plan does not prove that it is the brief of this row."""
    try:
        plan = ChangeSet.from_bytes(row["change_set"], expected_hash=row["payload_hash"])
        source, key = plan.arguments["source"], plan.arguments["request_key"]
        proven = (plan.operation_name, plan.principal_id, source.get("type")) == (BRIEF_SUBMIT, row["proposer_principal_id"], "task")
        bound = proven and isinstance(source["id"], str) and row["request_key"] == BRIEF_KEY + canonical_hash([source["id"], key])
        return plain(plan.arguments) if bound else None
    except (DomainError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return None


class InputRequests:
    def __init__(self, signoffs):
        self.service = signoffs

    def descriptors(self):
        ports, named = self.service.ports, {"signoff_id": SIGNOFF_ID}

        def operation(name, properties, required, description, *, prepare=None, apply=self.apply, **more):
            if "signoff_id" in properties:
                more = {"complete_references": complete_signoff_id(name), **more}
            return OperationDescriptor(name, schema({**SCOPE, **properties}, required), description=description, apply=apply,
                                       prepare=prepare or (lambda ctx, args, options, uow: self.prepare(name, ctx, args, options, uow)),
                                       **{**COMMON, **more})

        located = {"locate_scope": self.service.lookup, "replay_validator": self.validate_update_replay}
        found = (
            operation("signoffs_input_create", {
                "request_key": {"type": "string", "minLength": 1, "maxLength": 200}, "form": FORM, "attention": ATTENTION,
                "report_task": REPORT_TASK, **({} if ports.sources is ABSENT else {"source": SOURCE})}, ("request_key", "form"),
                      instruction_text("inputs-ask-the-owner-a-question-or-request-input"),
                      complete_references=References(Ref(("source",)), Ref(("report_task",), kind="task")), locate_scope=self.locate_source,
                      replay_validator=self.validate_input_replay,
                      resolve_namespace=lambda ctx, args: namespace(in_scope(ctx, args).project_id)),
            operation("signoffs_attention_set", {**named, "attention": ATTENTION}, ("signoff_id", "attention"),
                      f"{instruction_text('inputs-set-notification-urgency-blocking-for-your-pending-signoff')} {LOCATED}", **located),
            operation("signoffs_input_cancel", named, ("signoff_id",),
                      f"{instruction_text('inputs-withdraw-your-pending-input-request-while-retaining-its')} {LOCATED}", **located))
        if ports.management is ABSENT:
            return found
        return (*found, operation("signoffs_input_answer_delegated", {
            **named, "proposal_revision": {"type": "integer", "minimum": 1}, "payload_hash": {"type": "string", "minLength": 1},
            "expected_status_revision": {"type": "integer", "minimum": 1}, "summary": SUMMARY, "notes": {"type": "string", "maxLength": 8000},
            "selected_choices": {"type": "array", "items": {"type": "string"}, "uniqueItems": True}},
            ("signoff_id", "proposal_revision", "payload_hash", "expected_status_revision"),
            instruction_text("inputs-answer-an-eligible-management-routed-input-request-as"),
            prepare=self.prepare_delegated, apply=self.apply_delegated))

    def locate_source(self, ctx, args, uow):
        """A request without a project runs where its source is. A source that the caller may not read is left to the checks of the
        operation, and so is one in a scope that an owner session is not bound to."""
        source = args.get("source")
        if not source:
            return self.locate_report_task(ctx, args, uow)
        kind, identity, unlocated = source.get("type"), source.get("id"), (args, None)
        if kind not in SOURCES or not isinstance(identity, str):
            return unlocated
        table, operation, noun = SOURCES[kind]
        row = uow.connection.execute(f"SELECT * FROM {table} WHERE id=?", (identity,)).fetchone()
        if row is None:
            return unlocated
        project_id = {"project": identity, "reference": None}[kind] if kind in ("project", "reference") else row["project_id"]
        bound, only = _bound(self.service.app, ctx, uow)
        project = uow.repository("projects").get(project_id) if project_id else None
        if bound and project_id != only or project_id and (
                project_id not in ctx.allowed_project_ids or project is None or project["archived_at"] is not None):
            return unlocated
        try:
            if kind == "task":
                self.service.reports.check(replace(ctx, project_id=project_id, review_project_id=project_id),
                                           {"id": identity, "project_id": project_id}, uow)
            elif not ScopeReach(self.service.app, ctx, uow, operation, _table_gate if kind == "table" else None).can_read(project_id):
                return unlocated
        except DomainError:
            return unlocated
        name = project["name"] or project["slug"] if project else "Global"
        if source.get("project_id") != project_id:
            where = f"project {project_id} ({name})" if project_id else "Global"
            raise DomainError("validation_error", f"{noun} {identity} is in {where}; select that project or none")
        return named_record_scope(ctx, args, project_id, noun, identity, name)

    def locate_report_task(self, ctx, args, uow):
        """The Task of a report is found by its id alone, and the report stays where the caller posts it."""
        task = args.get("report_task")
        if acknowledges(args.get("form")) and isinstance(task, dict) and isinstance(task.get("id"), str):
            found = self.service.reports.check(ctx, task, uow)
            args = args if found == task else {**args, "report_task": found}
        return args, None

    def validate_update_replay(self, ctx, args, result, uow):
        # The saved answer shows the Signoff, whatever has become of it.
        self.service._row(self.service._context(ctx, uow), args["signoff_id"], uow)

    def _require_brief(self, ctx, row, uow):
        """Refuses like an unknown Signoff unless the caller may read the old private brief ``row`` and its Task where it is now."""
        def known(value):
            require(value is not None, NOT_FOUND, "not_found")
            return value

        known(self.service.lookup.view(ctx, row["id"], row["review_project_id"], uow))
        source = known(None if self.service.ports.sources is ABSENT else _brief_arguments(row))["source"]
        task = known(uow.connection.execute("SELECT project_id FROM tasks WHERE id=?", (source["id"],)).fetchone())
        try:
            self.service.sources.check_source(ctx, {**source, "project_id": task["project_id"]}, uow)
        except DomainError as error:
            raise DomainError("not_found", NOT_FOUND) from error

    def reject_historical_brief_collision(self, ctx, key, pending, uow):
        """A request cannot take the key of an old brief. ``pending`` is the open request with that key, or None."""
        if not key.startswith(BRIEF_KEY) and not (pending and pending["operation_name"] == BRIEF_SUBMIT):
            return
        # The first one, before any check: a later one with the same key must not show that it exists.
        row = uow.connection.execute("SELECT * FROM signoffs WHERE operation_name=? AND request_key=? ORDER BY created_at,id LIMIT 1",
                                     (BRIEF_SUBMIT, key)).fetchone()
        if row:
            self._require_brief(ctx, row, uow)
            raise DomainError("request_conflict", "This request key belongs to an earlier Signoff.")

    def validate_input_replay(self, ctx, args, result, uow):
        """An older create could save an answer that shows a private brief."""
        saved = result.data and result.data.get("signoff")
        if not saved:
            return
        row = uow.connection.execute("SELECT * FROM signoffs WHERE id=? AND operation_name=?", (saved["id"], BRIEF_SUBMIT)).fetchone()
        if row or saved.get("operation_name") == BRIEF_SUBMIT:
            require(row and (row["review_project_id"], row["request_key"]) == (ctx.project_id, args["request_key"]), NOT_FOUND, "not_found")
            self._require_brief(ctx, row, uow)

    def prepare(self, name, ctx, args, options, uow):
        ctx = self.service._context(in_scope(ctx, args), uow)
        builder = PlanBuilder(ctx, name, args, "Request owner input")
        if name == "signoffs_input_create":
            self._plan_request(ctx, args, builder, uow)
            return builder.build()
        row, setting = self.service._row(ctx, args["signoff_id"], uow), name == "signoffs_attention_set"
        self.authorize_update(ctx, row, name, uow)
        require(setting or row["category"] == "input_request", "This operation only withdraws input requests", "invalid_transition")
        values = {"attention": normalize_attention(args["attention"], acknowledge=acknowledges(_input(row)))} if setting else {}
        builder.record("signoffs", row["id"], row, values, action="attention_set" if setting else "input_cancel")
        return builder.build()

    def _plan_request(self, ctx, args, builder, uow):
        service, key, source, report = self.service, args["request_key"], args.get("source"), args.get("report_task")
        form = validate_form({"response_policy": "owner_only", **args["form"]} if source else args["form"])
        acknowledge = acknowledges(form)
        if acknowledge:
            require(self.is_ordubashy(ctx, uow), "Only Ordubashy posts read-and-acknowledge requests; hand the document to Ordubashy",
                    "forbidden")
            require(not source, "A read-and-acknowledge request cannot be what a Task or record waits on")
            if report:
                service.reports.check(ctx, report, uow)
        require(acknowledge or not report, "report_task belongs only to a read-and-acknowledge report")
        if browser_action(form):
            require(self.is_ordubashy(ctx, uow), "Only Ordubashy asks the owner to act in a browser tab; give Ordubashy the tab "
                    "reference, the page and what the owner must do there", "forbidden")
            self.tab(ctx, form["tab"], uow)
        if source:
            service.sources.check_source(ctx, source, uow)
            require(form["response_policy"] == "owner_only", "Source-linked user input requires response_policy owner_only")
        if form.get("previous_review_id"):
            earlier = service._row(ctx, form["previous_review_id"], uow)
            require((earlier["proposer_principal_id"], earlier["state"], earlier["review_project_id"], (_input(earlier) or {}).get("kind"))
                    == (ctx.principal_id, "answered", ctx.project_id, "draft_review"),
                    "Previous review must be an answered draft review by the same proposer in this scope")
        attention = normalize_attention(args.get("attention", {}), acknowledge=acknowledge)
        row, replaced = decode_row(uow.connection.execute(
            "SELECT * FROM signoffs WHERE proposer_principal_id=? AND review_project_id IS ? AND request_key=? AND state='pending' "
            "AND superseded_by_id IS NULL", (ctx.principal_id, ctx.project_id, key)).fetchone()), None
        self.reject_historical_brief_collision(ctx, key, row, uow)
        if row and _input(row) != form:
            # A new report takes the place of the one that the owner has not acknowledged.
            require(acknowledge and acknowledges(_input(row)),
                    "This request key already has a different pending question; withdraw it before replacing", "request_conflict")
            row, replaced = None, row
        if link := row and acknowledge and service.reports.find(row["id"], uow):
            require(report and (link["task_id"], link["task_project_id"]) == (report["id"], report["project_id"]),
                    "This report already belongs to another Task; use a new request_key for a report on a different Task", "request_conflict")
        builder.record("signoffs", row["id"] if row else new_id(), row, {
            "form": form, "request_key": key, **({"attention": attention} if not row or "attention" in args else {}),
            **({"replaces_id": replaced["id"]} if replaced else {}), **({"report_task": report} if report else {})}, action="input_create")
        if replaced:
            builder.record("signoffs", replaced["id"], replaced, {"state": "cancelled"}, action="input_replace")

    def tab(self, ctx, tab_id, uow):
        """The tab as the browser lists it now; the port refuses a closed one."""
        found = self.service.ports.require("tabs", TABS_UNAVAILABLE).check(self.service.app, ctx, tab_id, uow)
        return {"id": tab_id, "title": found.get("title") or "", "url": found.get("url") or ""}

    def is_ordubashy(self, ctx, uow):
        profile = uow.repository("agent_profiles").get(ctx.principal_id) if ctx.principal_kind == "agent" else None
        return bool(profile and profile["status"] == "active" and profile["profile_json"]["role"]["id"] == ORDUBASHY_ROLE)

    def authorize_update(self, ctx, row, name, uow):
        """The proposer and the owner change a pending request, and the coordinator may alert for any agent's and withdraw it."""
        proposer = row["proposer_principal_id"]
        if ctx.principal_kind == "human":
            self.service._context(ctx, uow, owner=True)
        elif proposer != ctx.principal_id:
            known = uow.repository("principals").get(proposer)
            require(known and known["kind"] == "agent" and name in ("signoffs_attention_set", "signoffs_input_cancel")
                    and self.is_ordubashy(ctx, uow),
                    "Only the proposer, the owner or the coordinator can update this input request", "forbidden")
        require(row["state"] == "pending" and not row["superseded_by_id"], "Only pending signoffs can be updated", "invalid_transition")

    def attention(self, identity, values, uow, *, actor_id=None):
        """Stores a normalized alert; False, without any change, when it is the stored one. An alert that is new, or that becomes
        urgent or blocking, is due at once. Those two then repeat, and any other is told only once."""
        execute, now = uow.connection.execute, self.service.clock()
        old = execute("SELECT * FROM signoff_attention WHERE signoff_id=?", (identity,)).fetchone()
        if old and all(old[name] == value for name, value in values.items()):
            return False
        repeats, repeated = values["urgent"] or values["blocking"], old and (old["urgent"] or old["blocking"])
        if not values["notify"]:
            due = None
        elif not (old and old["notify"]) or repeats and not repeated:
            due = now
        else:
            due = old["next_notify_at"]
            if repeated and not repeats and (due or "") > now >= (old["snoozed_until"] or ""):
                due = None  # it was told, and only a repetition was still to come
        row = {"signoff_id": identity, **{name: int(values[name]) for name in ("notify", "urgent", "blocking")},
               "reason": values["reason"], "deadline": values["deadline"], "next_notify_at": due, "updated_at": now}
        changes = ",".join(f"{name}=excluded.{name}" for name in row if name != "signoff_id")
        execute(f"INSERT INTO signoff_attention({','.join(row)}) VALUES{marks(row)} ON CONFLICT(signoff_id) DO UPDATE SET {changes},"
                "revision=signoff_attention.revision+1", (*row.values(),))
        execute("UPDATE signoff_attention SET priority_updated_by=?,priority_updated_at=? WHERE signoff_id=?", (actor_id, now, identity))
        return True

    def apply(self, ctx, plan, uow):
        service, change = self.service, plan.changes[0]
        identity, project_id, values = change.resource.resource_id, change.resource.project_id, plain(change.values)
        row, tab = uow.repository("signoffs", project_id=project_id).get(identity), None
        if creating := change.action == "input_create":
            self.reject_historical_brief_collision(ctx, values["request_key"], row, uow)
            if browser_action(values["form"]):
                tab = self.tab(ctx, values["form"]["tab"], uow)  # it may have closed since
        else:
            scoped = replace(ctx, project_id=project_id, review_project_id=project_id)
            row = service._row(scoped, identity, uow)
            self.authorize_update(scoped, row, plan.operation_name, uow)
        existed = row is not None
        if creating and not existed:
            row = self._insert(ctx, plan, identity, project_id, values, uow)
        elif change.action == "input_cancel":
            row = service._update(row, {"state": "cancelled"}, uow)
        if "attention" in values and self.attention(identity, values["attention"], uow, actor_id=ctx.principal_id) and existed:
            row = service._update(row, {}, uow)
        result = {"signoff": service._dto(row, uow, ctx=ctx)}
        if "attention" in values:
            result["notification"] = service.notifications.announced(result["signoff"], uow)
        if tab:
            result["tab"] = tab
        if "source" in plan.arguments:
            source = plain(plan.arguments["source"])
            service.sources.check_source(ctx, source, uow)
            service.sources.check_signoff(ctx, row, uow)
            result["link"] = service.sources.link(ctx, row["id"], source, uow)
        return result

    def _insert(self, ctx, plan, identity, project_id, values, uow):
        service, repository = self.service, uow.repository("signoffs", project_id=project_id)
        form, replaces = values["form"], values.get("replaces_id")
        # One that the owner acknowledged in the meantime stays as it is.
        old = repository.get(replaces) if replaces else None
        if (old and (old["state"], old["proposer_principal_id"]) == ("pending", ctx.principal_id) and not old["superseded_by_id"]
                and acknowledges(_input(old))):
            service._update(old, {"state": "cancelled"}, uow)
        row = repository.insert({
            "id": identity, "category": "input_request", "request_key": values["request_key"],
            "review_scope_kind": "project" if project_id else "global", "proposer_principal_id": ctx.principal_id,
            "proposer_agent_id": ctx.agent_id, "initiated_by_principal_id": ctx.initiated_by_principal_id,
            "operation_name": plan.operation_name, "operation_version": 1, "proposal_revision": 1, "payload_hash": plan.payload_hash,
            "change_set": plan.canonical, "expected_targets_json": [], "policy_binding_json": plain(plan.policy_binding),
            "preview_json": {"title": form["title"], "explanation": form["explanation"], "input": form,
                             **({"replaces_id": replaces} if replaces else {})},
            "affected_scope_json": plain(plan.affected_scope), "state": "pending", "updated_sequence": uow.next_sequence("signoffs"),
            "created_at": service.clock()})
        if acknowledges(form) and values.get("report_task"):
            service.reports.link(ctx, identity, service.reports.check(ctx, values["report_task"], uow), uow)
        return row

    def _coordinator(self, ctx, uow):
        """The id of the management coordinator, who has to be the caller."""
        coordinator = self.service.ports.require("management", MANAGEMENT_UNAVAILABLE).coordinator(uow)
        require(ctx.principal_id == coordinator, NOT_DELEGATED, "forbidden")
        return coordinator

    def prepare_delegated(self, ctx, args, options, uow):
        require(ctx.principal_kind == "agent", NOT_DELEGATED, "forbidden")
        self._coordinator(ctx, uow)
        return PlanBuilder(ctx, "signoffs_input_answer_delegated", args, "Answer management input",
                           namespace=self.service.ports.references.task_namespace(ctx, args)).build()

    def apply_delegated(self, ctx, plan, uow):
        service, args, coordinator = self.service, plain(plan.arguments), self._coordinator(ctx, uow)
        service.app.authorize(ctx, service.app.registry.get("signoffs_get"), (), uow, namespace=plan.target_namespace)
        row = service._row(ctx, args["signoff_id"], uow)
        require(row["category"] == "input_request", "Only input questions can be answered through management", "forbidden")
        route, form = service.ports.management.routing_for(uow, row["id"]), row["preview_json"]["input"]
        require(route and (route["coordinator_id"], route["attention_destination"]) == (coordinator, "management")
                and route["management_allowed"] and form.get("response_policy") == "management_allowed" and form.get("kind") == "question",
                "This input request is not delegated to management", "forbidden")
        require(ctx.project_id in (None, row["review_project_id"]), "Input request is outside the coordinator scope", "forbidden")
        notes, selected = validate_response(form, args.get("notes", ""), args.get("selected_choices") or [])
        require(row["state"] == "pending" and not row["superseded_by_id"],
                "Only pending, non-superseded input requests may be delegated", "invalid_transition")
        if (not service._binding_matches(row, args["proposal_revision"], args["payload_hash"])
                or row["status_revision"] != args["expected_status_revision"]):
            raise service._stale(ctx, row, uow, "Input request binding changed; read its current outcome")
        message_id = service.notes.decision_message(ctx, row, notes, uow, summary=args.get("summary"))
        row = service._update(row, {"state": "answered", "decision_json": {
            "kind": "respond", "by": ctx.principal_id, "at": service.clock(), "message_id": message_id, "selected_choices": selected}}, uow)
        return service._decision_result(ctx, row, uow)


def _table_gate(ctx, uow):
    from qorqut_operations.tables.operations import table_context
    table_context(ctx, {"scope": "global"}, uow)
