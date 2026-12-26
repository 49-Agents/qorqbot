"""The stateful MCP endpoint. Every request, also one inside an open session, is authenticated anew."""

from collections.abc import Mapping
from dataclasses import replace
import json
import logging
import re
import threading
from types import SimpleNamespace
from uuid import UUID

import anyio
import yaml
from mcp import types
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import McpError
from starlette.requests import Request

from qorqut.agents.diagnostics import DIAGNOSTIC_OPERATIONS
from qorqut.agents.roles import SESSION_ROLE, stored_role
from qorqut.browser.operations import AGENT_BROWSER_MANAGE, BROWSER_OPERATION, WEBSITE_SIGN_IN
from qorqut.composition import public_ids as public_names
from qorqut.domains.timeline_delivery import answering
from qorqut.errors import domain_error_from_agentic
from qorqut.managed_runtime import session_models
from qorqut.native_chat.references import MAX_MESSAGE_CHARS, InputError, normalize
from qorqut.native_chat.user_input import NAME as SHOW_OPERATION
from qorqut.sessions import store as session_store
from qorqut_agentic.behavior.instructions import skill_gate_covers
from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application.batches import NAME as BATCH_NAME
from qorqut_operations.application.plans import UUID as ID_SCHEMA
from qorqut_operations.contracts import REASON_LIMIT, DomainError, InvocationOptions, OperationResult, new_id, plain
from qorqut_operations.records import public_ids

from . import batches, call_timing, coordinator_view, lean, mcp_outcomes, mcp_presentation, mcp_reads, mcp_short
from .mcp_presentation import typed
from .results import failure

logger = logging.getLogger(__name__)

# The operations that act for one native client session and so need its binding.
SESSION_OPERATIONS = frozenset({
    "todo_get", "todo_add", "todo_remove", "attention_get", "attention_add", "attention_remove",
    *(f"overseer_{name}" for name in """evidence_list episode_get input_request input_reconcile delta_get application_get
    proposals_list application_prepare application_prepare_merge application_publish application_recover
    application_record_checks application_replan application_inspect_satisfaction development_task_create
    development_task_link development_tasks_reconcile""".split())})
# Their results carry what the timelines above the Task or source they name hold that is new.
TIMELINE_WRITES = frozenset({"tasks_create", "tasks_update", "signoffs_input_create"})
# The operation that raises a card itself; every other one raises its card when its call waits for the owner.
CARD_OPERATION = "signoffs_input_create"
# What raises a card or links one to a Task, beside any change held for approval. A send's card is linked by a second call.
CARD_AND_LINK_OPERATIONS = (CARD_OPERATION, "signoffs_source_link")
# Ordubashy's conversations regularly reach the limit, so its client keeps the handoff tool loaded (Claude Code's own mark):
# filing then needs no request to load it first. Any other agent would carry the description for nothing.
HANDOFF = "compaction_handoff_file"
ALWAYS_LOADED = {"anthropic/alwaysLoad": True}
# A session whose client cannot load tool forms later (``tool_search`` false in its model entry) is sent these whole, and what
# a skill gates or the owner approves. The rest it may use is named at the end of DESCRIBE's description and run in a batch.
LISTED_IN_FULL = frozenset("""session_report compaction_handoff_file compaction_handoff_get public_act_check
    agent_context_get agent_config_get operations_batch operations_describe browser_turn tables_list tables_get
    tables_rows_list tables_rows_write tasks_get tasks_list tasks_notes_list tasks_comment personal_get
    inbox_list inbox_acknowledge""".split())
DESCRIBE = "operations_describe"
CLIENT_DESCRIPTION_LIMIT = 4096  # Claude Code cuts a longer tool description, which would lose names
NAMED_ONLY = (" More operations you may use. They are not in your tool list, so calling one directly fails: read its form with "
              "this tool, then run it as one entry in operations_batch, also when an instruction says to call it. The same "
              "permissions and approvals apply. Table rows are read with tables_rows_list and "
              "changed with tables_rows_write. Names: ")
# How many cards whose chat line is taken are remembered (``_takes_line``).
LINES_KEPT = 1000


def in_worker(function, *args):
    return anyio.to_thread.run_sync(function, *args)


def _is_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _thread_id(meta):
    values = meta.model_dump() if hasattr(meta, "model_dump") else meta
    return values.get("threadId") if isinstance(values, dict) else None


def conversation_id(headers, meta):
    """None when it cannot be told; for deduplication only, never for authority."""
    sessions = headers.getlist("x-qorqut-native-session")
    return next(filter(_is_uuid, (*(sessions if len(sessions) == 1 else ()), _thread_id(meta))), None)


def _stale_session(message):
    return DomainError("inbox_generation_stale", message)


def _bridge_binding(headers):
    pair = [headers.getlist(f"x-qorqut-{name}") for name in ("native-session", "binding-generation")]
    if [len(values) for values in pair] != [1, 1]:
        raise _stale_session("This operation requires one complete native session binding")
    (session,), (generation,) = pair
    if not (_is_uuid(session) and re.fullmatch("[1-9][0-9]{0,18}", generation) and int(generation) < 2**63):
        raise _stale_session("The native session binding is malformed")
    return session, int(generation)


# Arguments and schemas

OPTION_SCHEMAS = {
    "expected_revision": {"type": "integer", "minimum": 1,
                          "description": instruction_text("mcp-optional-for-task-writes-checked-when-given-required-when")},
    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 200},
    "project_id": ID_SCHEMA,
    "review_project_id": ID_SCHEMA,
    "supersedes_signoff_id": ID_SCHEMA,
    "expected_superseded_status_revision": {"type": "integer", "minimum": 1},
    "not_before": {
        "type": "string", "format": "date-time",
        "description": "Only to send at a certain time: that time with its offset, for example 2026-12-22T09:00:00-04:00. "
                       "The owner sees it on the card and may approve before it; the message then goes out at that time."}}
REASON_SCHEMA = {
    "type": "string", "minLength": 1, "maxLength": REASON_LIMIT,
    "description": "For the owner's card: why now, and what it answers. One or two sentences; not part of what is carried out."}
TASK_TIMELINE_SCHEMA = {
    "type": "string", "enum": ["normal", "omit"], "default": "normal",
    "description": "For a routine status-only read, omit leaves out the Project's and parent Tasks' timelines only: the "
                   "Task's own entries come when new to you or changed. timeline_omitted names the levels left out and "
                   "which you have not seen; read those before acting. normal (default) sends every level."}
# How a status read says to read what it left out, and what a receipt-only read says of a Task it could tell more about.
TASK_TIMELINE_READ = "tasks_get timeline_detail=normal"
TASK_TIMELINE_UNSEEN = "Task timeline changes you have not seen"
# Offered with a card to a caller who may use ``request_user_input``, and taken from the call by ``_split_chat_message``.
CHAT_MESSAGE_SCHEMA = {"type": "string", "minLength": 1, "maxLength": MAX_MESSAGE_CHARS,
                       "description": "Your chat line: the owner sees it in Chat with this call's card under it."}
# Offered on the same calls that raise a card, and taken from the call by ``_split_about_tasks``.
ABOUT_TASKS_SCHEMA = {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 300},
                      "description": "The Task ids this call's card is about, or [] for no Task. Nothing waits on them."}
# Names agents guess, by operation: {given: real}. Only exact synonyms; any other guess stays refused.
ARGUMENT_ALIASES = {
    "tasks_list": {"query": "search"},
    "tasks_comment": {"body": "text", "note": "text"},
    "owner_conversation_send": {"message": "text", "body": "text"},
    "fastmail_messages_search": {"query": "q", "text": "q"},
    "fastmail_reply": {"message_id": "reply_message_id"},
    "tables_rows_list": {"search": "query", "q": "query"},
    "conversation_history_search": {"q": "query", "search": "query"}}
TRANSPORT_ARGUMENTS = frozenset({"response_detail", "tool_names", "sections", "if_read_token", "timeline_detail"})
FIELD_LIMITS = ("type", "enum", "const", "format", "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems")
ENUM_LIMIT = 50


