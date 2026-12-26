"""The SDK's one stateful HTTP endpoint, with a fresh principal on every request."""

from collections.abc import Mapping
import hashlib
import logging
import re
import threading
from dataclasses import replace
import json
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

from qorqut_operations.application.plans import UUID as ID_SCHEMA
from qorqut_operations.contracts import REASON_LIMIT, DomainError, InvocationOptions, OperationResult, new_id, plain
from qorqut_operations.records import public_ids
from qorqut_operations.application.batches import NAME as BATCH_NAME
from qorqut.agents.diagnostics import DIAGNOSTIC_OPERATIONS
from qorqut.browser.operations import AGENT_BROWSER_MANAGE, BROWSER_OPERATION, WEBSITE_SIGN_IN
from qorqut.composition import public_ids as public_names
from qorqut.domains.timeline_delivery import answering
from qorqut.errors import domain_error_from_agentic
from qorqut.native_chat.references import MAX_MESSAGE_CHARS, InputError, normalize
from qorqut.native_chat.user_input import NAME as SHOW_OPERATION
from qorqut_agentic.behavior.instructions import skill_gate_covers
from qorqut_agentic.behavior.tool_help import text as instruction_text
from .results import failure
from . import batches, call_timing, coordinator_view, lean, mcp_outcomes, mcp_presentation, mcp_reads, mcp_short

logger = logging.getLogger(__name__)

# The Task operations whose result tells the coordinator whether the done Task they name has its Action.
TIMELINE_WRITES = frozenset({"tasks_create", "tasks_update", "signoffs_input_create"})
# The operation whose result tells the coordinator to check the item, and what is below it, for work his Action makes stale.
STALE_CHECK_OPERATION = "actions_record"


OVERSEER_SESSION_OPERATIONS = frozenset({
    'overseer_evidence_list', 'overseer_episode_get', 'overseer_input_request', 'overseer_input_reconcile',
    'overseer_delta_get', 'overseer_application_get', 'overseer_proposals_list',
    'overseer_application_prepare', 'overseer_application_prepare_merge', 'overseer_application_publish',
    'overseer_application_recover', 'overseer_application_record_checks', 'overseer_application_replan',
    'overseer_application_inspect_satisfaction', 'overseer_development_task_create',
    'overseer_development_task_link', 'overseer_development_tasks_reconcile',
})

ATTENTION_SESSION_OPERATIONS = frozenset({'todo_get', 'todo_add', 'todo_remove', 'attention_get', 'attention_add', 'attention_remove',
})


def attention_binding(headers):
    """Parse only the native binding pair provided by the authenticated bridge."""
    sessions = headers.getlist('x-qorqut-native-session')
    generations = headers.getlist('x-qorqut-binding-generation')
    if len(sessions) != 1 or len(generations) != 1:
        raise DomainError('inbox_generation_stale', 'This operation requires one complete native session binding')
    session, generation = sessions[0], generations[0]
    try:
        if str(UUID(session)) != session or not generation.isascii() or not generation.isdecimal():
            raise ValueError
        number = int(generation)
        if str(number) != generation or not 1 <= number < 2**63:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise DomainError('inbox_generation_stale', 'The native session binding is malformed') from None
    return session, number

def conversation_id(headers, meta):
    """The calling conversation, or None when it cannot be told. Never refuses: the bridge's native session when it sends
    exactly one valid id, else the Codex thread of a shared app-server call. A timeline delivery only dedupes by it."""
    sessions = headers.getlist('x-qorqut-native-session')
    values = meta.model_dump() if hasattr(meta, 'model_dump') else meta
    thread = values.get('threadId') if isinstance(values, dict) else None
    for candidate in (sessions[0] if len(sessions) == 1 else None, thread):
        try:
            if isinstance(candidate, str) and str(UUID(candidate)) == candidate:
                return candidate
        except ValueError:
            pass
    return None


OPTION_SCHEMAS = {
    "expected_revision": {"type": "integer", "minimum": 1,
                          "description": instruction_text('mcp-optional-for-task-writes-checked-when-given-required-when')},
    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 200},
    # These name a record, so each accepts the record's public id beside its internal one (translated by ``split_options``
    # when the MCP call names its resolver; the dashboard's own routes pass internal ids).
    "project_id": ID_SCHEMA,
    "review_project_id": ID_SCHEMA,
    "supersedes_signoff_id": ID_SCHEMA,
    "expected_superseded_status_revision": {"type": "integer", "minimum": 1},
    "not_before": {"type": "string", "format": "date-time",
                   "description": "Only to send at a certain time: that time with its offset, for example 2026-12-22T09:00:00-04:00. "
                                  "The owner sees it on the card and may approve before it; the message then goes out at that time."},
}
# Offered on the tools whose call waits for the owner (``tool_schema``), and taken from the call by ``split_reason``.
REASON_SCHEMA = {"type": "string", "minLength": 1, "maxLength": REASON_LIMIT,
                 "description": "For the owner's card: why now, and what it answers. One or two sentences; not part of what is "
                                "carried out."}
# The operation that raises a card itself; every other one raises its card when its call waits for the owner.
CARD_OPERATION = "signoffs_input_create"
# What raises a card or links one to a Task, beside any change held for approval. A send's card is linked by a second call.
CARD_AND_LINK_OPERATIONS = (CARD_OPERATION, "signoffs_source_link")
# Offered with those cards to a caller who may use ``request_user_input``, and taken from the call by ``split_chat_message``.
LINES_KEPT = 1000
CHAT_MESSAGE_SCHEMA = {"type": "string", "minLength": 1, "maxLength": MAX_MESSAGE_CHARS,
                       "description": "Your chat line: the owner sees it in Chat with this call's card under it."}
# Offered on the same calls that raise a card, and taken from the call by ``split_about_tasks``.
ABOUT_TASKS_SCHEMA = {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 300},
                      "description": "The Task ids this call's card is about, or [] for no Task. Nothing waits on them."}
# The options that name a record: which one is a public id and which is an internal id is decided by the resolver.
OPTION_IDS = ("project_id", "review_project_id", "supersedes_signoff_id")


def named_options(options, resolve):
    """The options with a public id replaced by the internal id it names.

    ``resolve`` answers the internal id a public id names, or ``None``; a value it does not know is left exactly as given,
    so a bad value keeps the refusal it gets today."""
    translated = dict(options)
    for key in OPTION_IDS:
        value = translated.get(key)
        if isinstance(value, str):
            internal = resolve(value)
            if internal is not None:
                translated[key] = internal
    return translated


def split_options(arguments, *, domain_fields=(), resolve=None):
    if not isinstance(arguments, dict):
        raise DomainError("validation_error", "Operation arguments must be an object")
    options = {key: value for key, value in arguments.items() if key in OPTION_SCHEMAS and key not in domain_fields}
    if resolve is not None:
        # Before InvocationOptions validates them: what the context selects is always the internal id.
        options = named_options(options, resolve)
    return {key: value for key, value in arguments.items() if key not in options}, InvocationOptions.from_mapping(options)


def split_reason(descriptor, arguments):
    """The arguments without the ``reason`` the caller gives the owner, and that reason ("" when none was given). A read has
    none, and an operation with a ``reason`` argument of its own keeps it: the engine reads it there."""
    if (descriptor.effect_kind == "read" or not isinstance(arguments, dict)
            or "reason" in descriptor.input_schema.get("properties", {})):
        return arguments, None
    return {key: value for key, value in arguments.items() if key != "reason"}, arguments.get("reason") or ""


def split_chat_message(descriptor, arguments):
    """The arguments without the ``chat_message`` shown with the card this call raises, and that text (``None`` when none was
    given). It is no part of the call, so it is checked here: no card is raised for a text Chat would refuse."""
    if (not isinstance(arguments, dict) or "chat_message" not in arguments
            or not (descriptor.supports_signoff or descriptor.name == CARD_OPERATION)
            or "chat_message" in descriptor.input_schema.get("properties", {})):       # the operation's own argument
        return arguments, None
    try:
        message = normalize(arguments["chat_message"])["message"]
    except InputError as error:
        raise DomainError("validation_error", f"chat_message: {error}") from None
    return {key: value for key, value in arguments.items() if key != "chat_message"}, message


def split_about_tasks(descriptor, arguments):
    """The arguments without ``about_tasks``, the Tasks this call's card is about, and that list (``None`` when it was left
    out). The engine checks the ids before a card exists. An operation with such an argument of its own keeps it."""
    if (not isinstance(arguments, dict) or "about_tasks" not in arguments
            or not (descriptor.supports_signoff or descriptor.name == CARD_OPERATION)
            or "about_tasks" in descriptor.input_schema.get("properties", {})):
        return arguments, None
    return {key: value for key, value in arguments.items() if key != "about_tasks"}, arguments["about_tasks"]


