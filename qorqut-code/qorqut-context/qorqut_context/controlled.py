from copy import deepcopy
import json

from .input_modes import GENERAL, SOURCE_BYTES, full_commit
from .schema import (GRAPH_KINDS, RECORD_KINDS, change_details, checked_record, digest, encode, ensure, identifier,
                     matches, pick, record_path, refuse, sha256, text)

HANDOFF = {"disposition": "empty", "text": ""}
VERBS = {f"{action}_{kind}": kind for action in ("put", "remove") for kind in RECORD_KINDS}


def kind(verb):
    return VERBS[verb]


def object_id(operation):
    return operation["record"]["id"] if "record" in operation else operation["id"]


def object_ids(plan):
    return set(map(object_id, plan["operations"]))


def stage(context, event_id, operation):
    details = {name: value for name, value in operation.items() if name not in ("op", "record", "id")}
    getattr(context, operation["op"])(event_id, operation.get("record", operation.get("id")), **details)


def draft(plan):
    return {f"{kind(operation['op'])}:{object_id(operation)}": {
        "kind": kind(operation["op"]), "id": object_id(operation), "record": operation.get("record"),
        "explanation": operation["explanation"], "citations": operation["citations"],
        "support_after": operation.get("support_after", []), "developments": []} for operation in plan["operations"]}


class EditFormat:
    def source_path(self, event_id):
        return f"{self.PREFIX}{identifier(event_id)}{self.SUFFIX}"

    def normalize(self, plan, limit=None):
        """The canonical plan; ``limit`` bounds the bytes of a note's text."""
        noun, members = self.NOUN, {"format", "expected_revision", "rationale", "operations"}
        ensure(isinstance(plan, dict) and set(plan) == members, f"A {noun} requires exactly {sorted(members)}")
        ensure(plan["format"] == self.FORMAT, f"Unsupported {noun} format; expected {self.FORMAT}")
        revision = full_commit(plan["expected_revision"], "expected_revision")
        rationale, operations = text(plan["rationale"], "rationale"), {}
        ensure(isinstance(plan["operations"], list) and plan["operations"],
               f"A {noun} requires a nonempty operations list")
        for item in plan["operations"]:
            ensure(isinstance(item, dict), f"Every {noun} operation must be an object")
            verb = item.get("op")
            ensure(isinstance(verb, str) and VERBS.get(verb) in self.KINDS,
                   f"Unsupported {noun} verb; use {self.CHOICES}")
            put = verb.startswith("put_")
            fields = ["record" if put else "id", "explanation", "citations", *(["support_after"] if put else [])]
            ensure(set(item) == {"op", *fields}, f"{verb} requires exactly {sorted(['op', *fields])}")
            subject = checked_record(kind(verb), item["record"], limit) if put else identifier(item["id"])
            details = change_details(item["explanation"], item["citations"], item.get("support_after", []), [])
            entry = {"op": verb, fields[0]: subject, **pick(details, *fields[1:])}
            ensure(object_id(entry) not in operations, f"{self.SUBJECT} ID may appear once in a {noun}")
            operations[object_id(entry)] = entry
        return {"format": self.FORMAT, "expected_revision": revision, "rationale": rationale,
                "operations": list(operations.values())}

    def canonical(self, plan):
        with refuse(UnicodeEncodeError, f"A {self.NOUN} must be valid UTF-8"):
            return encode(plan)

    def marker(self, plan, content=None):
        return {"kind": self.EXECUTION, "plan_digest": digest(plan)}


class GraphEdit(EditFormat):
    """The canonical plan itself is the event's source."""
    FORMAT, NOUN, EXECUTION = "qorqut-graph-edit-v1", "graph edit", "deterministic_graph_edit"
    PREFIX, SUFFIX = "foundation/edits/", ".txt"
    KINDS, SUBJECT = GRAPH_KINDS, "An object"
    CHOICES = "put_node, put_edge, remove_node or remove_edge"
    UNBOUND = "The deterministic execution marker is not bound to a controlled graph-edit source"
    MISSING = "The graph-edit source bytes are missing"
    MISMATCH = "The execution marker does not match the canonical plan bytes"
    WRONG_BASE = "The graph-edit plan is not for this event's base"

    def metadata(self, event_id):
        return {"kind": "graph_edit", "title": "Explicit graph edit", "origin": "controlled_caller"}

    def load(self, content):
        with refuse(ValueError, "The graph-edit source is not a valid plan"):
            value = json.loads(content)
        plan = self.normalize(value)
        ensure(self.canonical(plan) == content, "The graph-edit source is not the canonical plan encoding")
        return plan

    def recorded_plan(self, record, content):
        return self.load(content)


