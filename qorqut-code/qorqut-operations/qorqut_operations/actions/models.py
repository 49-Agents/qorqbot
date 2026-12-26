from __future__ import annotations

import re
import uuid

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.plans import TEXT, schema
from qorqut_operations.contracts import DomainError

AGENT_WORD_LIMIT = 20
TEXT_LIMIT = TEXT["maxLength"]
EVIDENCE_KEYS = ("url", "commit", "pull_request", "signoff", "task", "document", "request", "conversation", "upload")
EVIDENCE = {**schema(dict.fromkeys(EVIDENCE_KEYS, TEXT)),
            "description": instruction_text("models-optional-typed-evidence-of-the-result-url-commit")}
POINTER_KINDS = ("node", "edge")
POINTER_ID = "^[a-z0-9]{5}$"
RELATED_OBJECTS = {"type": "array", "maxItems": 50, "items": {
    **schema({"kind": {"enum": [*POINTER_KINDS]}, "id": {"type": "string", "pattern": POINTER_ID},
              "explanation": {"type": "string", "maxLength": 2000}}, ("kind", "id")),
    "description": instruction_text("models-a-suggested-context-object-this-action-relates-to")}}
# Part of the ids of stored Actions.
SOURCE_NAMESPACE = uuid.UUID("3f0b7c52-5a3c-4f7e-9d6b-2f1a0e8c4b71")
SHARING = ("A project-operational action names one or more projects; each named project sees the same shared "
           "text once, and scoped reads never reveal other projects or unrelated evidence.")


def invalid(message, **field_errors):
    return DomainError("validation_error", message, field_errors=field_errors or None)


def source_identity(project_id, source_key: str) -> str:
    """The Action id of an automatic source: the same one for each retry."""
    return str(uuid.uuid5(SOURCE_NAMESPACE, f"{project_id or ''}:{source_key}"))


def one_line(text, limit=200) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def concise(text) -> str:
    words = text.split()
    return " ".join(words if len(words) <= AGENT_WORD_LIMIT else [*words[:AGENT_WORD_LIMIT - 1], "…"])


def origin_for(ctx) -> str:
    return {"agent": "agent", "human": "manual"}.get(ctx.principal_kind, "automatic")


def validate_text(text, origin) -> str:
    text = text.strip() if isinstance(text, str) else ""
    if not text:
        raise invalid("Action text must not be blank", text="blank")
    if len(text) > TEXT_LIMIT:
        raise invalid(f"Action text is limited to {TEXT_LIMIT} characters", text="too long")
    if origin == "agent" and len(text.split()) > AGENT_WORD_LIMIT:
        raise invalid(f"Agent actions are limited to {AGENT_WORD_LIMIT} words; state the result concisely", text="more than 20 words")
    return text


def related_objects(values) -> list[dict]:
    if not isinstance(values, (list, tuple)):
        raise invalid("related_objects must be a list")
    found = {}
    for value in values:
        given = value.keys() if isinstance(value, dict) else set()
        if not {"kind", "id"} <= given <= {"kind", "id", "explanation"} or value["kind"] not in POINTER_KINDS:
            raise invalid("A related object requires kind node/edge, id and an optional explanation")
        if not isinstance(value["id"], str) or not re.fullmatch(POINTER_ID, value["id"]):
            raise invalid("Context object IDs have five lowercase letters or digits")
        if not isinstance(value.get("explanation", ""), str):
            raise invalid("A related object explanation is text")
        if (value["kind"], value["id"]) in found:
            raise invalid("Use distinct related objects")
        found[value["kind"], value["id"]] = dict(value)
    return [*found.values()]


def named_references(values, noun="Action", limit=4000) -> dict:
    if not isinstance(values, dict) or not all(
            isinstance(key, str) and re.fullmatch("[a-z][a-z0-9_]{0,31}", key) and isinstance(value, str) and 0 < len(value) <= limit
            for key, value in values.items()):
        raise invalid(f"{noun} references must be named non-empty strings")
    return dict(values)