def own_project(descriptor):
    """Whether ``project_id`` is this operation's own argument and not the scope option, so it stays in the arguments.

    A project operation that requires ``project_id`` names the Project it works on: its handler receives the value and
    the engine selects that project from it. ``agentic_access`` takes it as routing context, which it checks itself
    against the caller's native access. For every other operation ``project_id`` is the option that selects the scope."""
    return descriptor.name == "agentic_access" or (
        "project" in descriptor.scope_kinds and "project_id" in descriptor.input_schema.get("required", ()))


# Argument names agents commonly guess, per canonical operation: {given name: the operation's real name}. Only exact
# synonyms belong here (the value means the same thing and is passed through unchanged); a guessed name with no
# equivalent stays rejected, and the validation error lists what the operation accepts. Each entry is justified by
# rejected calls in agent transcripts; keep the list short.
ARGUMENT_ALIASES = {
    "tasks_list": {"query": "search"},
    "tasks_comment": {"body": "text", "note": "text"},
    "owner_conversation_send": {"message": "text", "body": "text"},
    "fastmail_messages_search": {"query": "q", "text": "q"},
    "fastmail_reply": {"message_id": "reply_message_id"},
    "tables_rows_list": {"search": "query", "q": "query"},
    "conversation_history_search": {"q": "query", "search": "query"},
}
# Transport fields that are never an operation's own argument, so never a name to rename.
TRANSPORT_ARGUMENTS = frozenset({"response_detail", "tool_names", "sections", "if_read_token", "timeline_detail"})

TASK_TIMELINE_SCHEMA = {
    "type": "string", "enum": ["normal", "omit"], "default": "normal",
    "description": ("For a routine status-only read, omit leaves out the Project's and parent Tasks' timelines only: the "
                    "Task's own entries come when new to you or changed. timeline_omitted names the levels left out and "
                    "which you have not seen; read those before acting. normal (default) sends every level."),
}
# How a status read says to read what it left out, and what a receipt-only read says of a Task it could tell more about.
TASK_TIMELINE_READ = "tasks_get timeline_detail=normal"
TASK_TIMELINE_UNSEEN = "Task timeline changes you have not seen"


def split_task_timeline(name, arguments):
    """A presentation choice only; it never enters or relaxes the Task read's authorization."""
    arguments = dict(arguments)
    if "timeline_detail" not in arguments:
        return arguments, "normal"
    detail = arguments.pop("timeline_detail")
    if name != "tasks_get" or detail not in TASK_TIMELINE_SCHEMA["enum"]:
        raise DomainError("validation_error", "timeline_detail is supported by tasks_get and must be normal or omit")
    return arguments, detail


def rename_arguments(descriptor, arguments):
    """Replace a guessed argument name by the operation's real one, before anything validates, hashes or plans.

    Returns ``(arguments, [{"given", "used"}, ...])``. A name the operation or the transport defines is never renamed,
    and neither is one whose real name was also given (or was given under two guesses): that call is rejected as is."""
    aliases = ARGUMENT_ALIASES.get(descriptor.name)
    if not aliases or not isinstance(arguments, dict):
        return arguments, []
    defined = descriptor.input_schema.get("properties", {})
    renamed, applied = dict(arguments), []
    for given, used in aliases.items():
        if (given not in arguments or used not in defined or given in defined or given in OPTION_SCHEMAS
                or given in TRANSPORT_ARGUMENTS or used in arguments
                or any(other != given and target == used and other in arguments for other, target in aliases.items())):
            continue
        renamed[used] = renamed.pop(given)
        applied.append({"given": given, "used": used})
    return renamed, applied


FIELD_LIMITS = ("type", "enum", "const", "format", "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems")
ENUM_LIMIT = 50


def _field_limits(path, properties):
    """The limits the schema states for one failing path, or for the deepest part of it the schema describes."""
    node, found = {"properties": properties}, {}
    for part in path.split("."):
        if not isinstance(node, dict):
            break
        node = node.get("items") if part.isdigit() else (node.get("properties") or {}).get(part)
        if isinstance(node, dict):
            found = node
    limits = {key: plain(found[key]) for key in FIELD_LIMITS if key in found}
    if isinstance(limits.get("enum"), list) and len(limits["enum"]) > ENUM_LIMIT:
        limits["enum"], limits["enum_truncated"] = limits["enum"][:ENUM_LIMIT], True
    return limits


def accepted_arguments(schema, field_errors):
    """What a tool accepts, small enough to ride on its validation error: every top-level argument name, the required
    ones, and the stated limits of only the fields that failed (or were required and missing)."""
    properties = dict(schema.get("properties") or {})
    branches = [branch for keyword in ("oneOf", "anyOf") for branch in schema.get(keyword, []) if isinstance(branch, dict)]
    for branch in branches:
        properties = {**(branch.get("properties") or {}), **properties}
    summary = {"accepted": sorted(properties), "required": sorted(schema.get("required", []))}
    alternatives = [sorted(branch["required"]) for branch in branches if branch.get("required")]
    if alternatives:
        summary["required_one_of"] = alternatives
    fields = {}
    for path, message in field_errors.items():
        # Missing required names are reported on the object itself ("$"), inside the message.
        names = re.findall(r"'([^']+)' is a required property", str(message)) if path == "$" else [path]
        for name in names:
            limits = _field_limits(name, properties) if name.split(".")[0] in properties else {}
            if limits:
                fields[name] = limits
    if fields:
        summary["fields"] = fields
    return summary


def argument_guidance(value, read_schema):
    """Add what the tool accepts to a rejected call's error (``error.details.arguments``), so the caller can correct
    the call from the error alone. Only schema-level rejections (those with ``field_errors``) are described."""
    error = value.get("error")
    if (value.get("status") != "error" or not isinstance(error, dict) or error.get("code") != "validation_error"
            or not isinstance(error.get("field_errors"), dict)):
        return value
    try:
        summary = accepted_arguments(read_schema(), error["field_errors"])
    except Exception:
        # Guidance is optional; the original validation error is the result.
        return value
    details = error.get("details") if isinstance(error.get("details"), dict) else {}
    return {**value, "error": {**error, "details": {**details, "arguments": summary}}}


def written_task(context, arguments, result):
    """The context and arguments that name the Task a write changed, as stored: a ``task_id`` given alone runs where the
    engine found it (``locate_scope``), in the id's stored case, which the transport's own context does not know."""
    task = result.data.get("task") if isinstance(result.data, Mapping) else None
    if not isinstance(task, Mapping) or not isinstance(task.get("id"), str) or "project_id" not in task:
        return context, arguments
    project_id = task["project_id"]
    return (replace(context, project_id=project_id, review_project_id=project_id),
            {**arguments, "task_id": task["id"]})


def written_outcome(database, arguments):
    """Match the public outcome id against the same stored id the engine used, before naming the receipt."""
    with database.read() as uow:
        found = public_ids.resolve(uow.connection, arguments["outcome_id"])
    return {**arguments, "outcome_id": found[1]} if found is not None else arguments


