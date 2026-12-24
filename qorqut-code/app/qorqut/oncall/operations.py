"""``find_operation`` and ``run_operation``: whatever else the dashboard can do.

Reads are the Expert sessions' read catalogue, returned as an agent's call returns them. Everything else runs where the
dashboard does it for the owner, under the same scope rules and the owner's own context: at Global scope the root
route's operations (``transport/http.py``) and what its older routes write (``transport/compatibility.py``); with a
project named, the project route's reads and the writes in ``PROJECT_WRITES``. An operation that closes a Signoff is not
here: the Signoff tools read the decision back first.
"""

import json
import re
from types import SimpleNamespace

from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.signoffs.rejection import Rejection
from qorqut.expert_agents.access import catalog_for
from qorqut.management.identity import installation_owner
from qorqut.transport import http as owner_routes
from qorqut.transport.mcp import bounded_result, named_result, option_record, split_options, tool_read, tool_schema

from .actions import action_log, ids_in, new_key
from .ports import Tool

# The read catalogue of an Expert class that holds both read layers.
READ_LAYERS = SimpleNamespace(tools=SimpleNamespace(operational="read", context="read"))
OUTCOME = "tasks_outcome_decide"
# What the dashboard does at Global scope through routes of their own, not by operation name: notes and learnings
# (``transport/compatibility.py``), and the archived projects. An operation is not served until someone adds it here.
OWN_ROUTE_OPERATIONS = frozenset({
    "notes_create", "notes_update", "notes_delete", "learnings_edit", "learnings_keep_both", "learnings_review",
    "project_restore", "project_archived_list", "context_people_list", "learnings_intake_status",
    "learnings_legacy_pending", "learnings_review_get"})
GLOBAL_OPERATIONS = (owner_routes.ROOT_OPERATION_ROUTES | owner_routes.INSTRUCTION_REVIEW_ROUTES
                     | owner_routes.GLOBAL_MESSAGE_ROUTES | owner_routes.GLOBAL_TABLE_ROUTES | OWN_ROUTE_OPERATIONS
                     | {OUTCOME})
# With a project named, a write runs only where the dashboard makes it: the Global writes that take a project, and these,
# which its pages make for a project alone (person details, context reviews, saving a context document). The generic
# project route runs far more, so a new operation is refused until someone adds it.
PROJECT_WRITES = GLOBAL_OPERATIONS | {"context_people_update", "context_review", "context_review_reopen",
                                      "context_document_update"}
# Operations that reject, answer or withdraw a Signoff. A platform approval an extension declares is told by its class.
CLOSING_SIGNOFFS = frozenset({"signoffs_reject", "signoffs_input_answer_delegated", "signoffs_input_cancel"})
# Options that make a proposal replace, and so close, an earlier Signoff.
REPLACING = ("supersedes_signoff_id", "expected_superseded_status_revision")
NOT_ARGUMENTS = ("idempotency_key", *REPLACING)
SIGNOFF_TOOLS_ONLY = ("Deciding, answering or withdrawing a Signoff goes through signoff_prepare and signoff_confirm, "
                      "which read the decision back to the owner first.")


def owner_id(parts) -> str:
    with parts.database.read() as uow:
        identity = installation_owner(uow)
    if identity is None:
        raise DomainError("unauthenticated", "No owner is registered on this installation")
    return identity


def owner_context(parts, slug=None):
    """The dashboard's own context for the owner, in the project ``slug`` names or in Global, and that project."""
    return owner_routes.owner_context(parts, owner_id(parts), slug)


def shown(parts, name, value):
    """An operation's answer as an agent reads it: public ids, cut to the size limit with every cut named."""
    request_id = value.get("request_id") or new_id()
    return bounded_result(parts.registry, name, named_result(parts.database, name, value, request_id), request_id)


def closes_a_signoff(descriptor) -> bool:
    return descriptor.name in CLOSING_SIGNOFFS or isinstance(getattr(descriptor.prepare, "__self__", None), Rejection)