def named_options(options, resolve):
    """``resolve`` answers the internal id a public one names, or None."""
    return {key: (resolve(value) if key in ("project_id", "review_project_id", "supersedes_signoff_id")
                  and isinstance(value, str) else None) or value for key, value in options.items()}


def split_options(arguments, *, domain_fields=(), resolve=None):
    """A name in ``domain_fields`` stays the operation's own argument."""
    if not isinstance(arguments, dict):
        raise DomainError("validation_error", "Operation arguments must be an object")
    options = {key: value for key, value in arguments.items() if key in OPTION_SCHEMAS and key not in domain_fields}
    rest = {key: value for key, value in arguments.items() if key not in options}
    return rest, InvocationOptions.from_mapping(named_options(options, resolve) if resolve else options)


def _split_reason(descriptor, arguments):
    """``reason`` is for the owner's card, '' when missing; a read has none (None)."""
    if (descriptor.effect_kind == "read" or not isinstance(arguments, dict)
            or "reason" in descriptor.input_schema.get("properties", {})):
        return arguments, None
    return {key: value for key, value in arguments.items() if key != "reason"}, arguments.get("reason") or ""


def _card_argument(descriptor, arguments, name):
    """Whether ``name`` came with a call that may raise a card and is not the operation's own argument."""
    return (isinstance(arguments, dict) and name in arguments
            and (descriptor.supports_signoff or descriptor.name == CARD_OPERATION)
            and name not in descriptor.input_schema.get("properties", {}))


def _split_chat_message(descriptor, arguments):
    """The arguments without the ``chat_message`` shown with the card this call raises, and that text (``None`` when none was
    given). It is no part of the call, so it is checked here: no card is raised for a text Chat would refuse."""
    if not _card_argument(descriptor, arguments, "chat_message"):
        return arguments, None
    try:
        message = normalize(arguments["chat_message"])["message"]
    except InputError as error:
        raise DomainError("validation_error", f"chat_message: {error}") from None
    return {key: value for key, value in arguments.items() if key != "chat_message"}, message


def _split_about_tasks(descriptor, arguments):
    """The arguments without ``about_tasks``, the Tasks this call's card is about, and that list (``None`` when it was left
    out). The engine checks the ids before a card exists."""
    if not _card_argument(descriptor, arguments, "about_tasks"):
        return arguments, None
    return {key: value for key, value in arguments.items() if key != "about_tasks"}, arguments["about_tasks"]


def own_project(descriptor):
    """Whether ``project_id`` names what the operation works on instead of selecting its scope."""
    return descriptor.name == "agentic_access" or (
        "project" in descriptor.scope_kinds and "project_id" in descriptor.input_schema.get("required", ()))


def _domain_fields(descriptor):
    if descriptor.scope_kinds == {"global"}:
        return descriptor.input_schema.get("properties", {})
    return ("project_id",) if own_project(descriptor) else ()


def split_task_timeline(name, arguments):
    arguments = dict(arguments)
    if "timeline_detail" not in arguments:
        return arguments, "normal"
    detail = arguments.pop("timeline_detail")
    if name != "tasks_get" or detail not in TASK_TIMELINE_SCHEMA["enum"]:
        raise DomainError("validation_error", "timeline_detail is supported by tasks_get and must be normal or omit")
    return arguments, detail


def rename_arguments(descriptor, arguments):
    """``(arguments, [{"given", "used"}])``; an ambiguous guess is left to be refused."""
    aliases = ARGUMENT_ALIASES.get(descriptor.name)
    if not aliases or not isinstance(arguments, dict):
        return arguments, []
    defined = descriptor.input_schema.get("properties", {})
    given_for = [aliases.get(name, name) for name in arguments]
    renamed, applied = dict(arguments), []
    for given, used in aliases.items():
        if (given in arguments and used in defined and given_for.count(used) == 1
                and not any(given in names for names in (defined, OPTION_SCHEMAS, TRANSPORT_ARGUMENTS))):
            renamed[used] = renamed.pop(given)
            applied.append({"given": given, "used": used})
    return renamed, applied


def _branches(schema, *keywords):
    return [branch for keyword in keywords for branch in schema.get(keyword, [])]


def _field_limits(path, properties):
    node, found = {"properties": properties}, {}
    for part in path.split("."):
        node = node.get("items") if part.isdigit() else (node.get("properties") or {}).get(part)
        if not isinstance(node, dict):
            break
        found = node
    limits = {key: plain(found[key]) for key in FIELD_LIMITS if key in found}
    if isinstance(limits.get("enum"), list) and len(limits["enum"]) > ENUM_LIMIT:
        limits.update(enum=limits["enum"][:ENUM_LIMIT], enum_truncated=True)
    return limits


def accepted_arguments(schema, field_errors):
    properties, branches = {}, [branch for branch in _branches(schema, "oneOf", "anyOf") if isinstance(branch, dict)]
    for part in (*reversed(branches), schema):
        properties.update(part.get("properties") or {})
    summary = {"accepted": sorted(properties), "required": sorted(schema.get("required", []))}
    alternatives = [sorted(branch["required"]) for branch in branches if branch.get("required")]
    if alternatives:
        summary["required_one_of"] = alternatives
    names = []
    for path, message in field_errors.items():
        # A missing argument is reported on the whole object, by name in the message only.
        names += re.findall(r"'([^']+)' is a required property", str(message)) if path == "$" else [path]
    fields = {name: limits for name in names if name.split(".")[0] in properties and (limits := _field_limits(name, properties))}
    return {**summary, "fields": fields} if fields else summary


def _is_rejection(value):
    error = value.get("error")
    return value.get("status") == "error" and isinstance(error, dict) and error.get("code") == "validation_error"


def _with_guidance(value, read_schema):
    if not _is_rejection(value) or not isinstance(value["error"].get("field_errors"), dict):
        return value
    error = value["error"]
    try:
        summary = accepted_arguments(read_schema(), error["field_errors"])
    except Exception:
        return value
    return {**value, "error": {**error, "details": {**typed(error, "details", dict), "arguments": summary}}}


async def validation_hint(value, operation, *, read_instructions):
    if operation is None or "agent_hint" in value or not _is_rejection(value):
        return value
    try:
        instructions = await in_worker(read_instructions)
        return {**value, "agent_hint": instructions.render("tool-validation-recovery", VALUE0=json.dumps([operation]))}
    except Exception:
        return value


def shows_cards(application, context, uow):
    """Whether this caller may use ``request_user_input``, as its tool list says."""
    try:
        application.authorize(replace(context, project_id=None, review_project_id=None),
                              application.registry.get(SHOW_OPERATION), (), uow, namespace="global")
        return True
    except (DomainError, KeyError):
        return False