async def validation_hint(value, operation, *, read_instructions):
    """Tell the caller of a rejected known operation how to recover; never replaces an existing hint."""
    error = value.get("error")
    if (operation is None or "agent_hint" in value or value.get("status") != "error"
            or not isinstance(error, dict) or error.get("code") != "validation_error"):
        return value
    try:
        instructions = await anyio.to_thread.run_sync(read_instructions)
        return {**value, "agent_hint": instructions.render('tool-validation-recovery', VALUE0=json.dumps([operation]))}
    except Exception:
        # Optional guidance cannot replace the original validation error. Its
        # filesystem work also must not block unrelated requests on the loop.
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
    """The tool's input as its caller sees it. ``asks_owner``: this caller's calls wait for the owner's approval, so they say
    why, in the operation's own ``rationale`` or in ``reason``. ``shows_cards``: this caller may use ``request_user_input``, so
    a call that raises a card can show it in Chat."""
    descriptor = registry.get(name)
    schema = plain(descriptor.input_schema)
    if descriptor.transport_only:
        return schema
    options = (OPTION_SCHEMAS if descriptor.effect_kind != "read" else
               {key: OPTION_SCHEMAS[key] for key in ("project_id", "review_project_id")})
    if not getattr(descriptor, "takes_revision", True):
        options = {key: value for key, value in options.items() if key != "expected_revision"}
    if not getattr(descriptor, "sends", False):
        options = {key: value for key, value in options.items() if key != "not_before"}
    schema["properties"] = {**options, **schema.get("properties", {})}
    if descriptor.name in mcp_presentation.COMPACT_OPERATIONS:
        schema["properties"]["response_detail"] = (
            mcp_presentation.CONFIG_DETAIL_SCHEMA if descriptor.name == "agent_config_get"
            else mcp_presentation.SUMMARY_DETAIL_SCHEMA if descriptor.name in mcp_presentation.SUMMARY_OPERATIONS
            else mcp_presentation.DETAIL_SCHEMA)
    if descriptor.name == "agent_config_get":
        schema["properties"]["tool_names"] = mcp_presentation.TOOL_NAMES_SCHEMA
        schema["properties"]["sections"] = mcp_presentation.SECTIONS_SCHEMA
    if descriptor.name in mcp_reads.OPERATIONS:
        schema["properties"]["if_read_token"] = mcp_reads.TOKEN_SCHEMA
    if descriptor.name == "tasks_get":
        schema["properties"]["timeline_detail"] = TASK_TIMELINE_SCHEMA
    required = set(schema.get("required", []))
    if descriptor.effect_kind != "read":
        required.add("idempotency_key")
    if asks_owner:
        if "rationale" in schema["properties"]:
            required.add("rationale")
        else:
            schema["properties"].setdefault("reason", REASON_SCHEMA)
            required.add("reason")
    if asks_owner or descriptor.name == CARD_OPERATION:
        schema["properties"].setdefault("about_tasks", ABOUT_TASKS_SCHEMA)
    if shows_cards and (asks_owner or descriptor.name == CARD_OPERATION):
        schema["properties"].setdefault("chat_message", CHAT_MESSAGE_SCHEMA)
    if descriptor.name == "project_archive":
        # Archive guards the exact project revision before staging its owner approval.
        # Make that requirement visible at discovery rather than asking an agent to guess.
        required.add("expected_revision")
        schema["properties"]["expected_revision"] = {
            **schema["properties"]["expected_revision"],
            "description": "Required: read the revision from project_config_get for the same project_id. "
                           "If it changed, re-read and review the project before proposing again. "
                           "This proposal still requires owner approval.",
        }
    for key, value in descriptor.alias_bindings.get(name, {}).items():
        schema["properties"][key] = {**schema["properties"].get(key, {}), "const": plain(value)}
        required.discard(key)
    schema["required"] = sorted(required)
    # Invocation fields belong to the same top-level object as domain selectors.
    # Strict discriminated branches must accept them too; nested schemas retain
    # their original additionalProperties/selector constraints.
    domain_properties = descriptor.input_schema.get("properties", {})
    transport_properties = {key:value for key,value in schema["properties"].items() if key not in domain_properties}
    for keyword in ("oneOf", "anyOf", "allOf"):
        for branch in schema.get(keyword, []):
            if branch.get("type") == "object" or "properties" in branch:
                branch["properties"] = {**transport_properties, **branch.get("properties", {})}
    return schema


# Only the configured Ordubashy, in person, may relay another speaker's words (``discussion.threads.attribution`` refuses
# anyone else), so the relay parameter is left out of every other caller's tool definitions.
RELAY_PARAMETER = "relay"
# Ordubashy's conversations regularly reach the limit, so its client keeps the handoff tool loaded (Claude Code's own mark):
# filing then needs no request to load it first. Any other agent would carry the description for nothing.
HANDOFF = "compaction_handoff_file"
ALWAYS_LOADED = {"anthropic/alwaysLoad": True}


def without_relay(schema):
    """``schema`` (a ``tool_schema`` result) with the relay parameter taken out, wherever a branch carries it."""
    if RELAY_PARAMETER not in json.dumps(schema):
        return schema
    schema = json.loads(json.dumps(schema))
    for part in (schema, *(branch for keyword in ("oneOf", "anyOf", "allOf") for branch in schema.get(keyword, []))):
        if isinstance(part.get("properties"), dict):
            part["properties"].pop(RELAY_PARAMETER, None)
        if isinstance(part.get("required"), list) and RELAY_PARAMETER in part["required"]:
            part["required"] = [name for name in part["required"] if name != RELAY_PARAMETER]
    return schema


class _Lazy:
    """A membership test over names that are only worked out when a result is actually over the size limit."""

    def __init__(self, names):
        self._read, self._names = names, None

    def __contains__(self, name):
        if self._names is None:
            self._names = frozenset(self._read())
        return name in self._names


def tool_annotations(descriptor):
    return types.ToolAnnotations(readOnlyHint=descriptor.effect_kind == "read",
        destructiveHint=descriptor.effect_kind != "read", idempotentHint=not descriptor.external_read,
        openWorldHint=descriptor.external_read or descriptor.effect_kind == "job")


def option_record(database, value):
    """Which record a project or Signoff option names, when the value is a public id: only six characters are looked
    up, and only a record's name (``record`` is the kind of every record, Projects and Signoffs among them). Anything
    else resolves to nothing and keeps the option's own refusal."""
    if not public_ids.is_public(value):
        return None
    with database.read() as uow:
        found = public_ids.resolve(uow.connection, value)
    return found[1] if found is not None and found[0] == "record" else None


def named_result(database, name, value, request_id):
    """The result with every internal id an agent would read replaced by its public id: the one place a successful
    result is named, so an idempotent replay is named like the execution it replays. An error envelope is left whole
    (its correlation id is not a record), and naming is presentation only: a failure here costs no one their read."""
    if database is None or not isinstance(value, dict) or value.get("status") != "ok":
        return value
    try:
        pairs = mcp_presentation.internal_ids(value, name)
        if not pairs:
            return value
        return mcp_presentation.named(value, public_names.names(database, pairs), name)
    except Exception:
        logger.exception("MCP public ids were not named: %s", request_id)
        return value


def bounded_result(registry, name, value, request_id):
    """The result cut to the size a harness accepts, each cut named in it. Every entry of a batch is bounded by
    itself, so a batch never loses a whole entry's receipt. A failure here must not hide a finished operation."""
    try:
        def narrowing():
            try:
                return tuple(tool_schema(registry, name).get("properties", {}))
            except Exception:
                return ()
        # The input of a one-event inbox read is exact: it is set aside, never measured or cut.
        data = value.get("data")
        exact = {"input": data["input"]} if name == "inbox_list" and isinstance(data, dict) and "input" in data else {}
        if exact:
            value = {**value, "data": {key: item for key, item in data.items() if key not in exact}}
        bounded, notice = mcp_presentation.bound(value, narrowing=_Lazy(narrowing), operation=name)
        if exact:
            bounded = {**bounded, "data": {**bounded["data"], **exact}}
    except Exception:
        logger.exception("MCP result bounding failed: %s", request_id)
        return value
    if notice is not None:
        logger.warning("MCP result cut to fit: operation=%s request=%s full_characters=%s lists=%s texts=%s",
            name, request_id, notice.get("full_characters"),
            [(row["path"], row["returned"], row["of"]) for row in notice.get("lists", [])],
            [(row["path"], row["returned_characters"], row["of_characters"]) for row in notice.get("texts", [])])
    return bounded


def task_notes_pointer(value):
    """Replace an agent Task read's omitted discussion with its count and the conversation read."""
    data = value.get("data")
    task = data.get("task") if isinstance(data, dict) else None
    if value.get("status") != "ok" or not isinstance(task, dict):
        return value
    without_notes = {key: item for key, item in task.items()
                     if key not in {"notes", "note_count", "notes_next_cursor", "notes_hidden",
                                    "notes_omitted", "notes_omitted_read"}}
    without_notes["notes"] = {"count": task.get("note_count", 0), "read_with": "tasks_notes_list",
                              "about": "this Task's conversation, newest page first"}
    return {**value, "data": {**data, "task": without_notes}}


def unsettled_task_outcomes(value):
    """Keep an agent Task read's unsettled outcomes and point to the settled ones."""
    data = value.get("data")
    task = data.get("task") if isinstance(data, dict) else None
    outcomes = task.get("outcomes") if isinstance(task, dict) else None
    if value.get("status") != "ok" or not isinstance(outcomes, list):
        return value
    unsettled = [row for row in outcomes if not isinstance(row, dict) or row.get("state") not in ("satisfied", "waived")]
    count = len(outcomes) - len(unsettled)
    if not count:
        return value
    task = {**task, "outcomes": unsettled, "outcomes_settled": {
        "count": count, "read_with": "tasks_get(task_id, include_settled_outcomes=true)"}}
    return {**value, "data": {**data, "task": task}}


