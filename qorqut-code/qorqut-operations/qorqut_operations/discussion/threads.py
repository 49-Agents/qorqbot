"""The messages of an item's discussion. An operation authorizes its caller for the item before it reads or writes here.

A message names who wrote it (``recorder_id``) and whose words it holds (``author_id``). They differ only in a relay, by which the
coordinator reports what the owner or another agent said; that gives the recorder no authority. A message is for the owner to read
or a working note, which follows from what is stored (``FOR_OWNER_SQL``, ``_audience``)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import re

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations import owner_text
from qorqut_operations.application.plans import IDENTITY, PAGE, page, page_position, schema
from qorqut_operations.contracts import DomainError, new_id, utc_now
from qorqut_operations.conversations import author, normalize_summary
from qorqut_operations.global_agents import global_profile, is_coordinator
from qorqut_operations.project_lifecycle import installation_owner_of
from .follows import OF_ITEM, ThreadItem

BODY = {"type": "string", "minLength": 1, "maxLength": 20000}
OWNER_RELAYS = ("explicit_owner_statement", "owner_intent")
RELAY_KINDS = (*OWNER_RELAYS, "agent_report")
RELAY_SOURCES = ("claude", "codex", "owner_conversation", "thread", "agent_message")
RELAY_TEXT_LIMIT = 20000
OWNER_POST_LIMIT = 600
# One flat shape for all kinds; ``attribution`` checks what each needs and stores it in an older form (``owner_id`` with
# ``statement_text`` or ``agent_id`` with ``report_text``, and ``source``).
RELAY = {**schema({"kind": {"enum": [*RELAY_KINDS]}, "text": {"type": "string"}, "agent_id": {"type": "string"},
                   "from": {"enum": [*RELAY_SOURCES]}, "message_id": {"type": "string"}}, ("kind", "text")),
         "description": instruction_text("threads-optional-attribution-of-a-relayed-statement-the-registered")}
FOR_OWNER = {"type": "boolean", "description": (
    "true: this note is for the owner to read: a result, a question, a blocker the owner can remove, or a reply to the "
    f"owner. At most {OWNER_POST_LIMIT} characters, in plain words, with no record identifiers, short IDs, commits or "
    "revision numbers; link records with note_refs and put detail in a linked file. false or omitted: a working note for "
    "the agents, hidden from the owner by default. A note written straight after the owner's own message, and the result "
    "of tasks_complete, are shown to the owner without it when they read that way; otherwise they stay working notes.")}
AUDIENCE = {"enum": ["owner", "all"], "description": (
    "owner: only what is for the owner (the owner's messages, owner relays and notes posted for the owner); the result "
    "also says how many working notes were left out. all (default): every note.")}
# Never NULL, so that its negation holds for every other row.
FOR_OWNER_SQL = ("(kind='comment' AND (coalesce(json_extract(attribution_json,'$.audience'),'')='owner' "
                 f"OR coalesce(json_extract(attribution_json,'$.kind'),'') IN {OWNER_RELAYS} "
                 "OR EXISTS (SELECT 1 FROM principals p WHERE p.id=thread_messages.author_id AND p.kind='human')))")
_ABSENT = re.compile(r"'([^']+)' is a required property")
_UNEXPECTED = re.compile(r"Additional properties are not allowed \('([^']+)' was unexpected\)")


def _invalid(message):
    return DomainError("validation_error", message)


def relay_refusal(arguments, field_errors):
    relay = arguments.get("relay") if isinstance(arguments, Mapping) else None
    errors = [(path, message) for path, message in field_errors.items() if path == "relay" or path.startswith("relay.")]
    if not isinstance(relay, Mapping) or not errors:
        return None
    kind = relay.get("kind") if relay.get("kind") in RELAY_KINDS else None
    choices, missing, wrong = f"{', '.join(OWNER_RELAYS)} or agent_report", [], []
    for path, message in errors:
        absent, unexpected = _ABSENT.findall(message), _UNEXPECTED.findall(message)
        missing += [f"relay.{name} is required" + (f" ({choices})" if name == "kind" else "") for name in absent]
        wrong += [f"relay.{name} is not a relay field" for name in unexpected]
        if path == "relay.kind":
            wrong.append(f"relay.kind is not one of {choices}")
        elif not absent and not unexpected:
            wrong.append(f"{path} {message}")
    if missing and kind:
        missing[-1] += f" for an {kind} relay"
    example = {"kind": kind or RELAY_KINDS[0], "text": "what the owner said"}
    if kind == "agent_report":
        example |= {"text": "what the agent reported", "agent_id": "the reporting agent's id"}
    return "; ".join(missing + wrong) + ": " + json.dumps({"relay": example}, ensure_ascii=False)


@dataclass(frozen=True)
class DiscussionReferences:
    types: tuple[str, ...]
    resolve: Callable  # (ctx, refs, uow, builder=None, *, strict=False), with the caller's own authority
    message: Callable  # (ctx, uow) -> ``resolve_refs`` for ``message_view``

    @property
    def schema(self) -> dict:
        return {"type": "array", "maxItems": 10,
                "items": schema({"type": {"enum": list(self.types)}, "id": IDENTITY}, ("type", "id"))}


def relay_text(relay: Mapping) -> str:
    """The relayed words, also of a relay in the older form that a stored plan may hold."""
    words = relay.get("text")
    if words is None:
        words = relay.get("report_text" if relay.get("kind") == "agent_report" else "statement_text")
    return words if isinstance(words, str) else ""


def _relay_source(relay: Mapping) -> dict:
    older = "source" in relay
    source = dict(relay["source"] or {}) if older else {"provider": relay.get("from"), "message_id": relay.get("message_id")}
    source = {name: value for name, value in source.items() if value}
    if not older:
        if source.get("provider", RELAY_SOURCES[0]) not in RELAY_SOURCES:
            raise _invalid("A relay's from must be one of " + ", ".join(RELAY_SOURCES))
        message_id = source.get("message_id", "")
        if not isinstance(message_id, str) or len(message_id) > 200:
            raise _invalid("A relay's message_id must be text of at most 200 characters")
    return source


def attribution(ctx, uow, relay: Mapping | None) -> tuple[str, dict]:
    """Whose words a comment by the caller holds, and what to store about that."""
    if relay is None:
        return ctx.principal_id, {"kind": "self"}
    if ctx.principal_kind != "agent" or not is_coordinator(uow.connection, ctx.principal_id):
        raise DomainError("forbidden", "Only the registered coordinator may relay a statement")
    kind, words = relay.get("kind"), relay_text(relay)
    if not words.strip() or len(words) > RELAY_TEXT_LIMIT:
        raise _invalid(f"A relay's text must be 1 to {RELAY_TEXT_LIMIT:,} characters")
    if kind in OWNER_RELAYS:
        speaker = installation_owner_of(uow.connection)
        if not speaker:
            raise _invalid("The installation has no registered owner to relay")
        if relay.get("owner_id") not in (None, speaker):
            raise _invalid("An owner relay must name the registered installation owner")
        stored = {"kind": kind, "owner_id": speaker, "statement_text": words}
    elif kind == "agent_report":
        speaker = relay.get("agent_id")
        if not isinstance(speaker, str) or not speaker:
            raise _invalid("An agent_report relay needs agent_id: the agent whose report it is")
        if speaker == ctx.principal_id or global_profile(uow.connection, speaker) is None:
            raise _invalid("An agent report must name another current global agent")
        stored = {"kind": kind, "agent_id": speaker, "report_text": words}
    else:
        raise _invalid("Unknown relay kind")
    if source := _relay_source(relay):
        stored["source"] = source
    return speaker, stored


def save_attribution(ctx, uow, message_type, message_id, relay):
    """``attribution`` for a message that is kept elsewhere: a Signoff comment or a conversation."""
    speaker, stored = attribution(ctx, uow, relay)
    if relay is not None:
        uow.connection.execute(
            "INSERT INTO message_attributions(message_type,message_id,author_id,recorder_id,attribution_json) VALUES(?,?,?,?,?)",
            (message_type, message_id, speaker, ctx.principal_id, json.dumps(stored)))
    return speaker, stored


def read_attribution(uow, message_type, message_id, recorder_id):
    row = uow.connection.execute("SELECT author_id, attribution_json FROM message_attributions WHERE message_type=? AND message_id=?",
                                 (message_type, message_id)).fetchone()
    speaker, stored = row or (recorder_id, '{"kind":"self"}')
    return {"author_id": speaker, "recorder_id": recorder_id, "attribution": json.loads(stored)}


def owner_post(note: str) -> None:
    if len(note) > OWNER_POST_LIMIT:
        raise _invalid(f"A note for the owner is at most {OWNER_POST_LIMIT} characters: say the result, the question or the "
                       "blocker, and put the detail in a linked file or a working note")
    if owner_text.problem(note):
        raise _invalid("A note for the owner names no record identifiers, short IDs, commits or revision numbers: name "
                       "things in words and link the record with note_refs instead")


def reads_as_owner_post(note: str) -> bool:
    try:
        owner_post(note)
    except DomainError:
        return False
    return True


def _answers_owner(uow, item):
    """Whether a person wrote the newest comment here. A relayed statement was made, and is answered, somewhere else."""
    row = uow.connection.execute(
        "SELECT p.kind='human' AND m.author_id=m.recorder_id FROM thread_messages m LEFT JOIN principals p ON p.id=m.author_id "
        f"WHERE {OF_ITEM} AND m.kind='comment' ORDER BY m.created_at DESC,m.id DESC LIMIT 1", item._key).fetchone()
    return bool(row and row[0])


def _audience(view):
    stored = view.get("attribution") or {}
    for_owner = view["kind"] == "comment" and (
        stored.get("audience") == "owner" or stored.get("kind") in OWNER_RELAYS or view.get("author_kind") == "human")
    return "owner" if for_owner else "working"


def plan_comment(ctx, uow, builder, item: ThreadItem, *, note, summary, refs, relay, resolve: Callable,
                 guard: Callable | None = None, operation_name: str | None = None, for_owner: bool | None = None,
                 outcome: bool = False) -> dict | None:
    """Plans the comment that an operation carries and returns its row; None without a note.

    ``resolve(refs)`` refuses references that the caller may not make, and ``guard()`` is a further check that only a note needs.
    Where the agent leaves ``for_owner`` open, a note is for the owner when it is the ``outcome`` of the work or answers the
    owner, and is written for a person."""
    summary, refs = normalize_summary(summary), list(refs or ())
    if relay and not note:
        note = relay_text(relay)
        if len(note) > 2000:
            raise _invalid("A relayed statement longer than 2000 characters needs a note that says what it means here")
    if not note:
        if summary:
            raise _invalid("A summary requires its full note")
        if refs:
            raise _invalid("Note references require a note")
        return None
    if not note.strip():
        raise _invalid("A comment cannot be blank")
    if guard is not None:
        guard()
    resolve(refs)
    speaker, stored = attribution(ctx, uow, relay)
    if ctx.principal_kind == "agent":
        if for_owner:
            owner_post(note)
        elif for_owner is None:
            for_owner = stored["kind"] == "self" and reads_as_owner_post(note) and (outcome or _answers_owner(uow, item))
        if for_owner:
            stored["audience"] = "owner"
    values = {"id": new_id(), "item_type": item.item_type, "item_id": item.item_id, "kind": "comment", "body": note,
              "summary": summary, "refs_json": refs, "author_id": speaker, "recorder_id": ctx.principal_id,
              "attribution_json": stored, "created_at": builder.at}
    builder.record("thread_messages", values["id"], None, values, label="comment", operation_name=operation_name)
    return values


def system_entry(uow, item: ThreadItem, *, recorder_id, body, change, at=None) -> str:
    """Writes what an operation changed into the discussion and returns the message id."""
    identity = new_id()
    uow.connection.execute(
        "INSERT INTO thread_messages(project_id,item_type,item_id,id,kind,body,recorder_id,attribution_json,change_json,"
        "created_at) VALUES(?,?,?,?,'system',?,?,'{\"kind\":\"system\"}',?,?)",
        (*item._key, identity, body, recorder_id, json.dumps(change, sort_keys=True), at or utc_now()))
    return identity


def attach_event(uow, item: ThreadItem, message_ids, event_id) -> None:
    uow.connection.executemany("UPDATE thread_messages SET event_id=? WHERE project_id IS ? AND id=? AND event_id IS NULL",
                               [(event_id, item.project_id, identity) for identity in message_ids])


def message_view(row, uow, resolve_refs: Callable | None = None) -> dict:
    """A message as callers see it. ``resolve_refs(view)`` gives the references of a comment for display."""
    comment = row["kind"] == "comment"
    view = {name: row[name] for name in ("id", "item_type", "item_id", "kind", "body", "summary", "author_id", "recorder_id",
                                         "event_id", "created_at")}
    view |= {"entry_kind": "note" if comment else "system", "created_by": row["author_id"] or row["recorder_id"],
             "attribution": json.loads(row["attribution_json"]), "refs": json.loads(row["refs_json"]),
             "change": json.loads(row["change_json"]) if row["change_json"] else None}
    if comment and resolve_refs is not None:
        scope = row["reference_namespace"] if "reference_namespace" in row.keys() else None
        view["refs"] = resolve_refs({**view, "reference_namespace": scope})
    view = author(view, uow)
    return {**view, "audience": _audience(view)}


def read_messages(uow, item: ThreadItem, arguments: Mapping, operation: str, principal_id: str, *,
                  resolve_refs: Callable | None = None, kinds=("comment", "system"), audience: str | None = None) -> dict:
    """A page of messages, the newest page first and each page in the order of writing. For the audience ``owner`` it holds only
    what is for the owner, and ``hidden`` counts the others in the whole discussion."""
    owner_only = audience == "owner"
    filters = {"item_id": item.item_id, "principal_id": principal_id, "kinds": list(kinds), "limit": min(arguments.get("limit", 20), 100)}
    if owner_only:
        filters["audience"] = "owner"
    if arguments.get("cursor"):
        filters["cursor"] = arguments["cursor"]
    _, after = page_position(filters, item.project_id, operation)
    scope, values = f"{OF_ITEM} AND kind IN ({','.join('?' * len(kinds))})", [*item._key, *kinds]
    found = uow.connection.execute(
        f"SELECT * FROM thread_messages WHERE {scope}{' AND ' + FOR_OWNER_SQL if owner_only else ''}"
        f"{' AND (created_at,id)<(?,?)' if after else ''} ORDER BY created_at DESC,id DESC LIMIT ?",
        [*values, *(after or ()), filters["limit"] + 1])
    selected, cursor = page([dict(row) for row in found], filters, item.project_id, operation)
    result = {"thread_id": item.thread_id, "messages": [message_view(row, uow, resolve_refs) for row in reversed(selected)],
              "next_cursor": cursor}
    if owner_only:
        result["hidden"] = uow.connection.execute(
            f"SELECT count(*) FROM thread_messages WHERE {scope} AND NOT {FOR_OWNER_SQL}", values).fetchone()[0]
    return result


def message_count(uow, item: ThreadItem) -> int:
    return uow.connection.execute(f"SELECT count(*) FROM thread_messages WHERE {OF_ITEM} AND kind='comment'", item._key).fetchone()[0]