def tool_schema(registry, name, *, asks_owner=False, shows_cards=False):
    """``asks_owner``: this caller's calls wait for the owner, so they must say why. ``shows_cards``: this caller may use
    ``request_user_input``, so a call that raises a card can show it in Chat."""
    descriptor = registry.get(name)
    schema, operation, writes = plain(descriptor.input_schema), descriptor.name, descriptor.effect_kind != "read"
    if descriptor.transport_only:
        return schema
    offered = set(OPTION_SCHEMAS) if writes else {"project_id", "review_project_id"}
    if not getattr(descriptor, "takes_revision", True):
        offered.discard("expected_revision")
    if not getattr(descriptor, "sends", False):
        offered.discard("not_before")
    domain = schema.get("properties", {})
    properties = schema["properties"] = {
        **{key: option for key, option in OPTION_SCHEMAS.items() if key in offered}, **domain}
    if operation in mcp_presentation.COMPACT_OPERATIONS:
        properties["response_detail"] = mcp_presentation.detail_schema(operation)
    if operation == "agent_config_get":
        properties.update(mcp_presentation.SELECTION_SCHEMAS)
    if operation in mcp_reads.OPERATIONS:
        properties["if_read_token"] = mcp_reads.TOKEN_SCHEMA
    if operation == "tasks_get":
        properties["timeline_detail"] = TASK_TIMELINE_SCHEMA
    required = {*schema.get("required", []), *(["idempotency_key"] if writes else [])}
    if asks_owner:
        reason = "rationale" if "rationale" in properties else "reason"
        properties.setdefault(reason, REASON_SCHEMA)
        required.add(reason)
    if asks_owner or operation == CARD_OPERATION:
        properties.setdefault("about_tasks", ABOUT_TASKS_SCHEMA)
        if shows_cards:
            properties.setdefault("chat_message", CHAT_MESSAGE_SCHEMA)
    if operation == "project_archive":
        required.add("expected_revision")
        properties["expected_revision"] = {**properties["expected_revision"], "description": (
            "Required: read the revision from project_config_get for the same project_id. If it changed, re-read and review the "
            "project before proposing again. This proposal still requires owner approval.")}
    for key, value in descriptor.alias_bindings.get(name, {}).items():
        properties[key] = {**properties.get(key, {}), "const": plain(value)}
        required.discard(key)
    schema["required"] = sorted(required)
    # A strict branch must accept the transport's fields too, since they belong to the same object.
    added = {key: value for key, value in properties.items() if key not in domain}
    for branch in _branches(schema, "oneOf", "anyOf", "allOf"):
        if branch.get("type") == "object" or "properties" in branch:
            branch["properties"] = {**added, **branch.get("properties", {})}
    return schema


def without_relay(schema):
    """Only the configured coordinator may relay another speaker's words."""
    text = json.dumps(schema)
    if "relay" not in text:
        return schema
    schema = json.loads(text)
    for part in (schema, *_branches(schema, "oneOf", "anyOf", "allOf")):
        if isinstance(part.get("properties"), dict):
            part["properties"].pop("relay", None)
        if isinstance(part.get("required"), list):
            part["required"] = [name for name in part["required"] if name != "relay"]
    return schema


# Results

class _Lazy:
    """Names worked out on the first ``in``, which only a result over the size limit asks."""

    def __init__(self, read):
        self._read, self._names = read, None

    def __contains__(self, name):
        if self._names is None:
            self._names = frozenset(self._read())
        return name in self._names


def _record(database, value):
    with database.read() as uow:
        return public_ids.resolve(uow.connection, value)


def option_record(database, value):
    found = _record(database, value) if public_ids.is_public(value) else None
    return found[1] if found is not None and found[0] == "record" else None


def written_outcome(database, arguments):
    found = _record(database, arguments["outcome_id"])
    return arguments if found is None else {**arguments, "outcome_id": found[1]}


def named_result(database, name, value, request_id):
    if database is None or not isinstance(value, dict) or value.get("status") != "ok":
        return value
    try:
        pairs = mcp_presentation.internal_ids(value, name)
        return mcp_presentation.named(value, public_names.names(database, pairs), name) if pairs else value
    except Exception:
        logger.exception("MCP public ids were not named: %s", request_id)
        return value


def bounded_result(registry, name, value, request_id):
    def narrowing():
        try:
            return tool_schema(registry, name).get("properties", {})
        except Exception:
            return ()

    try:
        data = value.get("data")
        # The input of a one-event inbox read is exact: it is neither measured nor cut.
        exact = mcp_presentation.select(data, ("input",)) if name == "inbox_list" and isinstance(data, dict) else {}
        if exact:
            value = {**value, "data": {key: item for key, item in data.items() if key not in exact}}
        bounded, notice = mcp_presentation.bound(value, narrowing=_Lazy(narrowing), operation=name)
        if exact:
            bounded = {**bounded, "data": {**bounded["data"], **exact}}
    except Exception:
        logger.exception("MCP result bounding failed: %s", request_id)
        return value
    if notice is not None:
        logger.warning(
            "MCP result cut to fit: operation=%s request=%s full_characters=%s lists=%s texts=%s", name, request_id,
            notice.get("full_characters"), [(row["path"], row["returned"], row["of"]) for row in notice.get("lists", [])],
            [(row["path"], row["returned_characters"], row["of_characters"]) for row in notice.get("texts", [])])
    return bounded


def _task_of(value):
    return typed(typed(value, "data", dict), "task", dict) if value.get("status") == "ok" else {}


def _with_data(value, **facts):
    return {**value, "data": {**value["data"], **facts}}


def _notes_pointer(value):
    task = _task_of(value)
    if not task:
        return value
    hidden = {"notes", "note_count", "notes_next_cursor", "notes_hidden", "notes_omitted", "notes_omitted_read"}
    return _with_data(value, task={**{key: item for key, item in task.items() if key not in hidden}, "notes": {
        "count": task.get("note_count", 0), "read_with": "tasks_notes_list",
        "about": "this Task's conversation, newest page first"}})


def _unsettled_outcomes(value):
    task = _task_of(value)
    outcomes = typed(task, "outcomes", list)
    open_ones = [row for row in outcomes if not isinstance(row, dict) or row.get("state") not in ("satisfied", "waived")]
    if len(open_ones) == len(outcomes):
        return value
    return _with_data(value, task={**task, "outcomes": open_ones, "outcomes_settled": {
        "count": len(outcomes) - len(open_ones), "read_with": "tasks_get(task_id, include_settled_outcomes=true)"}})


def _written_task(context, arguments, result):
    """Names the Task as stored: a ``task_id`` alone runs where the engine found it."""
    task = result.data.get("task") if isinstance(result.data, Mapping) else None
    if not isinstance(task, Mapping) or not isinstance(task.get("id"), str) or "project_id" not in task:
        return context, arguments
    project_id = task["project_id"]
    return replace(context, project_id=project_id, review_project_id=project_id), {**arguments, "task_id": task["id"]}


def _failed(error, request_id):
    return OperationResult.failure(error, request_id=request_id).to_dict()


def tool_read(application, context, name, arguments):
    """One read as the same tool call shows it, without a request; exposure and authority are not checked."""
    request_id, registry, database = new_id(), application.registry, application.database
    descriptor = registry.get(name)
    operation = descriptor.name
    arguments, _ = rename_arguments(descriptor, dict(arguments or {}))
    arguments, detail = mcp_presentation.split_detail(operation, arguments)
    arguments, _ = split_task_timeline(operation, arguments)
    arguments, selections = mcp_presentation.split_selections(operation, arguments, detail)
    args, options = split_options(arguments, domain_fields=_domain_fields(descriptor),
                                  resolve=lambda value: option_record(database, value))
    args = registry.bind_arguments(operation, args)
    value = application.invoke(context, name, args, options).to_dict()
    value = mcp_presentation.present(operation, value, detail, **selections, arguments=args)
    return bounded_result(registry, name, named_result(database, name, value, request_id), request_id)