def tool_read(application, context, name, arguments):
    """One read's result exactly as the same call returns it through MCP, with no transport request behind it.

    The arguments are bound and the transport selections split off the way ``call_tool`` splits them (a guessed argument
    name, ``response_detail``, ``tool_names``, ``sections``, and the options that name a record), the application runs the
    read, and the result is presented as ``_single_result`` presents it: compact index rows for a compact operation, then
    public ids, then the size bound. It exists for a caller that reads outside a tool call (``expert_agents/startup.py``)
    and must show the ids and rows the agent's own call shows. What belongs to the request rather than the read — the
    caller's exposure, its authority, a read token — is not checked here."""
    request_id = new_id()
    descriptor = application.registry.get(name)
    canonical_name = descriptor.name
    arguments, _renamed = rename_arguments(descriptor, dict(arguments or {}))
    arguments, detail = mcp_presentation.split_detail(canonical_name, arguments)
    arguments, _timeline_detail = split_task_timeline(canonical_name, arguments)
    arguments, tool_names = mcp_presentation.split_tool_names(canonical_name, arguments, detail)
    arguments, sections = mcp_presentation.split_sections(canonical_name, arguments, detail)
    # A Global-only operation may target a project without selecting its scope; an operation that takes project_id as
    # its own argument keeps that one field (``own_project``).
    domain_fields = (descriptor.input_schema.get("properties", {}) if descriptor.scope_kinds == {"global"}
                     else ("project_id",) if own_project(descriptor) else ())
    args, options = split_options(arguments, domain_fields=domain_fields,
                                  resolve=lambda value: option_record(application.database, value))
    args = application.registry.bind_arguments(canonical_name, args)
    presented = mcp_presentation.present(canonical_name, application.invoke(context, name, args, options).to_dict(),
                                         detail, tool_names=tool_names, sections=sections, arguments=args)
    return bounded_result(application.registry, name,
                          named_result(application.database, name, presented, request_id), request_id)


class RegisteredAgentCaller:
    """Existing registered-agent MCP behavior; other routes install their own caller."""

    scope = "agent"

    def __init__(self, runtime, authentication):
        self.runtime, self.authentication = runtime, authentication

    def authenticate(self, authorization):
        return self.authentication.agent(authorization)

    def identity(self, actor):
        return (actor.principal.id, actor.credential_id, actor.registration_id)

    def inventory(self, actor):
        try:
            config = self.runtime.resolver.resolve_agent_config(actor.principal, include_preparation=False).data
            rows = config["tools"]
            visible = list(rows)
            skills = config.get("skills", ())
            if skills:
                from qorqut_agentic.behavior.instructions import (ALWAYS_SKILLS, FIRST_CONVERSATION_SKILLS,
                                                                  skill_gate_tools)
                from qorqut.native_chat.selection import selected
                with self.runtime.database.read() as uow:
                    session = selected(uow.connection, actor.principal.id)
                    session_runtime = session.runtime if session else None
                    loaded = ()
                    if session_runtime != "codex" and config.get("role", {}).get("id") == "ordubashy":
                        from qorqut.management.identity import configured_ordubashy
                        if configured_ordubashy(uow) == config.get("agent_id"):
                            loaded = (*ALWAYS_SKILLS, *FIRST_CONVERSATION_SKILLS)
                if session_runtime != "codex":
                    covered = tuple((pattern, skill["name"]) for skill in skills
                                    if skill["name"] not in loaded
                                    for pattern in skill_gate_tools(skill.get("read_for")))
                    if covered:
                        visible = [{**row, "skill_gate": covered} for row in visible]
            return visible
        except DomainError:
            # A broken mandatory document must not hide the small repair
            # interface too. This cannot expose ordinary project tools.
            context = self.runtime.agent_context(actor.principal, diagnostic=True)
            rows = []
            with self.runtime.database.read() as uow:
                for name in sorted(DIAGNOSTIC_OPERATIONS):
                    try:
                        descriptor = self.runtime.registry.get(name)
                        self.runtime.application.authorize(context,
                            descriptor.project_policy if context.project_id else descriptor, (), uow)
                        rows.append({'canonical_operation': name, 'exposed_aliases': [], 'available': True})
                    except DomainError:
                        continue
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
        context = self.runtime.agent_context(actor.principal, diagnostic=canonical_name in DIAGNOSTIC_OPERATIONS,
            project_id=options.project_id,
            session_registration_id=actor.registration_id, review_project_id=options.review_project_id)
        if native_binding is not None:
            context = replace(context, inbox_session_id=native_binding[0], inbox_generation=native_binding[1])
        return context

    def attention_binding(self, actor, headers, meta):
        # A process-scoped bridge still supplies the complete, fenced pair.
        # Never use metadata to repair a partial or malformed explicit binding.
        if headers.getlist('x-qorqut-native-session') or headers.getlist('x-qorqut-binding-generation'):
            return attention_binding(headers)
        if headers.getlist('x-qorqut-binding-reason') != ['shared_app_server_without_thread_provenance']:
            return attention_binding(headers)
        # Codex supplies threadId in tools/call _meta, outside model arguments.
        # The shared bridge forwards it unchanged. Match that exact thread to
        # the trusted hook's current owner, not a workspace's latest observation.
        values = meta.model_dump() if hasattr(meta, 'model_dump') else meta
        thread = values.get('threadId') if isinstance(values, dict) else None
        try:
            if not isinstance(thread, str) or str(UUID(thread)) != thread:
                raise ValueError
        except (ValueError, AttributeError):
            raise DomainError('inbox_generation_stale', 'This operation requires the calling Codex thread identity') from None
        with self.runtime.database.read() as uow:
            owner = uow.connection.execute(
                'SELECT consumer_id,binding_json,generation,desired_state FROM native_session_owners WHERE agent_id=?',
                (actor.principal.id,)).fetchone()
        if (owner is None or owner['consumer_id'] != thread or owner['desired_state'] != 'running'):
            raise DomainError('inbox_generation_stale', 'The calling Codex thread is not the selected native session')
        binding = json.loads(owner['binding_json'])
        if (binding.get('registration_id') != actor.registration_id or binding.get('runtime') != 'codex'
                or binding.get('session_id') != thread):
            raise DomainError('inbox_generation_stale', 'The calling Codex registration does not own the native session')
        # Attention.context rechecks this generation in its operation transaction.
        return thread, owner['generation']

    def check_batch(self, actor):
        config = self.runtime.resolver.resolve_agent_config(actor.principal, include_preparation=False)
        if not any(row["canonical_operation"] == BATCH_NAME and row["available"] and row["effective_mode"] == "allow"
                   for row in config.data["tools"]):
            raise DomainError("policy_denied", "Batch execution is not allowed for this agent")
        return actor