class SupervisedEdit(EditFormat):
    """A supporting Markdown document is the event's source, and the execution marker holds the plan."""
    FORMAT, NOUN, EXECUTION = "qorqut-supervised-edit-v1", "supervised edit", "deterministic_supervised_edit"
    PREFIX, SUFFIX = "foundation/supervised-edits/", ".md"
    KINDS, SUBJECT = RECORD_KINDS, "A record"
    CHOICES = "put_/remove_ node, edge or note"
    UNBOUND = "The supervised execution marker is not bound to a supervised-edit source"
    MISSING = "The supervised supporting document bytes are missing"
    MISMATCH = "The execution marker does not match the normalized plan and document bytes"
    WRONG_BASE = "The supervised plan is not for this event's base"

    def metadata(self, event_id):
        return {"kind": "supervised_edit", "title": f"Supervised edit {identifier(event_id)}",
                "origin": "controlled_caller"}

    def document(self, content, limit=SOURCE_BYTES):
        name = "The supervised supporting document"
        ensure(isinstance(content, bytes), f"{name} must be bytes")
        ensure(len(content) <= limit, f"{name} exceeds the configured byte limit")
        with refuse(UnicodeDecodeError, f"{name} must be UTF-8 text"):
            body = content.decode()
        ensure(body.strip(), f"{name} must not be empty")
        return content

    def marker(self, plan, content):
        return {**super().marker(plan), "document_digest": sha256(content), "plan": deepcopy(plan)}

    def recorded_plan(self, record, content):
        return self.normalize(record["execution"]["plan"], record.get("source_bytes"))


GRAPH, SUPERVISED = GraphEdit(), SupervisedEdit()
FORMATS = {edit.FORMAT: edit for edit in (GRAPH, SUPERVISED)}


def route(record):
    """The format of a controlled pending job or published event, ``None`` for ordinary input."""
    source, execution = record["source"], record.get("execution")
    path = source.get("path") if isinstance(source.get("path"), str) else ""
    held = execution if isinstance(execution, dict) else {}

    def marked(*members):
        return (held.get("kind") == edit.EXECUTION and set(held) == {"kind", "plan_digest", *members}
                and all(matches("[0-9a-f]{64}", value) for name, value in held.items() if name.endswith("_digest")))

    if path.startswith(SUPERVISED.PREFIX) or held.get("kind") == SUPERVISED.EXECUTION:
        edit = SUPERVISED
        ensure(path.startswith(edit.PREFIX) and marked("document_digest", "plan") and isinstance(held["plan"], dict),
               "The supervised-edit source prefix and execution marker must appear together and be valid")
    elif "execution" in record:
        edit = GRAPH
        ensure(marked(), "Invalid deterministic execution marker")
    else:
        ensure(not path.startswith(GRAPH.PREFIX),
               "The reserved graph-edit source prefix requires a deterministic execution marker")
        return None
    ensure(path.startswith(edit.PREFIX) and record.get("input_mode") == GENERAL and record.get("operation") == "add"
           and not {"action", "action_associations"} & set(record) and path == edit.source_path(record["id"])
           and {name: value for name, value in source.items() if name not in ("id", "path")}
           == edit.metadata(record["id"]), edit.UNBOUND)
    return edit


def binding(record):
    return route(record) is not None


def bound_plan(record, content):
    edit = route(record)
    if edit is None:
        return None
    ensure(isinstance(content, bytes), edit.MISSING)
    plan = edit.recorded_plan(record, content)
    ensure(encode(edit.marker(plan, content)) == encode(record["execution"])
           and record.get("input_digest") == sha256(content), edit.MISMATCH)
    ensure(plan["expected_revision"] == record["base_revision"], edit.WRONG_BASE)
    return plan


def check_commit(plan, read):
    """``read(paths)`` gives the bytes at each path of the commit that published a supervised edit."""
    if plan["format"] != SUPERVISED.FORMAT:
        return
    expected = {record_path(entry["kind"], entry["id"]): entry["record"] and encode(entry["record"])
                for entry in draft(plan).values()}
    ensure(read(sorted(expected)) == expected,
           "The supervised edit's records do not match its plan in the commit that published it")


def check_event(event, files, read):
    plan = bound_plan(event, files.get(event["source"]["path"]))
    if plan is None:
        return
    published = {f"{change['kind']}:{change['id']}": change for change in event["changes"]}
    found = {key: {**change, "operation": change["operation"] == "remove"} for key, change in published.items()}
    wanted = draft(plan)
    for entry in wanted.values():
        entry["operation"] = entry.pop("record") is None
    ensure(len(event["changes"]) == len(published)
           and encode([event.get("handoff_note"), found]) == encode([HANDOFF, wanted]),
           f"The published {FORMATS[plan['format']].NOUN} does not match its plan")
    check_commit(plan, read)