class RegisteredAgentCaller:
    """Other session kinds bring a caller with these methods."""

    scope = "agent"

    def __init__(self, runtime, authentication):
        self.runtime, self.authentication = runtime, authentication

    def authenticate(self, authorization):
        return self.authentication.agent(authorization)

    def identity(self, actor):
        return actor.principal.id, actor.credential_id, actor.registration_id

    def _config(self, actor):
        return self.runtime.resolver.resolve_agent_config(actor.principal, include_preparation=False).data

    def _skill_gates(self, actor, config):
        """``(tool pattern, skill to read first)`` pairs."""
        from qorqut.native_chat.selection import selected
        from qorqut_agentic.behavior.instructions import ALWAYS_SKILLS, FIRST_CONVERSATION_SKILLS, skill_gate_tools
        loaded = ()
        with self.runtime.database.read() as uow:
            session = selected(uow.connection, actor.principal.id)
            if session and session.runtime == "codex":
                return ()
            if config.get("role", {}).get("id") == "ordubashy":
                from qorqut.management.identity import configured_ordubashy
                if configured_ordubashy(uow) == config.get("agent_id"):
                    loaded = (*ALWAYS_SKILLS, *FIRST_CONVERSATION_SKILLS)
        return tuple((pattern, skill["name"]) for skill in config["skills"] if skill["name"] not in loaded
                     for pattern in skill_gate_tools(skill.get("read_for")))

    def inventory(self, actor):
        try:
            config = self._config(actor)
            gates = self._skill_gates(actor, config) if config.get("skills") else ()
            return [{**row, "skill_gate": gates} if gates else row for row in config["tools"]]
        except DomainError:
            return self._repair_tools(actor)

    def _repair_tools(self, actor):
        """For an agent whose configuration cannot be resolved."""
        context, rows = self.runtime.agent_context(actor.principal, diagnostic=True), []
        with self.runtime.database.read() as uow:
            for name in sorted(DIAGNOSTIC_OPERATIONS):
                try:
                    descriptor = self.runtime.registry.get(name)
                    policy = descriptor.project_policy if context.project_id else descriptor
                    self.runtime.application.authorize(context, policy, (), uow)
                except DomainError:
                    continue
                rows.append({"canonical_operation": name, "exposed_aliases": [], "available": True})
        return rows

    def check_operation(self, canonical_name):
        pass

    def validate_options(self, actor, canonical_name, options):
        pass

    def validate_arguments(self, actor, canonical_name, args):
        pass

    @staticmethod
    def exposes(descriptor):
        from qorqut.composition.policy import HOST_STAGED_OPERATIONS
        return (not descriptor.owner_only and "mcp" in descriptor.exposure
                and descriptor.name not in HOST_STAGED_OPERATIONS)

    def invocation_context(self, actor, *, canonical_name, options, native_binding=None):
        context = self.runtime.agent_context(
            actor.principal, diagnostic=canonical_name in DIAGNOSTIC_OPERATIONS, project_id=options.project_id,
            session_registration_id=actor.registration_id, review_project_id=options.review_project_id)
        if native_binding is None:
            return context
        session, generation = native_binding
        return replace(context, inbox_session_id=session, inbox_generation=generation)

    def attention_binding(self, actor, headers, meta):
        """``(native session, generation)``. Only a shared Codex bridge that says it has no pair is matched by the call's thread."""
        if (headers.getlist("x-qorqut-native-session") or headers.getlist("x-qorqut-binding-generation")
                or headers.getlist("x-qorqut-binding-reason") != ["shared_app_server_without_thread_provenance"]):
            return _bridge_binding(headers)
        thread = _thread_id(meta)
        if not _is_uuid(thread):
            raise _stale_session("This operation requires the calling Codex thread identity")
        with self.runtime.database.read() as uow:
            owner = uow.connection.execute(
                "SELECT consumer_id,binding_json,generation,desired_state FROM native_session_owners WHERE agent_id=?",
                (actor.principal.id,)).fetchone()
        if owner is None or (owner["consumer_id"], owner["desired_state"]) != (thread, "running"):
            raise _stale_session("The calling Codex thread is not the selected native session")
        binding = json.loads(owner["binding_json"])
        if [binding.get(key) for key in ("registration_id", "runtime", "session_id")] != [actor.registration_id, "codex", thread]:
            raise _stale_session("The calling Codex registration does not own the native session")
        return thread, owner["generation"]

    def check_batch(self, actor):
        if not any(row["canonical_operation"] == BATCH_NAME and row["available"] and row["effective_mode"] == "allow"
                   for row in self._config(actor)["tools"]):
            raise DomainError("policy_denied", "Batch execution is not allowed for this agent")
        return actor