class MCPTransport:
    def __init__(self, runtime, authentication, origins, caller=None):
        self.runtime, self.authentication, self.origins = runtime, authentication, origins
        self.caller = caller or RegisteredAgentCaller(runtime, authentication)
        self.read_revalidation = mcp_reads.ReadRevalidation()
        self._lines = {}        # the cards whose chat line is taken, oldest first (``_show_card``)
        self._discovery_lock = threading.Lock()
        self._discovery_sequence = 0
        self._discovery_generation_sequence = 0
        self._discovery_generation = None
        self._discovery_definitions = {}
        self.server = Server("qorqut", version="2.0.0")
        self.manager = StreamableHTTPSessionManager(self.server, json_response=True,
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
            session_idle_timeout=3600, max_request_body_size=2 * 1024 * 1024)

        @self.server.list_tools()
        async def list_tools():
            try:
                actor = self._request_actor(authority=False)
                def discover():
                    self.runtime.require_authority()
                    return self._discover_tools(actor)
                return await anyio.to_thread.run_sync(discover)
            except DomainError as exc:
                raise McpError(types.ErrorData(code=-32000, message=exc.message, data=exc.to_dict())) from exc

        async def answer(name, arguments):
            if name == BATCH_NAME:
                started, checks, calls = call_timing.now(), {}, 0

                async def authorize():
                    with call_timing.phase(checks, "checks_ms"):
                        return await self._authorize_batch()
                try:
                    await authorize()
                    arguments = self.runtime.registry.bind_arguments(name, arguments)
                    batches.validate_entries(arguments, self.runtime.registry)
                    calls = len(arguments["operations"])
                    value = await batches.execute(arguments, invoke=self._single_result, authorize=authorize, registry=self.runtime.registry)
                except DomainError as exc:
                    value = OperationResult.failure(exc, request_id=new_id()).to_dict()
                except Exception:
                    request_id = new_id()
                    logger.exception("MCP batch failed: %s", request_id)
                    value = OperationResult.failure(DomainError("internal_error", "The batch failed; use its correlation ID for diagnosis"), request_id=request_id).to_dict()
                call_timing.batch_finished(name, value.get("request_id"), calls, self._admission_ms(),
                                           checks.get("checks_ms", 0.0), started)
            else:
                value = await self._single_result(name, arguments)
            wire = whole = mcp_presentation.finalize(value)
            receipts_only = name == BATCH_NAME and isinstance(arguments, dict) and arguments.get("result_detail") == "receipts"
            if name == BATCH_NAME:
                wire = mcp_outcomes.batch_index(wire, receipts=receipts_only)
                if receipts_only:
                    wire = mcp_outcomes.batch_receipts(wire)
            else:
                wire = await self._coordinator_view(name, arguments, wire)
            blocks = self._content_blocks(wire)
            structured = None
            if (name == BATCH_NAME and not receipts_only and value["status"] == "error" and "operation_statuses" in wire
                    and len(blocks[0].text) > mcp_outcomes.BATCH_ERROR_BUDGET):
                # The text (not the raw wire object) has already stripped private image data.
                structured = json.loads(blocks[0].text)
                blocks[0].text = mcp_outcomes.compact_error(structured)
            if name == BATCH_NAME:
                blocks[0].text = mcp_outcomes.name_lost_lines(whole, blocks[0].text)
            return types.CallToolResult(content=blocks, structuredContent=structured, isError=value["status"] == "error")

        @self.server.call_tool(validate_input=False)
        async def call_tool(name, arguments):
            # A timeline counts as read only once the answer that goes out holds it: cut to size, kept as receipts or
            # shortened after a batch error, it is sent again by the next read.
            with answering() as waiting:
                result = await answer(name, arguments)
            if waiting:
                await self._record_timelines(waiting, result.content[0].text)
            return result

        # The SDK resolves every called tool in one definition cache shared by all callers of this server and, on a
        # miss, runs the whole tools/list handler inside the tools/call, then replaces the cache with that caller's
        # inventory. Inventories differ per agent and aliases are not always listed, so ordinary calls kept
        # re-running discovery for a definition that is only used for SDK input validation, which is disabled above:
        # every operation validates its own arguments. Dispatch still refuses unexposed and unknown operations.
        async def no_cached_definition(tool_name):
            return None
        self.server._get_cached_tool_definition = no_cached_definition

    def _discover_tools(self, actor):
        # Sequence requests before taking the snapshot so an older reader cannot
        # replace a generation published by a newer concurrent reader.
        with self._discovery_lock:
            self._discovery_sequence += 1
            sequence = self._discovery_sequence
        view = self.runtime.resolver.require_agentic_view()
        with view.read_snapshot():
            inventory = self.caller.inventory(actor)
            instructions = view.tool_instructions()
            registry = self.runtime.registry
            digest = hashlib.sha256(json.dumps(instructions.messages, sort_keys=True,
                separators=(",", ":"), ensure_ascii=False).encode("utf-8")).digest()
            generation = (registry, digest)
            frozen = registry.frozen
            def current_generation():
                return (self._discovery_generation is not None
                    and self._discovery_generation[0] is registry
                    and self._discovery_generation[1] == digest)
            with self._discovery_lock:
                if sequence >= self._discovery_generation_sequence:
                    self._discovery_generation_sequence = sequence
                    if not frozen or not current_generation():
                        self._discovery_generation = generation if frozen else None
                        self._discovery_definitions.clear()
            # None when it cannot be told: the relay parameter stays listed and the forms stay whole.
            coordinator = self._may_relay(actor)
            relays = coordinator is not False
            shows_cards = any(row["available"] and row["canonical_operation"] == SHOW_OPERATION for row in inventory)
            tools = []
            for row in inventory:
                if not row["available"]:
                    continue
                descriptor = registry.get(row["canonical_operation"])
                for name in (row["canonical_operation"], *row["exposed_aliases"]):
                    covering = sorted({skill for pattern, skill in row.get("skill_gate", ())
                                       if skill_gate_covers(pattern, name)})
                    skill = covering[0] if covering else None
                    asks_owner = descriptor.supports_signoff and "signoff" in (
                        row["effective_mode"], *row.get("scope_modes", {}).values())
                    key = (name, skill, coordinator, asks_owner, shows_cards)
                    with self._discovery_lock:
                        definition = (self._discovery_definitions.get(key)
                            if frozen and current_generation() else None)
                    if definition is None:
                        description = instructions.description((descriptor.description or name.replace("_", " "))
                            + mcp_presentation.description(descriptor.name))
                        if skill:
                            description = (f"Read the {skill} skill first in this conversation; "
                                           f"the call is refused until you do. " + description)
                        shown = tool_schema(registry, name, asks_owner=asks_owner, shows_cards=shows_cards)
                        if not relays:
                            shown = without_relay(shown)
                        shown = instructions.metadata(shown)
                        if coordinator:
                            # Its standing instructions state what this leaves out (``agents.context``).
                            description, shown = mcp_short.shortened(description, shown, instructions)
                        definition = types.Tool(name=name,
                            description=description,
                            inputSchema=shown,
                            annotations=tool_annotations(descriptor),
                            _meta=ALWAYS_LOADED if relays and descriptor.name == HANDOFF else None)
                        with self._discovery_lock:
                            if frozen and current_generation():
                                definition = self._discovery_definitions.setdefault(key, definition)
                    tools.append(definition.model_copy(deep=True))
            return tools

    def _may_relay(self, actor) -> bool | None:
        """Whether the caller is the configured Ordubashy in person, the one caller ``attribution`` lets relay and the one
        whose instructions carry the shared field rules; None when that cannot be told."""
        from qorqut_operations.global_agents import is_coordinator
        try:
            with self.runtime.database.read() as uow:
                return bool(is_coordinator(uow.connection, actor.principal.id))
        except Exception:  # noqa: BLE001 - listing the parameter costs tokens only; the call is still checked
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
        """Project private browser image payloads into real MCP content blocks."""
        images = []

        def strip(value):
            if isinstance(value, dict):
                private = value.get("_mcp_images")
                excluded = {"_mcp_images"}
                if isinstance(private, list):
                    images.extend(item for item in private if isinstance(item, dict))
                    # Only browser image results duplicate their bytes in image blocks.
                    # Other tools, including attachment reads, need content_base64.
                    excluded.add("content_base64")
                return {key: strip(item) for key, item in value.items()
                        if key not in excluded}
            if isinstance(value, list):
                return [strip(item) for item in value]
            return value

        text = mcp_presentation.serialize(strip(wire))
        blocks = [types.TextContent(type="text", text=text)]
        for image in images:
            data = image.get("data")
            mime_type = image.get("mime_type")
            if isinstance(data, str) and isinstance(mime_type, str) and mime_type.startswith("image/"):
                blocks.append(types.ImageContent(type="image", data=data, mimeType=mime_type))
        return blocks

    def _option_record(self, value):
        return option_record(self.runtime.database, value)

    async def _single_result(self, name, arguments, actor=None, *, deliver_context=True):
        request_id = new_id()
        timing = call_timing.start(self._admission_ms() if actor is None else 0.0)     # a batch entry had none of its own
        try:
            value = await (self._single_result_timed(name, arguments, actor, request_id, timing)
                           if deliver_context else
                           self._single_result_timed(name, arguments, actor, request_id, timing, deliver_context=False))
            inbox_delivery = None
            if (deliver_context and timing["operation"] == "inbox_list" and isinstance(self.caller, RegisteredAgentCaller)
                    and isinstance(arguments, dict) and "event_id" not in arguments and value.get("status") == "ok"):
                try:
                    from qorqut.inbox.delivery import InboxDelivery
                    request = self.server.request_context
                    conversation = conversation_id(request.request.headers, request.meta)
                    agent = (actor or self._request_actor(authority=False)).principal.id
                    inbox_delivery = InboxDelivery(self.runtime)
                    value = await anyio.to_thread.run_sync(inbox_delivery.page, agent, conversation, value)
                except Exception:
                    inbox_delivery = None
                    logger.exception("Inbox delivery failed for %s", request_id)
            shaping = call_timing.now()
            value = self._public_names(name, value, request_id)
            if (timing["operation"] == BROWSER_OPERATION and isinstance(arguments, dict)
                    and (arguments.get("action") == "command"
                         or (arguments.get("action") == "reconcile" and value.get("status") == "error"))):
                value = mcp_outcomes.browser_command(value)
            if not deliver_context:
                value = mcp_outcomes.receipt_result(value, operation=timing["operation"])
            lean_call = self._lean_call(timing["operation"], arguments, actor)
            if lean_call:
                value = lean.shape(lean_call, value)
            value = mcp_outcomes.whole_line(value, self._bounded(name, value, request_id), card=timing["operation"] != SHOW_OPERATION)
            call_timing.since(timing, "shaping_ms", shaping)
            if inbox_delivery:
                try:
                    await anyio.to_thread.run_sync(inbox_delivery.record, agent, conversation, value)
                except Exception:
                    logger.exception("Inbox delivery record failed for %s", request_id)
            if "browser_outcome" in value:
                value = {"browser_outcome": value["browser_outcome"], **value}
            if deliver_context and isinstance(self.caller, RegisteredAgentCaller) and isinstance(value, dict) and value.get("status") == "ok":
                value = await self._extension_notes(name, timing["operation"], value, actor, request_id)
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
        if not isinstance(self.caller, RegisteredAgentCaller) or operation == "unknown" or not isinstance(arguments, dict):
            return None
        try:
            request = self.server.request_context
            return lean.Call(self.runtime, (actor or self._request_actor(authority=False)).principal.id,
                             conversation_id(request.request.headers, request.meta), operation, arguments)
        except Exception:  # noqa: BLE001 - the answer goes out as it is
            return None

    def _public_names(self, name, value, request_id):
        return named_result(getattr(self.runtime, "database", None), name, value, request_id)

    async def _extension_notes(self, name, operation, value, actor, request_id):
        """The result with the ``after_tool`` notes of the agent's extensions beside it (``extension_hooks``). The result
        itself is never changed, and a failure here leaves it as it was. With no extension in effect for the agent, this
        asks the registry once and returns the result as it is."""
        registry = getattr(self.runtime, "extension_registry", None)
        if registry is None or not registry.found:
            return value  # no extension was found at start: nothing is read
        try:
            actor = actor or self._request_actor(authority=False)
            request = self.server.request_context
            headers, meta = request.request.headers, request.meta
        except (DomainError, LookupError, AttributeError):
            return value
        agent_id = actor.principal.id

        def notes():
            from qorqut import extension_hooks
            entries = extension_hooks.tool_entries(extension_hooks.entries_for(registry, agent_id, "after_tool"),
                                                   (name, operation))
            if not entries:
                return value
            used = None
            if any(entry.if_used or entry.unless_used for entry in entries):
                from qorqut.agents.checkpoints import native_checkpoint
                session = conversation_id(headers, meta)
                native = native_checkpoint(self.runtime, agent_id, session) if session else None
                # This call counts as used in the turn; the activity hook notes it only after the result.
                used = [*native.get("used", ()), operation, name] if native else None
            instructions = self.runtime.resolver.require_agentic_view().runtime_instructions()
            noted, composition = extension_hooks.tool_notes(
                value, entries, used, instructions, budget=mcp_presentation.RESULT_CHARACTER_BUDGET,
                size=lambda result: len(mcp_presentation.serialize(mcp_presentation._unprotected(result))))
            if composition is None:
                return value
            from qorqut.composition.locations import agent_workspace_of
            extension_hooks.write_rest(agent_workspace_of(self.runtime.paths, agent_id), composition)
            try:
                from qorqut_operations.contracts import utc_now
                with self.runtime.database.transaction(operation="mcp.extension_deliveries") as uow:
                    self.runtime.application.ensure_writes_open(uow)
                    extension_hooks.record(uow.connection, agent_id, "after_tool", extension_hooks.deliveries(composition),
                                           at=utc_now(), session_id=conversation_id(headers, meta), request_id=request_id)
            except Exception:
                logger.exception("The delivery of extension notes could not be recorded: %s", request_id)
            return noted

        try:
            return await anyio.to_thread.run_sync(notes)
        except Exception:
            logger.exception("Extension notes failed; the result is returned without them: %s", request_id)
            return value

    def _bounded(self, name, value, request_id):
        return bounded_result(self.runtime.registry, name, value, request_id)

    async def _single_result_timed(self, name, arguments, actor, request_id, timing, *, deliver_context=True):
        detail = "full"
        canonical_name = name
        known_operation = None
        context = None
        renamed = []
        result = None
        effect_dispatched = False
        try:
            # A batch entry arrives with the actor its batch authorization already admitted; a single call binds
            # the request's actor here and passes the per-use authority gate on its worker thread below.
            gate_authority = not actor
            actor = actor or self._request_actor(authority=False)
            descriptor = self.runtime.registry.get(name)
            timing["operation"] = descriptor.name
            if not self.caller.exposes(descriptor):
                raise DomainError("forbidden", "This operation is not exposed to agent MCP")
            from qorqut.overseer.operations import WRITE as OVERSEER_WRITES
            bridge_operation = descriptor.transport_only and descriptor.name in OVERSEER_WRITES
            if descriptor.transport_only and not bridge_operation:
                raise DomainError("validation_error", "Nested transport operations are not supported")
            canonical_name = descriptor.name
            self.caller.check_operation(canonical_name)
            known_operation = canonical_name
            # Guessed argument names become the real ones here, before any validation: request hashing, idempotency
            # receipts and prepared plans below only ever see the operation's own names.
            arguments, renamed = rename_arguments(descriptor, arguments)
            arguments, detail = mcp_presentation.split_detail(canonical_name, arguments)
            arguments, timeline_detail = split_task_timeline(canonical_name, arguments)
            arguments, tool_names = mcp_presentation.split_tool_names(canonical_name, arguments, detail)
            arguments, sections = mcp_presentation.split_sections(canonical_name, arguments, detail)
            arguments, read_token = mcp_reads.split(canonical_name, arguments, detail)
            # A Global-only operation may target a project without selecting its
            # scope (for example project_archive). Preserve its declared inputs.
            # An operation that takes project_id as its own argument keeps that
            # one field; ordinary project selectors, including agent_config_get,
            # still route.
            domain_fields = (descriptor.input_schema.get("properties", {}) if descriptor.scope_kinds == {"global"}
                             else ("project_id",) if own_project(descriptor) else ())
            arguments, reason = split_reason(descriptor, arguments)
            arguments, chat_message = split_chat_message(descriptor, arguments)
            arguments, about_tasks = split_about_tasks(descriptor, arguments)
            called_at = self.runtime.application.signoffs.clock() if chat_message is not None else None
            args, options = split_options(arguments, domain_fields=domain_fields, resolve=self._option_record)
            options = replace(options, reason=reason, about_tasks=about_tasks)
            with call_timing.phase(timing, "checks_ms"):
                self.caller.validate_options(actor, canonical_name, options)
                self.caller.validate_arguments(actor, canonical_name, args)
            notes_limit = args.get("notes_limit")
            omit_task_notes = (canonical_name == "tasks_get" and isinstance(self.caller, RegisteredAgentCaller)
                               and ("notes_limit" not in args or (type(notes_limit) is int and notes_limit == 0)))
            read_args = {**args, "notes_limit": 0} if omit_task_notes else args
            requires_binding = (isinstance(self.caller, RegisteredAgentCaller)
                                and canonical_name in (ATTENTION_SESSION_OPERATIONS | OVERSEER_SESSION_OPERATIONS))
            request_context = self.server.request_context if requires_binding else None
            if canonical_name == "agent_config_get" and detail in {"compact", "summary", "context"}:
                # These projections never return the live briefing. Prevent its
                # potentially expensive domain reads from delaying the mandatory
                # context that the caller explicitly requested.
                options = replace(options, omit_work_briefing=True)
            def invoke():
                nonlocal context, effect_dispatched
                # The per-use authority gate reads the database; it runs here, on the worker thread that is about
                # to use that authority, instead of blocking the event loop that serves every other request.
                if gate_authority:
                    with call_timing.phase(timing, "checks_ms"):
                        self.runtime.require_authority()
                with call_timing.phase(timing, "configuration_ms"):
                    binding = (self.caller.attention_binding(actor, request_context.request.headers, request_context.meta)
                               if requires_binding else None)
                    if binding is not None:
                        context = self.caller.invocation_context(actor, canonical_name=canonical_name, options=options,
                                                                 native_binding=binding)
                    else:
                        context = self.caller.invocation_context(actor, canonical_name=canonical_name, options=options)
                # Bind application observation to this transport call's
                # correlation ID after trusted context resolution.
                context = replace(context, request_id=request_id)
                with call_timing.phase(timing, "execution_ms"):
                    if bridge_operation:
                        from qorqut_agentic.errors import AgenticError
                        self.runtime.registry.bind_arguments(canonical_name, args)
                        with self.runtime.database.read() as uow:
                            current = self.runtime.application.current_context(context, uow)
                            self.runtime.application.authorize(current, descriptor, (), uow, namespace='global')
                        try:
                            effect_dispatched = True
                            value = self.runtime.overseer.mutate(canonical_name, context, args)
                        except AgenticError as error:
                            raise domain_error_from_agentic(error) from error
                        return OperationResult.ok(value, request_id=request_id)
                    if canonical_name == WEBSITE_SIGN_IN:
                        self.runtime.registry.bind_arguments(canonical_name, args)
                        namespace = self.runtime.application.namespace(context, descriptor, args)
                        with self.runtime.database.read() as uow:
                            self.runtime.application.authorize(context, descriptor, (), uow, namespace=namespace, arguments=args)
                        from qorqut.browser import sign_in
                        effect_dispatched = args["action"] != "status"
                        return OperationResult.ok(sign_in.agent_call(self.runtime, actor.principal.id, args), request_id=request_id)
                    if canonical_name == AGENT_BROWSER_MANAGE:
                        self.runtime.registry.bind_arguments(canonical_name, args)
                        namespace = self.runtime.application.namespace(context, descriptor, args)
                        with self.runtime.database.read() as uow:
                            self.runtime.application.authorize(context, descriptor, (), uow, namespace=namespace, arguments=args)
                        # The manager rechecks who is calling under the browser's lock; host effects run here, outside
                        # every database transaction, under the instance's writer admission.
                        from qorqut.browser import setup as browser_setup
                        effect_dispatched = args["action"] != "status"
                        value = browser_setup.agent_manage(self.runtime, actor.principal.id, args, options.idempotency_key)
                        return OperationResult.ok(value, request_id=request_id)
                    if canonical_name == BROWSER_OPERATION:
                        self.runtime.registry.bind_arguments(canonical_name, args)
                        namespace = self.runtime.application.namespace(context, descriptor, args)
                        with self.runtime.database.read() as uow:
                            self.runtime.application.authorize(context, descriptor, (), uow,
                                namespace=namespace, arguments=args)
                        # Projects have no browsers: a call's project context never selects one.
                        body = dict(args)
                        body["idempotency_key"] = options.idempotency_key
                        effect_dispatched = body["action"] not in {"list", "status", "artifact"}
                        value = self.runtime.browser_access.tool(actor, body["action"], body)
                        return OperationResult.ok(value, request_id=request_id)
                    effect_dispatched = descriptor.effect_kind != "read"
                    return self.runtime.application.invoke(context, name, read_args, options)
            result = await call_timing.in_worker(timing, invoke)
            presentation_args = args
            if (canonical_name == "tasks_outcome_report" and result.status == "ok" and detail != "full"
                    and not public_ids.is_internal(args.get("outcome_id"))):
                # An optional lookup cannot turn an already committed report into a failed write.
                try:
                    presentation_args = await anyio.to_thread.run_sync(written_outcome, self.runtime.database, args)
                except Exception:
                    logger.exception("Outcome receipt lookup failed for %s", request_id)
            presentation_value = result.to_dict()
            if (canonical_name == "tasks_get" and isinstance(self.caller, RegisteredAgentCaller)
                    and args.get("include_settled_outcomes") is not True):
                presentation_value = unsettled_task_outcomes(presentation_value)
            shaping = call_timing.now()
            presented = mcp_presentation.present(canonical_name, presentation_value, detail,
                tool_names=tool_names, sections=sections, arguments=presentation_args)
            if omit_task_notes:
                presented = task_notes_pointer(presented)
            call_timing.since(timing, "shaping_ms", shaping)
            if canonical_name in {"tasks_update", "tasks_complete", "attention_add", "todo_add"} and result.status == "ok":
                # Guidance is optional presentation after commit, outside the
                # database writer. A failed read cannot undo a saved operation.
                try:
                    attention = self.runtime.application.ordubashy_attention
                    hint_context, hint_args = context, args
                    if canonical_name in {"tasks_update", "tasks_complete"}:
                        advisory = attention.task_update_hint
                        hint_context, hint_args = written_task(context, args, result)
                    else:
                        advisory = attention.mutation_hint
                    hint = await anyio.to_thread.run_sync(advisory, hint_context, hint_args, canonical_name)
                except Exception:
                    hint = None
                if hint:
                    presented = {**presented, "agent_hint": hint}
            if read_token is not None and result.status == "ok":
                # Authentication, argument binding, scope and policy checks, and
                # the domain read have ALL completed before token comparison.
                binding = {"caller_route": self.caller.scope, "identity": self.caller.identity(actor),
                    "session": self.server.request_context.request.headers.get("mcp-session-id"),
                    "operation": name, "operation_version": descriptor.version, "arguments": args,
                    "detail": detail, "project_id": context.project_id,
                    "review_project_id": context.review_project_id,
                    "allowed_project_ids": sorted(context.allowed_project_ids),
                    "global_capabilities": sorted(context.global_capabilities),
                    "profile_revision": context.profile_revision, "policy_revision": context.policy_revision,
                    "owner_session_project_id": context.owner_session_project_id}
                if canonical_name == "tasks_get" and (timeline_detail == "omit" or not deliver_context):
                    binding["timeline_detail"] = "omit"
                presented = self.read_revalidation.present(requested=read_token, binding=binding,
                    canonical=result.to_dict(), presented=presented)
            if canonical_name == "tasks_get" and result.status == "ok" and isinstance(self.caller, RegisteredAgentCaller):
                presented = await self._task_timeline(presented, result, timeline_detail, deliver_context, actor, context,
                                                      request_id)
            if canonical_name in TIMELINE_WRITES and result.status == "ok" and isinstance(self.caller, RegisteredAgentCaller):
                if deliver_context:
                    presented = await self._write_timeline(presented, canonical_name, args, context, result, actor, request_id)
                else:
                    presented = self._omit_write_timeline(presented, canonical_name, args, result)
            if canonical_name == STALE_CHECK_OPERATION and result.status == "ok":
                presented = await self._stale_check_hint(presented, context, request_id)
            if result.status == "signoff_required" or canonical_name in CARD_AND_LINK_OPERATIONS and result.status == "ok":
                presented = await self._changed_since(presented, result, context, request_id)
            if chat_message is not None and result.status != "error":
                presented = await self._show_card(presented, result, chat_message, called_at, actor, request_id)
            if about_tasks is None and result.status != "error":
                presented = await self._name_no_task(presented, canonical_name, args, context, result, request_id)
            return await self._recoverable(presented, known_operation, name, renamed, context)
        except DomainError as exc:
            if result is None:
                refusal = OperationResult.failure(exc, request_id=request_id)
                return await self._recoverable(refusal.to_dict(), known_operation, name, renamed)
            logger.exception("MCP could not present a returned result: %s", request_id)
        except Exception:
            logger.exception("MCP operation or result presentation failed: %s", request_id)
        if isinstance(result, OperationResult):
            # Full detail is already available to this caller. Rebuild from the frozen, authorized result rather
            # than show a partially rendered receipt or ask the caller to repeat an operation that already returned.
            try:
                original = result.to_dict()
                if result.status != "error":
                    original["warnings"] = [*original.get("warnings", []),
                        "Could not format the receipt; the original result is shown."]
                return original
            except Exception:
                logger.exception("MCP original result could not be formatted: %s", request_id)
        failure = (mcp_outcomes.uncertain_effect() if effect_dispatched else
                   DomainError("internal_error", "The operation failed; use its correlation ID for diagnosis"))
        return OperationResult.failure(failure, request_id=request_id).to_dict()

    async def _task_timeline(self, presented, result, detail, deliver_context, actor, context, request_id):
        """What rides with an agent's Task read of the timelines: the Project, each parent Task, the Task. A status read
        (``timeline_detail=omit``) carries the Task's own level only and names the levels above that hold something; a
        receipt-only read carries none and only says whether the Task's own level holds something unseen. Agent reads only,
        best effort after the read; the dashboard's and internal reads of a Task stay as they are."""
        data = presented.get("data")
        if not isinstance(data, dict):
            return presented
        # A look that fails must not read as "nothing was left out".
        added = ({"timeline_omitted": "not checked"} if not deliver_context
                 else {"timeline_omitted": {"read_with": TASK_TIMELINE_READ}} if detail == "omit" else {})
        try:
            delivery = getattr(self.runtime, "timeline_delivery", None)
            task = (result.to_dict().get("data") or {}).get("task")
            if delivery and isinstance(task, dict):
                request = self.server.request_context
                who = actor.principal.id, conversation_id(request.request.headers, request.meta)
                # A not_modified re-read gets text only when a level changed for this conversation.
                unchanged = bool(data.get("not_modified"))
                if not deliver_context:
                    unseen = await anyio.to_thread.run_sync(delivery.unseen, *who, task)
                    added = {"timeline_omitted": TASK_TIMELINE_UNSEEN} if unseen else {}
                elif detail == "omit":
                    text, above = await anyio.to_thread.run_sync(delivery.status_read, *who, task, context, unchanged)
                    if unchanged:
                        above.pop("unchanged", None)
                    added = {"timeline": text} if text is not None else {}
                    if above:
                        added["timeline_omitted"] = {**above, "read_with": TASK_TIMELINE_READ}
                else:
                    send = delivery.chain_if_changed if unchanged else delivery.chain
                    chain = await anyio.to_thread.run_sync(send, *who, task, context)
                    added = {"timeline": chain} if chain is not None else {}
        except Exception:
            logger.exception("Timeline delivery failed for %s", request_id)
        return {**presented, "data": {**data, **added}} if added else presented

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
            await anyio.to_thread.run_sync(record)
        except Exception:
            logger.exception("Timeline delivery record failed")

    @staticmethod
    def _omit_write_timeline(presented, name, args, result):
        """Mark omitted timeline delivery for receipts without fetching records or recording deliveries."""
        if not isinstance(presented.get("data"), dict):
            return presented
        if name == "signoffs_input_create":
            source = args.get("source")
            if (not isinstance(source, Mapping) or source.get("type") not in {"project", "task"}
                    or not isinstance(source.get("id"), str)):
                return presented
        else:
            task = result.data.get("task") if isinstance(result.data, Mapping) else None
            if not isinstance(task, Mapping) or not isinstance(task.get("id"), str):
                return presented
        return {**presented, "data": {**presented["data"], "timeline_omitted": {
            "reason": "receipt-only batch",
            "read_with": "tasks_get with timeline_detail=normal; timeline_get reads the affected item, including a Project source"}}}

    async def _write_timeline(self, presented, name, args, context, result, actor, request_id):
        """What the timelines above a write hold that this conversation has not been told, or not as it is now: those of the
        Task a Task write created or changed, or of the Task or Project a card waits on. Nothing new, nothing sent. Agent
        callers only, and best effort after commit: a failure is logged and the result is returned as it was."""
        try:
            delivery = getattr(self.runtime, "timeline_delivery", None)
            if not delivery or not isinstance(presented.get("data"), dict):
                return presented
            conversation = conversation_id(self.server.request_context.request.headers, self.server.request_context.meta)
            agent = actor.principal.id
            if name == "signoffs_input_create":
                source = args.get("source")
                if not isinstance(source, Mapping):
                    return presented
                chain = await anyio.to_thread.run_sync(delivery.source_chain, agent, conversation, source, context)
            else:
                task = result.data.get("task") if isinstance(result.data, Mapping) else None
                if not isinstance(task, Mapping) or not isinstance(task.get("id"), str):
                    return presented
                if not {"project_id", "parent_id", "title"} <= task.keys():
                    task = await anyio.to_thread.run_sync(delivery.task_row, task["id"], task.get("project_id"))
                    if task is None:
                        return presented
                context = written_task(context, args, result)[0]
                chain = await anyio.to_thread.run_sync(delivery.chain, agent, conversation, dict(task), context, True)
            if chain:
                presented = {**presented, "data": {**presented["data"], "timeline": chain}}
        except Exception:
            logger.exception("Timeline delivery failed for %s", request_id)
        return presented

    async def _stale_check_hint(self, presented, context, request_id):
        """Name for the coordinator, after his own Action, the open work below the item he recorded on, when there is any.

        Optional presentation after the call's own work, like the hints above: the item is the Action's Task, else its
        Project, else Global, the lookup is a query or two off the event loop, and a failure leaves the result as it
        was. The line is the result's own ``check_stale`` key, beside the Action it was recorded on."""
        try:
            data = presented.get("data")
            action = data.get("action") if isinstance(data, Mapping) else None
            if not isinstance(action, Mapping):
                return presented
            from qorqut.domains.stale_check import action_line
            line = await anyio.to_thread.run_sync(action_line, self.runtime, context, action)
        except Exception:
            logger.exception("Stale check failed for %s", request_id)
            return presented
        if not line:
            return presented
        return {**presented, "data": {**data, "check_stale": line}}

    async def _changed_since(self, presented, result, context, request_id):
        """Beside a card that takes an earlier one's place, what was decided on its Tasks since that one was made.

        Optional presentation after the card or its link exists, as ``changed_since`` in the result: it refuses nothing,
        and a failure leaves the result as it was."""
        try:
            data = result.data if isinstance(result.data, Mapping) else {}
            card = result.signoff or data.get("signoff") or data.get("link")
            card_id = card.get("signoff_id") or card.get("id") if isinstance(card, Mapping) else None
            if not card_id:
                return presented
            from qorqut.domains.stale_check import renewed_card
            found = await anyio.to_thread.run_sync(renewed_card, self.runtime, context, card_id)
        except Exception:
            logger.exception("Changes since the earlier card were not read for %s", request_id)
            return presented
        if not found:
            return presented
        return {**presented, "data": {**(presented.get("data") or {}), "changed_since": found}}

    async def _show_card(self, presented, result, message, called_at, actor, request_id):
        """The result with ``message`` shown in Chat over the card this call raised: ``request_user_input`` itself is called
        with that card, and the ``user_input`` it returns is what Chat reads. A card from before the call (the same key, or
        the same request again) had its line then. A line that is not shown is a warning: the call has succeeded."""
        card = result.signoff or (result.data.get("signoff") if isinstance(result.data, Mapping) else None)
        try:
            if not isinstance(card, Mapping) or not card.get("id"):
                missed = "this call raised no card."
            elif await anyio.to_thread.run_sync(self._card_created, card["id"]) < called_at or not self._takes_line(card["id"]):
                missed = "this card already existed. If the owner has not seen it, show it with request_user_input."
            else:
                shown = await self._single_result_timed(SHOW_OPERATION, {
                    "message": message, "references": [{"type": "signoff", "id": card["id"]}]}, actor, request_id, {})
                if shown["status"] == "ok":
                    # Chat reads JSON, never the YAML of text detail.
                    return {**presented, **({"response_detail": "compact"} if presented.get("response_detail") == "text" else {}),
                            "data": {**(presented.get("data") or {}), "user_input": shown["data"]["user_input"],
                                     "next": shown["data"]["next"]}}
                missed = f"{shown['error']['message']} The card exists; show it with request_user_input."
        except Exception:
            logger.exception("The card's chat line could not be shown: %s", request_id)
            missed = "an internal error. The card exists; show it with request_user_input."
        return {**presented, "warnings": [*presented.get("warnings", []), "chat_message was not shown: " + missed]}

    async def _name_no_task(self, presented, name, args, context, result, request_id):
        """Say, under the result's own ``no_task`` key, that the card this call raised names no Task, with the open Tasks it
        may be about. Best effort after the call: a failure is logged and the result is returned as it was."""
        card = (result.signoff if result.status == "signoff_required" else
                result.data.get("signoff") if name == CARD_OPERATION and isinstance(result.data, Mapping) else None)
        if not card:
            return presented

        def line():
            with self.runtime.database.read() as uow:
                current = self.runtime.application.current_context(context, uow)
                return self.runtime.application.signoffs.about.unnamed(current, card["id"], args, uow)
        try:
            said = await anyio.to_thread.run_sync(line)
        except Exception:
            logger.exception("The Tasks of a card could not be offered: %s", request_id)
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
        """Whether this caller's calls of the tool wait for the owner's approval, as its tool list says."""
        application, descriptor = self.runtime.application, self.runtime.registry.get(name)
        if context is None or not descriptor.supports_signoff:
            return False
        try:
            with application.database.read() as uow:
                return application.authorize(context, descriptor, (), uow,
                                             namespace=application.namespace(context, descriptor, {})).mode == "signoff"
        except (DomainError, KeyError):
            return False

    async def _recoverable(self, value, operation, name, renamed, context=None):
        """The result as the caller needs it to correct or learn from this call: which guessed argument names were
        accepted as which real ones, and, for rejected arguments, what the called tool accepts plus the recovery hint."""
        if renamed:
            value = {**value, "renamed_arguments": renamed}
        if operation is not None:
            # ``name`` is the tool as it was called, so an alias is described with its own fixed bindings.
            value = await anyio.to_thread.run_sync(argument_guidance, value, lambda: tool_schema(
                self.runtime.registry, name, asks_owner=self._asks_owner(context, name),
                shows_cards=self._shows_cards(context)))
        return await validation_hint(value, operation,
            read_instructions=lambda: self.runtime.resolver.require_agentic_view().runtime_instructions())

    async def _authorize_batch(self):
        bound = self._request_actor(authority=False)
        authorization = self.server.request_context.request.headers.get("authorization")
        def authorize():
            self.runtime.require_authority()
            actor = self.caller.authenticate(authorization)
            if self.caller.identity(actor) != self.caller.identity(bound):
                raise DomainError("unauthenticated", "Batch authentication no longer matches the request")
            return self.caller.check_batch(actor)
        return await anyio.to_thread.run_sync(authorize)

    def _request_actor(self, *, authority=True):
        """The request's authenticated actor. ``authority=False`` is for a caller that performs the same per-use
        authority check itself on the worker thread it is about to hand the actor to."""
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
            authorization = request.headers.get("authorization")
            def admit():
                self.runtime.require_authority()
                return self.caller.authenticate(authorization)
            asked = call_timing.now()
            actor = await anyio.to_thread.run_sync(admit)
            scope["qorqut.admission_ms"] = (call_timing.now() - asked) * 1000
            scope["qorqut.auth"] = actor
            transport_identity = actor.credential_id
            scope["user"] = AuthenticatedUser(AccessToken(token=transport_identity, client_id=transport_identity,
                scopes=[self.caller.scope], subject=actor.principal.id, claims={"iss": "qorqut"}))
            await self.manager.handle_request(scope, receive, send)
        except DomainError as exc:
            await failure(exc, new_id())(scope, receive, send)
        except Exception:
            request_id = new_id()
            logger.exception("MCP transport failed: %s", request_id)
            await failure(DomainError("internal_error", "The request failed; use its correlation ID for diagnosis"), request_id)(scope, receive, send)