def input_schema(registry, name) -> dict:
    """The operation's input as ``run_operation`` takes it: On-call gives the idempotency key itself."""
    schema = json.loads(json.dumps(plain(tool_schema(registry, name))))
    for part in (schema, *(branch for word in ("oneOf", "anyOf", "allOf") for branch in schema.get(word, []))):
        if isinstance(part.get("properties"), dict):
            for hidden in NOT_ARGUMENTS:
                part["properties"].pop(hidden, None)
        if isinstance(part.get("required"), list):
            part["required"] = [item for item in part["required"] if item not in NOT_ARGUMENTS]
    return schema


def _summary(descriptor) -> str:
    text = " ".join((descriptor.description or descriptor.name.replace("_", " ")).split())
    first = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    return first if len(first) <= 200 else first[:199] + "…"


class Operations:
    def __init__(self, parts, gate):
        self.parts, self.gate = parts, gate
        self.log = action_log(parts)

    def reads(self) -> frozenset:
        registry = self.parts.registry
        names = catalog_for(READ_LAYERS, self.parts.application, self.parts.resolver).names
        return frozenset(name for name in names if registry.get(name).effect_kind == "read")

    @staticmethod
    def places(descriptor, reads) -> list:
        """Where ``run_operation`` runs it: as a read, at Global scope, or in a named project."""
        if descriptor.name in reads:
            return ["read"]
        if descriptor.transport_only or "dashboard" not in descriptor.exposure:
            return []
        places = ["global"] if descriptor.name in GLOBAL_OPERATIONS else []
        listed = descriptor.effect_kind == "read" or descriptor.name in PROJECT_WRITES
        return places + (["project"] if listed and "project" in descriptor.scope_kinds else [])

    def find(self, session, arguments):
        words = arguments.get("words")
        if not isinstance(words, str) or not (asked := [w for w in re.split(r"[^a-z0-9]+", words.lower()) if len(w) > 1]):
            raise DomainError("validation_error", "Give a few words about what you want to do")
        limit = arguments.get("limit", 5)
        limit = max(1, min(limit, 10)) if type(limit) is int else 5
        reads, matches = self.reads(), []
        for descriptor in self.parts.registry.installed():
            places = self.places(descriptor, reads)
            if not places or closes_a_signoff(descriptor):
                continue
            named = {part.rstrip("s") for part in descriptor.name.split("_")}
            text = (descriptor.description or "").lower()
            score = sum(3 if word.rstrip("s") in named else 2 if word in descriptor.name else 1 if word in text else 0
                        for word in asked)
            if score:
                matches.append((-score, descriptor.name, descriptor, places))
        matches.sort(key=lambda match: match[:2])
        return {"operations": [{"name": name, "what": _summary(descriptor), "runs": places,
                                "input": input_schema(self.parts.registry, name)}
                               for _, name, descriptor, places in matches[:limit]],
                "matching": len(matches)}

    def run(self, session, arguments):
        name, body, slug = arguments.get("name"), arguments.get("arguments"), arguments.get("project") or None
        if not isinstance(name, str) or not name:
            raise DomainError("validation_error", "name is required")
        if body is not None and not isinstance(body, dict):
            raise DomainError("validation_error", "arguments must be an object")
        if slug is not None and not isinstance(slug, str):
            raise DomainError("validation_error", "project is a project's slug")
        body = dict(body or {})
        descriptor = self.parts.registry.get(name)
        if closes_a_signoff(descriptor):
            raise DomainError("forbidden", SIGNOFF_TOOLS_ONLY)
        if any(option in body for option in REPLACING):
            raise DomainError("forbidden", "Replacing a Signoff closes it. " + SIGNOFF_TOOLS_ONLY)
        if name in self.reads():
            return self.read(name, body, slug)
        return self.operate(session, descriptor, name, body, slug)

    def read(self, name, body, slug):
        """One catalogue read, as an Expert session of the owner makes it."""
        application = self.parts.application
        if slug is not None:
            project = owner_context(self.parts, slug)[1]["id"]
            given = body.get("project_id")
            if given is not None and (option_record(application.database, given) or given) != project:
                raise DomainError("forbidden", "The arguments name another project")
            body["project_id"] = project
        owner = owner_id(self.parts)
        with self.parts.database.read() as uow:
            context = self.parts.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow, source="mcp")
        return tool_read(application, context, name, body)

    def route_defaults(self, context, name, body):
        """What the dashboard's notes, learnings and context routes state when the caller states nothing: a new note's
        title, and the current revision of the record being changed."""
        def current(read, identity, key):
            result = self.parts.application.invoke(context, read, {identity: body[identity]})
            if result.status == "error":
                raise DomainError(result.error["code"], result.error["message"])
            return result.to_dict()["data"][key]

        if name == "notes_create" and not body.get("title"):
            body["title"] = "Daily"
        elif name in ("notes_update", "notes_delete", "context_document_update") and body.get("document_id"):
            if "expected_revision" not in body or "expected_content_hash" not in body:
                read = "context_get" if name == "context_document_update" else "notes_get"
                document = current(read, "document_id", "document")
                body.setdefault("expected_content_hash", document["content_hash"])
                body.setdefault("expected_revision", document["revision"])
        elif name in ("learnings_edit", "learnings_keep_both", "learnings_review") and body.get("learning_id"):
            if "expected_revision" not in body:
                body["expected_revision"] = current("learnings_get", "learning_id", "item")["revision"]

    def operate(self, session, descriptor, name, body, slug):
        """One operation as the dashboard's owner route runs it."""
        parts, registry = self.parts, self.parts.registry
        if slug is None and name not in GLOBAL_OPERATIONS:
            elsewhere = "project" in self.places(descriptor, self.reads())
            raise DomainError("forbidden", f"The dashboard does not run {name} at Global scope. " + (
                "Name its project with project." if elsewhere else "Look for another operation with find_operation."))
        if slug is not None and descriptor.effect_kind != "read" and name not in PROJECT_WRITES:
            raise DomainError("forbidden", f"{name} is not among the changes On-call makes in a project. Look for "
                                           "another operation with find_operation.")
        if any(guard.names(name) for guard in parts.selection.operation_guards()):
            raise DomainError("forbidden", "This operation needs a confirmation only the dashboard can give")
        context, _ = owner_context(parts, slug)
        if slug is not None:
            fields = owner_routes.own_project_fields(registry, name)
        elif name in owner_routes.ROOT_OPERATION_ROUTES:
            fields = owner_routes.root_domain_fields(registry, name)
        else:
            # The restore route reads project_id as the archived project, not as a scope.
            fields = ("project_id",) if name == "project_restore" else ()
        self.route_defaults(context, name, body)
        changes = descriptor.effect_kind != "read"
        if changes:
            body["idempotency_key"] = key = new_key(session)
        args, options = split_options(body, domain_fields=fields,
                                      resolve=lambda value: option_record(parts.database, value))
        if name == OUTCOME:
            owner_routes.outcome_scope(args, options, "global" if slug is None else "project")
        elif slug is None and name in OWN_ROUTE_OPERATIONS:
            if options.project_id is not None or options.review_project_id is not None:
                raise DomainError("forbidden", "This endpoint requires Global scope")
        elif slug is None:
            owner_routes.root_scope(name, args, options, located=owner_routes.record_located(registry, name))
        else:
            owner_routes.project_scope(name, args, options, context)

        def invoke():
            return parts.application.invoke(context, name, args, options).to_dict()

        if not changes:
            return shown(parts, name, invoke())
        target = {"operation": name, **({"project": slug} if slug else {}),
                  **{field: value for field, value in args.items()
                     if (field == "id" or field.endswith("_id")) and isinstance(value, str)}}
        with self.gate.acting(session.id) as live:
            with self.log.act(live, "run_operation", target, key, self.gate.last_owner_message(live.id)) as act:
                value = invoke()
                act.ids = ids_in(value)
                if value["status"] == "error":
                    act.error = value["error"]["code"]
        return shown(parts, name, value)


def tools(parts, gate) -> list:
    operations = Operations(parts, gate)
    return [
        Tool("find_operation",
             "Find what else the app can do. Give a few words, like 'create task'. Returns matching operations with their input.",
             {"type": "object", "required": ["words"], "properties": {
                 "words": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 10}}},
             operations.find),
        Tool("run_operation",
             "Run one operation by name (see find_operation), as the owner. arguments is its input; project is the slug of "
             "the project it works in, when it belongs to one. Signoffs are decided with signoff_prepare, not here.",
             {"type": "object", "required": ["name"], "properties": {
                 "name": {"type": "string"}, "arguments": {"type": "object"}, "project": {"type": "string"}}},
             operations.run)]