class MCPTransport:
    def __init__(self, runtime, authentication, origins, caller=None):
        self.runtime, self.authentication, self.origins = runtime, authentication, origins
        self.caller = caller or RegisteredAgentCaller(runtime, authentication)
        self.read_revalidation = mcp_reads.ReadRevalidation()
        self._lines = {}        # the cards whose chat line is taken, oldest first (``_takes_line``)
        self._discovery_lock = threading.Lock()
        self._discoveries = self._published = 0
        self._generation, self._definitions = None, {}
        self.server = Server("qorqut", version="2.0.0")
        self.manager = StreamableHTTPSessionManager(
            self.server, json_response=True, session_idle_timeout=3600, max_request_body_size=2 * 1024 * 1024,
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False))
        self.server.list_tools()(self._list_tools)
        self.server.call_tool(validate_input=False)(self._call_tool)

        async def no_definition(tool_name):
            return None

        # On a miss the SDK would run all of tools/list inside a call, into one cache shared by callers that see different
        # tools, and only for the input validation that is off: every operation validates its own arguments.
        self.server._get_cached_tool_definition = no_definition

    async def _list_tools(self):
        try:
            actor = self._request_actor(authority=False)

            def discover():
                self.runtime.require_authority()
                return self._discover_tools(actor)

            return await in_worker(discover)
        except DomainError as exc:
            raise McpError(types.ErrorData(code=-32000, message=exc.message, data=exc.to_dict())) from exc

    async def _call_tool(self, name, arguments):
        # A timeline counts as read only once the answer that goes out holds it: cut to size, kept as receipts or shortened
        # after a batch error, it is sent again by the next read.
        with answering() as waiting:
            result = await self._answer(name, arguments)
        if waiting:
            await self._record_timelines(waiting, result.content[0].text)
        return result

    async def _record_timelines(self, waiting, text):
        """Record what ``text``, the answer as it goes out, holds of the timelines this call delivered. Above the largest
        accepted size the client may keep the answer in a file, so none of it counts as read."""
        if len(text) > mcp_outcomes.LARGEST_ACCEPTED:
            return

        def record():
            loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)      # a full answer takes the Python one 50 ms
            answer = yaml.load(text, Loader=loader) if text.startswith("response_detail: text\n") else json.loads(text)
            self.runtime.timeline_delivery.record_answered(waiting, answer)

        try:
            await in_worker(record)
        except Exception:
            logger.exception("Timeline delivery record failed")

    async def _answer(self, name, arguments):
        if name != BATCH_NAME:
            value = await self._single_result(name, arguments)
            wire = await self._coordinator_view(name, arguments, mcp_presentation.finalize(value))
            return types.CallToolResult(content=self._content_blocks(wire),
                                        isError=value["status"] == "error")
        registry = self.runtime.registry
        started, checks, calls = call_timing.now(), {}, 0

        async def authorize():
            with call_timing.phase(checks, "checks_ms"):
                return await self._authorize_batch()

        try:
            await authorize()
            arguments = registry.bind_arguments(name, arguments)
            batches.validate_entries(arguments, registry)
            calls = len(arguments["operations"])
            value = await batches.execute(arguments, invoke=self._single_result, authorize=authorize, registry=registry)
        except DomainError as exc:
            value = _failed(exc, new_id())
        except Exception:
            request_id = new_id()
            logger.exception("MCP batch failed: %s", request_id)
            value = _failed(DomainError("internal_error", "The batch failed; use its correlation ID for diagnosis"), request_id)
        call_timing.batch_finished(name, value.get("request_id"), calls, self._admission_ms(), checks.get("checks_ms", 0.0),
                                   started)
        failed, structured = value["status"] == "error", None
        receipts = isinstance(arguments, dict) and arguments.get("result_detail") == "receipts"
        whole = mcp_presentation.finalize(value)
        wire = mcp_outcomes.batch_index(whole, receipts=receipts)
        blocks = self._content_blocks(mcp_outcomes.batch_receipts(wire) if receipts else wire)
        if (failed and not receipts and "operation_statuses" in wire
                and len(blocks[0].text) > mcp_outcomes.BATCH_ERROR_BUDGET):
            # Read back from the text, which has no private image data in it.
            structured = json.loads(blocks[0].text)
            blocks[0].text = mcp_outcomes.compact_error(structured)
        blocks[0].text = mcp_outcomes.name_lost_lines(whole, blocks[0].text)
        return types.CallToolResult(content=blocks, structuredContent=structured, isError=failed)

    def _discover_tools(self, actor):
        with self._discovery_lock:
            self._discoveries += 1
            sequence = self._discoveries
        view = self.runtime.resolver.require_agentic_view()
        with view.read_snapshot():
            inventory, instructions = self.caller.inventory(actor), view.tool_instructions()
            registry = self.runtime.registry
            # Definitions are shared while the registry is frozen and the instruction texts stay the same.
            generation = (registry, json.dumps(instructions.messages, sort_keys=True)) if registry.frozen else None
            with self._discovery_lock:
                # A reader that started earlier must not replace what a later one published.
                if sequence >= self._published:
                    self._published = sequence
                    if generation is None or generation != self._generation:
                        self._generation, self._definitions = generation, {}
                definitions = self._definitions if generation is not None and generation == self._generation else {}
            # None when it cannot be told: the relay parameter stays listed and the forms stay whole.
            coordinator, tools = self._may_relay(actor), []
            short, by_name = coordinator is False and self._sends_short_list(actor, inventory), set()
            cards = any(row["available"] and row["canonical_operation"] == SHOW_OPERATION for row in inventory)
            for row in inventory:
                if not row["available"]:
                    continue
                descriptor = registry.get(row["canonical_operation"])
                asks_owner = descriptor.supports_signoff and "signoff" in (
                    row["effective_mode"], *row.get("scope_modes", {}).values())
                for name in (row["canonical_operation"], *row["exposed_aliases"]):
                    skill = min((skill for pattern, skill in row.get("skill_gate", ()) if skill_gate_covers(pattern, name)),
                                default=None)
                    key = name, skill, coordinator, asks_owner, cards
                    if key not in definitions:
                        definitions[key] = self._definition(registry, descriptor, instructions, *key)
                    tools.append(definitions[key].model_copy(deep=True))
                    if short and not (skill or asks_owner or descriptor.name in LISTED_IN_FULL):
                        by_name.add(name)
            return self._name_only(tools, by_name) if by_name else tools

    def _sends_short_list(self, actor, inventory) -> bool:
        """Whether the caller is a session whose model entry says ``tool_search`` false and who may use both tools that
        reach a form it is not sent. False when that cannot be told."""
        usable = {row["canonical_operation"] for row in inventory
                  if row["available"] and row.get("effective_mode") == "allow"}
        if not self._for_agent() or not {DESCRIBE, BATCH_NAME} <= usable:
            return False
        try:
            with self.runtime.database.read() as uow:
                if stored_role(uow.connection, actor.principal.id) != SESSION_ROLE:
                    return False
                row = session_store.get(uow.connection, actor.principal.id)
            return session_models.entry_for_row(self.runtime.paths, row).get("tool_search") is False
        except Exception:  # noqa: BLE001 - it cannot be told: every form is listed
            return False

    @staticmethod
    def _name_only(tools, names):
        """``tools`` with those in ``names`` only named; every form when the client would cut the text that names them."""
        describe = next(tool for tool in tools if tool.name == DESCRIBE)
        text = describe.description + NAMED_ONLY + " ".join(sorted(names))
        if len(text) > CLIENT_DESCRIPTION_LIMIT:
            return tools
        describe.description = text
        return [tool for tool in tools if tool.name not in names]

    @staticmethod
    def _definition(registry, descriptor, instructions, name, skill, coordinator, asks_owner, cards):
        text = instructions.description((descriptor.description or name.replace("_", " "))
                                        + mcp_presentation.description(descriptor.name))
        if skill:
            text = f"Read the {skill} skill first in this conversation; the call is refused until you do. {text}"
        schema = tool_schema(registry, name, asks_owner=asks_owner, shows_cards=cards)
        relays = coordinator is not False
        schema = instructions.metadata(schema if relays else without_relay(schema))
        if coordinator:
            # Its standing instructions state what this leaves out (``agents.context``).
            text, schema = mcp_short.shortened(text, schema, instructions)
        reads, external = descriptor.effect_kind == "read", descriptor.external_read
        return types.Tool(
            name=name, description=text, inputSchema=schema,
            annotations=types.ToolAnnotations(
                readOnlyHint=reads, destructiveHint=not reads, idempotentHint=not external,
                openWorldHint=external or descriptor.effect_kind == "job"),
            _meta=ALWAYS_LOADED if relays and descriptor.name == HANDOFF else None)

    def _may_relay(self, actor) -> bool | None:
        """Whether the caller is the configured Ordubashy in person, the one caller allowed to relay and the one whose
        instructions carry the shared field rules; None when that cannot be told. The call itself is checked again."""
        from qorqut_operations.global_agents import is_coordinator
        try:
            with self.runtime.database.read() as uow:
                return bool(is_coordinator(uow.connection, actor.principal.id))
        except Exception:
            return None

    async def _coordinator_view(self, name, arguments, wire):
        """``wire`` in its last form for Ordubashy in person (``coordinator_view``); anyone else's answer, and one whose caller
        cannot be told, goes out as it is."""
        try:
            operation = self.runtime.registry.get(name).name
            if operation not in coordinator_view.FORMS or not isinstance(self.caller, RegisteredAgentCaller):
                return wire
            if await anyio.to_thread.run_sync(self._may_relay, self._request_actor(authority=False)) is not True:
                return wire
        except Exception:  # noqa: BLE001 - an unknown tool or caller: its answer is already made
            return wire
        return coordinator_view.shape(operation, arguments, wire)

    @staticmethod
    def _content_blocks(wire):
        images = []

        def strip(value):
            if isinstance(value, list):
                return [strip(item) for item in value]
            if not isinstance(value, dict):
                return value
            private, hidden = value.get("_mcp_images"), {"_mcp_images"}
            if isinstance(private, list):
                images.extend(item for item in private if isinstance(item, dict))
                # Only here do the bytes repeat an image block; an attachment read needs its own.
                hidden.add("content_base64")
            return {key: strip(item) for key, item in value.items() if key not in hidden}

        blocks = [types.TextContent(type="text", text=mcp_presentation.serialize(strip(wire)))]
        for image in images:
            data, mime_type = image.get("data"), image.get("mime_type")
            if isinstance(data, str) and isinstance(mime_type, str) and mime_type.startswith("image/"):
                blocks.append(types.ImageContent(type="image", data=data, mimeType=mime_type))
        return blocks

    def _option_record(self, value):
        return option_record(self.runtime.database, value)

    def _for_agent(self):
        return isinstance(self.caller, RegisteredAgentCaller)

    def _conversation(self):
        request = self.server.request_context
        return conversation_id(request.request.headers, request.meta)

    async def _single_result(self, name, arguments, actor=None, *, deliver_context=True):
        """``deliver_context=False`` reduces the result to its receipt, and nothing counts as delivered to the conversation."""
        request_id, delivery = new_id(), None
        timing = call_timing.start(self._admission_ms() if actor is None else 0.0)     # a batch entry had none of its own
        given = arguments if isinstance(arguments, dict) else {}
        try:
            value = await self._single_result_timed(
                name, arguments, actor, request_id, timing, **({} if deliver_context else {"deliver_context": False}))
            operation, to_agent = timing["operation"], deliver_context and self._for_agent()
            if (to_agent and operation == "inbox_list" and given is arguments and "event_id" not in given
                    and value.get("status") == "ok"):
                try:
                    from qorqut.inbox.delivery import InboxDelivery
                    reader = (actor or self._request_actor(authority=False)).principal.id, self._conversation()
                    delivery = InboxDelivery(self.runtime)
                    value = await in_worker(delivery.page, *reader, value)
                except Exception:
                    delivery = None
                    logger.exception("Inbox delivery failed for %s", request_id)
            shaping = call_timing.now()
            value = named_result(getattr(self.runtime, "database", None), name, value, request_id)
            if operation == BROWSER_OPERATION and (
                    given.get("action") == "command" or given.get("action") == "reconcile" and value.get("status") == "error"):
                value = mcp_outcomes.browser_command(value)
            if not deliver_context:
                value = mcp_outcomes.receipt_result(value, operation=operation)
            lean_call = self._lean_call(operation, arguments, actor)
            if lean_call:
                value = lean.shape(lean_call, value)
            value = mcp_outcomes.whole_line(value, bounded_result(self.runtime.registry, name, value, request_id),
                                            card=operation != SHOW_OPERATION)
            call_timing.since(timing, "shaping_ms", shaping)
            if delivery:
                try:
                    await in_worker(delivery.record, *reader, value)
                except Exception:
                    logger.exception("Inbox delivery record failed for %s", request_id)
            if "browser_outcome" in value:
                value = {"browser_outcome": value["browser_outcome"], **value}
            if to_agent and value.get("status") == "ok":
                value = await self._extension_notes(name, operation, value, actor, request_id)
            return value
        finally:
            call_timing.finish(timing, request_id)

    def _admission_ms(self):
        """How long this request's authentication took (``__call__``), its wait for a worker thread included."""
        try:
            return self.server.request_context.request.scope.get("qorqut.admission_ms", 0.0)
        except (LookupError, AttributeError):
            return 0.0

    def _lean_call(self, operation, arguments, actor):
        """This call as ``lean`` needs it; ``None`` for a caller that is not an agent, or a call that never got that far."""
        if not self._for_agent() or operation == "unknown" or not isinstance(arguments, dict):
            return None
        try:
            agent_id = (actor or self._request_actor(authority=False)).principal.id
            return lean.Call(self.runtime, agent_id, self._conversation(), operation, arguments)
        except Exception:
            return None     # the answer goes out as it is

    async def _extension_notes(self, name, operation, value, actor, request_id):
        registry = getattr(self.runtime, "extension_registry", None)
        if registry is None or not registry.found:
            return value
        try:
            agent_id = (actor or self._request_actor(authority=False)).principal.id
            request = self.server.request_context
            headers, meta = request.request.headers, request.meta
        except (DomainError, LookupError, AttributeError):
            return value

        def noted():
            from qorqut import extension_hooks
            entries = extension_hooks.tool_entries(
                extension_hooks.entries_for(registry, agent_id, "after_tool"), (name, operation))
            if not entries:
                return value
            used = None
            if any(entry.if_used or entry.unless_used for entry in entries) and (conversation := conversation_id(headers, meta)):
                from qorqut.agents.checkpoints import native_checkpoint
                native = native_checkpoint(self.runtime, agent_id, conversation)
                # The activity hook notes this call only after its result, yet it counts as used.
                used = [*native.get("used", ()), operation, name] if native else None
            result, composition = extension_hooks.tool_notes(
                value, entries, used, self._instructions(), budget=mcp_presentation.RESULT_CHARACTER_BUDGET,
                size=lambda result: len(mcp_presentation.serialize(mcp_presentation._unprotected(result))))
            if composition is None:
                return value
            from qorqut.composition.locations import agent_workspace_of
            extension_hooks.write_rest(agent_workspace_of(self.runtime.paths, agent_id), composition)
            try:
                from qorqut_operations.contracts import utc_now
                with self.runtime.database.transaction(operation="mcp.extension_deliveries") as uow:
                    self.runtime.application.ensure_writes_open(uow)
                    extension_hooks.record(
                        uow.connection, agent_id, "after_tool", extension_hooks.deliveries(composition), at=utc_now(),
                        session_id=conversation_id(headers, meta), request_id=request_id)
            except Exception:
                logger.exception("The delivery of extension notes could not be recorded: %s", request_id)
            return result

        try:
            return await in_worker(noted)
        except Exception:
            logger.exception("Extension notes failed; the result is returned without them: %s", request_id)
            return value

    def _instructions(self):
        return self.runtime.resolver.require_agentic_view().runtime_instructions()

    async def _single_result_timed(self, name, arguments, actor, request_id, timing, *, deliver_context=True):
        # ``operation`` stays None until the caller may know that the tool exists; ``result`` until something ran.
        call = SimpleNamespace(name=name, request_id=request_id, timing=timing, deliver=deliver_context, operation=None,
                               renamed=[], context=None, dispatched=False, result=None)
        try:
            self._admit(call, arguments, actor)
            call.result = await call_timing.in_worker(timing, lambda: self._dispatch(call))
            return await self._recoverable(await self._presented(call), call, call.context)
        except DomainError as exc:
            if call.result is None:
                return await self._recoverable(_failed(exc, request_id), call)
            logger.exception("MCP could not present a returned result: %s", request_id)
        except Exception:
            logger.exception("MCP operation or result presentation failed: %s", request_id)
        if isinstance(call.result, OperationResult):
            # What ran is shown in full rather than reported as failed, which would invite a repeat.
            try:
                original = call.result.to_dict()
                if call.result.status != "error":
                    original["warnings"] = [*original.get("warnings", []),
                                            "Could not format the receipt; the original result is shown."]
                return original
            except Exception:
                logger.exception("MCP original result could not be formatted: %s", request_id)
        error = mcp_outcomes.uncertain_effect() if call.dispatched else DomainError(
            "internal_error", "The operation failed; use its correlation ID for diagnosis")
        return _failed(error, request_id)

    def _admit(self, call, arguments, actor):
        # A batch entry brings the actor its batch has just authorized; any other call is gated in ``_dispatch``.
        call.gated, call.actor = not actor, actor or self._request_actor(authority=False)
        call.descriptor = descriptor = self.runtime.registry.get(call.name)
        operation = call.timing["operation"] = descriptor.name
        if not self.caller.exposes(descriptor):
            raise DomainError("forbidden", "This operation is not exposed to agent MCP")
        from qorqut.overseer.operations import WRITE as OVERSEER_WRITES
        call.bridged = descriptor.transport_only and operation in OVERSEER_WRITES
        if descriptor.transport_only and not call.bridged:
            raise DomainError("validation_error", "Nested transport operations are not supported")
        self.caller.check_operation(operation)
        call.operation = operation
        arguments, call.renamed = rename_arguments(descriptor, arguments)
        arguments, call.detail = mcp_presentation.split_detail(operation, arguments)
        arguments, timeline = split_task_timeline(operation, arguments)
        arguments, call.selections = mcp_presentation.split_selections(operation, arguments, call.detail)
        arguments, call.read_token = mcp_reads.split(operation, arguments, call.detail)
        arguments, reason = _split_reason(descriptor, arguments)
        arguments, call.chat_message = _split_chat_message(descriptor, arguments)
        arguments, call.about_tasks = _split_about_tasks(descriptor, arguments)
        call.called_at = self.runtime.application.signoffs.clock() if call.chat_message is not None else None
        args, options = split_options(arguments, domain_fields=_domain_fields(descriptor), resolve=self._option_record)
        # The compact configuration views never show the briefing, whose reads are slow.
        options = replace(options, reason=reason, about_tasks=call.about_tasks,
                          omit_work_briefing=operation == "agent_config_get" and call.detail != "full")
        call.args, call.options = args, options
        with call_timing.phase(call.timing, "checks_ms"):
            self.caller.validate_options(call.actor, operation, options)
            self.caller.validate_arguments(call.actor, operation, args)
        call.skip_timeline = timeline == "omit" or not call.deliver
        call.for_agent, limit = self._for_agent(), args.get("notes_limit", 0)
        call.skip_notes = operation == "tasks_get" and call.for_agent and type(limit) is int and limit == 0
        call.request = self.server.request_context if call.for_agent and operation in SESSION_OPERATIONS else None

    def _dispatch(self, call):
        """Runs on a worker thread."""
        if call.gated:
            with call_timing.phase(call.timing, "checks_ms"):
                self.runtime.require_authority()
        with call_timing.phase(call.timing, "configuration_ms"):
            binding = {} if call.request is None else {"native_binding": self.caller.attention_binding(
                call.actor, call.request.request.headers, call.request.meta)}
            context = self.caller.invocation_context(call.actor, canonical_name=call.operation, options=call.options, **binding)
        call.context = replace(context, request_id=call.request_id)
        with call_timing.phase(call.timing, "execution_ms"):
            return self._execute(call, call.context, call.operation, call.args)

    def _execute(self, call, context, operation, args):
        runtime, application, descriptor = self.runtime, self.runtime.application, call.descriptor
        if not call.bridged and operation not in (WEBSITE_SIGN_IN, AGENT_BROWSER_MANAGE, BROWSER_OPERATION):
            call.dispatched = descriptor.effect_kind != "read"
            return application.invoke(context, call.name, {**args, "notes_limit": 0} if call.skip_notes else args, call.options)
        # These run outside the engine, so what it does before a handler is done here.
        runtime.registry.bind_arguments(operation, args)
        if call.bridged:
            from qorqut_agentic.errors import AgenticError
            with runtime.database.read() as uow:
                application.authorize(application.current_context(context, uow), descriptor, (), uow, namespace="global")
            call.dispatched = True
            try:
                value = runtime.overseer.mutate(operation, context, args)
            except AgenticError as error:
                raise domain_error_from_agentic(error) from error
            return OperationResult.ok(value, request_id=call.request_id)
        namespace = application.namespace(context, descriptor, args)
        with runtime.database.read() as uow:
            application.authorize(context, descriptor, (), uow, namespace=namespace, arguments=args)
        action, agent_id, key = args["action"], call.actor.principal.id, call.options.idempotency_key
        if operation == BROWSER_OPERATION:
            call.dispatched = action not in ("list", "status", "artifact")
            value = runtime.browser_access.tool(call.actor, action, {**args, "idempotency_key": key})
        elif operation == WEBSITE_SIGN_IN:
            from qorqut.browser import sign_in
            call.dispatched = action != "status"
            value = sign_in.agent_call(runtime, agent_id, args)
        else:
            from qorqut.browser import setup
            call.dispatched = action != "status"
            value = setup.agent_manage(runtime, agent_id, args, key)
        return OperationResult.ok(value, request_id=call.request_id)

    async def _presented(self, call):
        operation, args, ok, value = call.operation, call.args, call.result.status == "ok", call.result.to_dict()
        shown_args = args
        if (operation == "tasks_outcome_report" and ok and call.detail != "full"
                and not public_ids.is_internal(args.get("outcome_id"))):
            try:
                shown_args = await in_worker(written_outcome, self.runtime.database, args)
            except Exception:
                logger.exception("Outcome receipt lookup failed for %s", call.request_id)
        if operation == "tasks_get" and call.for_agent and args.get("include_settled_outcomes") is not True:
            value = _unsettled_outcomes(value)
        shaping = call_timing.now()
        presented = mcp_presentation.present(operation, value, call.detail, **call.selections, arguments=shown_args)
        if call.skip_notes:
            presented = _notes_pointer(presented)
        call_timing.since(call.timing, "shaping_ms", shaping)
        if ok:
            presented = await self._with_hint(call, presented)
            if call.read_token is not None:
                presented = self._revalidated(call, presented)
            if call.for_agent and operation == "tasks_get":
                presented = await self._task_timeline(call, presented)
            elif call.for_agent and operation in TIMELINE_WRITES and isinstance(presented.get("data"), dict):
                presented = await self._write_timeline(call, presented)
            if operation == "actions_record":
                presented = await self._with_stale_check(call, presented)
        status = call.result.status
        if status == "signoff_required" or ok and operation in CARD_AND_LINK_OPERATIONS:
            presented = await self._changed_since(call, presented)
        if status != "error" and call.chat_message is not None:
            presented = await self._show_card(call, presented)
        if status != "error" and call.about_tasks is None:
            presented = await self._name_no_task(call, presented)
        return presented

    async def _with_hint(self, call, presented):
        operation, context, args = call.operation, call.context, call.args
        if operation not in ("tasks_update", "tasks_complete", "attention_add", "todo_add"):
            return presented
        try:
            attention = self.runtime.application.ordubashy_attention
            if operation.startswith("tasks_"):
                advise = attention.task_update_hint
                context, args = _written_task(context, args, call.result)
            else:
                advise = attention.mutation_hint
            hint = await in_worker(advise, context, args, operation)
        except Exception:
            hint = None
        return {**presented, "agent_hint": hint} if hint else presented

    def _revalidated(self, call, presented):
        context = call.context
        binding = {
            "caller_route": self.caller.scope, "identity": self.caller.identity(call.actor),
            "session": self.server.request_context.request.headers.get("mcp-session-id"), "operation": call.name,
            "operation_version": call.descriptor.version, "arguments": call.args, "detail": call.detail,
            "allowed_project_ids": sorted(context.allowed_project_ids),
            "global_capabilities": sorted(context.global_capabilities),
            **{key: getattr(context, key) for key in ("project_id", "review_project_id", "profile_revision", "policy_revision",
                                                      "owner_session_project_id")}}
        if call.operation == "tasks_get" and call.skip_timeline:
            binding["timeline_detail"] = "omit"
        return self.read_revalidation.present(
            requested=call.read_token, binding=binding, canonical=call.result.to_dict(), presented=presented)

    async def _task_timeline(self, call, presented):
        """What rides with an agent's Task read of the timelines: the Project, each parent Task, the Task. A status read
        (``timeline_detail=omit``) carries the Task's own level only and names the levels above that hold something; a
        receipt-only read carries none and only says whether the Task's own level holds something unseen. Agent reads only,
        best effort after the read."""
        data = presented.get("data")
        if not isinstance(data, dict):
            return presented
        # A look that fails must not read as "nothing was left out".
        added = ({"timeline_omitted": "not checked"} if not call.deliver
                 else {"timeline_omitted": {"read_with": TASK_TIMELINE_READ}} if call.skip_timeline else {})
        try:
            delivery = getattr(self.runtime, "timeline_delivery", None)
            task = typed(call.result.to_dict(), "data", dict).get("task")
            if delivery and isinstance(task, dict):
                who = call.actor.principal.id, self._conversation()
                # A not_modified re-read gets text only when a level changed for this conversation.
                unchanged = bool(data.get("not_modified"))
                if not call.deliver:
                    unseen = await in_worker(delivery.unseen, *who, task)
                    added = {"timeline_omitted": TASK_TIMELINE_UNSEEN} if unseen else {}
                elif call.skip_timeline:
                    text, above = await in_worker(delivery.status_read, *who, task, call.context, unchanged)
                    if unchanged:
                        above.pop("unchanged", None)
                    added = {"timeline": text} if text is not None else {}
                    if above:
                        added["timeline_omitted"] = {**above, "read_with": TASK_TIMELINE_READ}
                else:
                    send = delivery.chain_if_changed if unchanged else delivery.chain
                    chain = await in_worker(send, *who, task, call.context)
                    added = {"timeline": chain} if chain is not None else {}
        except Exception:
            logger.exception("Timeline delivery failed for %s", call.request_id)
        return _with_data(presented, **added) if added else presented

    async def _write_timeline(self, call, presented):
        """What the timelines above a write hold that this conversation has not been told, or not as it is now: those of the
        Task a Task write created or changed, or of the Task or Project a card waits on. Nothing new, nothing sent. A receipt
        only says that they were left out."""
        sourced = call.operation == "signoffs_input_create"
        source, task = call.args.get("source"), typed(call.result.to_dict(), "data", dict).get("task")
        has_task = isinstance(task, dict) and isinstance(task.get("id"), str)
        if not call.deliver:
            if sourced:
                named = (isinstance(source, Mapping) and source.get("type") in ("project", "task")
                         and isinstance(source.get("id"), str))
            else:
                named = has_task
            # Not a delivery: the next normal read still carries what changed.
            return _with_data(presented, timeline_omitted={
                "reason": "receipt-only batch",
                "read_with": "tasks_get with timeline_detail=normal; timeline_get reads the affected item, "
                             "including a Project source"}) if named else presented
        delivery, context = getattr(self.runtime, "timeline_delivery", None), call.context
        if not delivery or not (isinstance(source, Mapping) if sourced else has_task):
            return presented
        try:
            who = call.actor.principal.id, self._conversation()
            if sourced:
                chain = await in_worker(delivery.source_chain, *who, source, context)
            else:
                context = _written_task(context, call.args, call.result)[0]
                if not {"project_id", "parent_id", "title"} <= task.keys():
                    task = await in_worker(delivery.task_row, task["id"], task.get("project_id"))
                chain = None if task is None else await in_worker(delivery.chain, *who, dict(task), context, True)
            if chain:
                return _with_data(presented, timeline=chain)
        except Exception:
            logger.exception("Timeline delivery failed for %s", call.request_id)
        return presented

    async def _with_stale_check(self, call, presented):
        try:
            data = presented.get("data")
            action = data.get("action") if isinstance(data, Mapping) else None
            if isinstance(action, Mapping):
                from qorqut.domains.stale_check import action_line
                line = await in_worker(action_line, self.runtime, call.context, action)
                if line:
                    return _with_data(presented, check_stale=line)
        except Exception:
            logger.exception("Stale check failed for %s", call.request_id)
        return presented

    async def _changed_since(self, call, presented):
        """Beside a card that takes an earlier one's place, what was decided on its Tasks since that one was made.

        Optional presentation after the card or its link exists, as ``changed_since`` in the result: it refuses nothing,
        and a failure leaves the result as it was."""
        try:
            result = call.result
            data = result.data if isinstance(result.data, Mapping) else {}
            card = result.signoff or data.get("signoff") or data.get("link")
            card_id = card.get("signoff_id") or card.get("id") if isinstance(card, Mapping) else None
            if not card_id:
                return presented
            from qorqut.domains.stale_check import renewed_card
            found = await in_worker(renewed_card, self.runtime, call.context, card_id)
        except Exception:
            logger.exception("Changes since the earlier card were not read for %s", call.request_id)
            return presented
        if not found:
            return presented
        return {**presented, "data": {**(presented.get("data") or {}), "changed_since": found}}

    async def _show_card(self, call, presented):
        """The result with the call's ``chat_message`` shown in Chat over the card this call raised: ``request_user_input``
        itself is called with that card, and the ``user_input`` it returns is what Chat reads. A card from before the call
        (the same key, or the same request again) had its line then. A line that is not shown is a warning: the call has
        succeeded."""
        result = call.result
        card = result.signoff or (result.data.get("signoff") if isinstance(result.data, Mapping) else None)
        try:
            if not isinstance(card, Mapping) or not card.get("id"):
                missed = "this call raised no card."
            elif await in_worker(self._card_created, card["id"]) < call.called_at or not self._takes_line(card["id"]):
                missed = "this card already existed. If the owner has not seen it, show it with request_user_input."
            else:
                shown = await self._single_result_timed(SHOW_OPERATION, {
                    "message": call.chat_message, "references": [{"type": "signoff", "id": card["id"]}]},
                    call.actor, call.request_id, {})
                if shown["status"] == "ok":
                    # Chat reads JSON, never the YAML of text detail.
                    text = presented.get("response_detail") == "text"
                    return {**presented, **({"response_detail": "compact"} if text else {}),
                            "data": {**(presented.get("data") or {}), "user_input": shown["data"]["user_input"],
                                     "next": shown["data"]["next"]}}
                missed = f"{shown['error']['message']} The card exists; show it with request_user_input."
        except Exception:
            logger.exception("The card's chat line could not be shown: %s", call.request_id)
            missed = "an internal error. The card exists; show it with request_user_input."
        return {**presented, "warnings": [*presented.get("warnings", []), "chat_message was not shown: " + missed]}

    async def _name_no_task(self, call, presented):
        """Say, under the result's own ``no_task`` key, that the card this call raised names no Task, with the open Tasks it
        may be about. Best effort after the call: a failure is logged and the result is returned as it was."""
        result = call.result
        card = (result.signoff if result.status == "signoff_required" else
                result.data.get("signoff") if call.operation == CARD_OPERATION and isinstance(result.data, Mapping) else None)
        if not card:
            return presented

        def line():
            with self.runtime.database.read() as uow:
                current = self.runtime.application.current_context(call.context, uow)
                return self.runtime.application.signoffs.about.unnamed(current, card["id"], call.args, uow)

        try:
            said = await in_worker(line)
        except Exception:
            logger.exception("The Tasks of a card could not be offered: %s", call.request_id)
            return presented
        return {**presented, "data": {**(presented.get("data") or {}), "no_task": said}} if said else presented

    def _takes_line(self, signoff_id):
        """Whether this call is the one that shows the card: of two equal calls made at once, both raised it after they began."""
        if self._lines.setdefault(signoff_id, taken := object()) is not taken:
            return False
        while len(self._lines) > LINES_KEPT:
            self._lines.pop(next(iter(self._lines)))
        return True

    def _card_created(self, signoff_id):
        with self.runtime.database.read() as uow:
            return uow.connection.execute("SELECT created_at FROM signoffs WHERE id=?", (signoff_id,)).fetchone()[0]

    def _shows_cards(self, context):
        if context is None:
            return False
        with self.runtime.application.database.read() as uow:
            return shows_cards(self.runtime.application, context, uow)

    def _asks_owner(self, context, name):
        application, descriptor = self.runtime.application, self.runtime.registry.get(name)
        if context is None or not descriptor.supports_signoff:
            return False
        try:
            with application.database.read() as uow:
                namespace = application.namespace(context, descriptor, {})
                return application.authorize(context, descriptor, (), uow, namespace=namespace).mode == "signoff"
        except (DomainError, KeyError):
            return False

    async def _recoverable(self, value, call, context=None):
        if call.renamed:
            value = {**value, "renamed_arguments": call.renamed}
        if call.operation is not None:
            value = await in_worker(_with_guidance, value, lambda: tool_schema(
                self.runtime.registry, call.name, asks_owner=self._asks_owner(context, call.name),
                shows_cards=self._shows_cards(context)))
        return await validation_hint(value, call.operation, read_instructions=self._instructions)

    async def _authorize_batch(self):
        bound = self._request_actor(authority=False)
        authorization = self.server.request_context.request.headers.get("authorization")

        def authorize():
            self.runtime.require_authority()
            actor = self.caller.authenticate(authorization)
            if self.caller.identity(actor) != self.caller.identity(bound):
                raise DomainError("unauthenticated", "Batch authentication no longer matches the request")
            return self.caller.check_batch(actor)

        return await in_worker(authorize)

    def _request_actor(self, *, authority=True):
        """``authority=False``: the caller checks the authority itself, on its worker thread."""
        if authority:
            self.runtime.require_authority()
        request = self.server.request_context.request
        if request is None or "qorqut.auth" not in request.scope:
            raise DomainError("unauthenticated", "No authenticated transport request is bound")
        return request.scope["qorqut.auth"]

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        try:
            self.origins.validate(request)
            if request.query_params:
                raise DomainError("invalid_request", "MCP does not accept query credentials or identity selectors")

            def admit():
                self.runtime.require_authority()
                return self.caller.authenticate(request.headers.get("authorization"))

            asked = call_timing.now()
            actor = await in_worker(admit)
            scope["qorqut.admission_ms"] = (call_timing.now() - asked) * 1000
            scope["qorqut.auth"] = actor
            credential = actor.credential_id
            scope["user"] = AuthenticatedUser(AccessToken(
                token=credential, client_id=credential, scopes=[self.caller.scope], subject=actor.principal.id,
                claims={"iss": "qorqut"}))
            await self.manager.handle_request(scope, receive, send)
        except DomainError as exc:
            await failure(exc)(scope, receive, send)
        except Exception as exc:
            request_id = new_id()
            logger.exception("MCP transport failed: %s", request_id)
            await failure(exc, request_id)(scope, receive, send)
