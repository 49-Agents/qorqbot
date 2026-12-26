from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from functools import partialmethod
import math

from .input_modes import ACTION, page, text_page
from .schema import (GRAPH_KINDS, RECORD_KINDS, Conflict, ContextError, encode, ensure, extend_catalog, identifier,
                     link_states, links_to, matches, pick, text)


def obj(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def _choice(*values):
    return {"type": "string", "enum": list(values)}


def _objects(properties):
    return {"type": "array", "items": obj(properties, properties)}


STRING = {"type": "string"}
BOOLEAN = {"type": "boolean"}
ID = {"type": "string", "pattern": "^[a-z0-9]{5}$"}
KIND = _choice(*GRAPH_KINDS)
RECORD_KIND = _choice(*RECORD_KINDS)
SEARCH_KIND = _choice(*RECORD_KINDS, "source")
REFS = {"type": "array", "items": {"type": "string", "pattern": "^(self|[0-9a-f]{40}|[0-9a-f]{64})$"}}
DATE = {"type": ["string", "integer"]}
ATTRIBUTES = {"type": "object", "additionalProperties": {
    "type": "array", "items": {"type": ["string", "number", "boolean"]}}}
PAGE = {"offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}
TEXT_PAGE = {**PAGE, "limit": {"type": "integer", "minimum": 1, "maximum": 64000}}


def _matches_type(name, value):
    if name in ("integer", "number"):
        return type(value) is int or name == "number" and type(value) is float and math.isfinite(value)
    return isinstance(value, {"object": dict, "array": list, "string": str, "boolean": bool}[name])


def validate(value, schema, label="arguments"):
    types = schema.get("type", [])
    types = [types] if isinstance(types, str) else types
    ensure(not types or any(_matches_type(name, value) for name in types),
           f"{label} must have type {'/'.join(types)}")
    ensure(value in schema.get("enum", [value]), f"{label} must be one of {schema.get('enum')}")
    if isinstance(value, dict):
        ensure(set(schema.get("required", [])) <= set(value), f"{label} is missing required fields")
        for key, member in value.items():
            ensure(isinstance(key, str), f"{label} keys must be strings")
            child = schema.get("properties", {}).get(key, schema.get("additionalProperties", True))
            ensure(child is not False, f"Unknown field: {label}.{key}")
            if isinstance(child, dict):
                validate(member, child, f"{label}.{key}")
    elif isinstance(value, list):
        for member in value:
            validate(member, schema.get("items", {}), label + "[]")
    elif isinstance(value, str):
        ensure("pattern" not in schema or matches(schema["pattern"], value), f"Invalid {label}")
    elif type(value) in (int, float):
        ensure(schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf),
               f"{label} is outside the allowed range")


def _definitions(input_mode):
    result = {}

    def tool(name, description, properties, *required):
        result[name] = {"type": "function", "name": name, "description": description,
                        "inputSchema": obj(properties, required)}

    tool("search_context", "Search the published base (draft excluded) by literal words/prefixes and exact attribute members across nodes, edges, notes and sources, most relevant first. Records holding every word come first, then records holding only some of the words; a notice says when no record holds them all. Filter by kind to search only notes. Default limit 20, maximum 100; has_more invites a narrower query, not pagination.",
         {"query": STRING, "kind": SEARCH_KIND, "attributes": ATTRIBUTES, "limit": PAGE["limit"]})
    tool("read_object", "Read an effective node/edge/note with current support, including staged puts/removals; creation IDs are immediately readable. A node or edge also lists the IDs of notes that link it; a note lists its links and whether each is still a current graph object.",
         {"kind": RECORD_KIND, "id": ID}, "kind", "id")
    tool("list_linked_notes", "Page the effective notes linked to one current or historical node/edge, in note ID order, with their text and support; includes staged notes. Offset/limit: 20 default, 100 maximum.",
         {"kind": KIND, "id": ID, **PAGE}, "kind", "id")
    tool("read_draft", "Read this event's staged changes, including full records and support, with offset/limit (20 default, 100 maximum). Also reports the complete required reassessment list.",
         PAGE)
    tool("list_objects", "Page effective nodes, edges or notes in stable ID order, with their support; includes staged changes. Offset/limit: 20 default, 100 maximum.",
         {"kind": RECORD_KIND, **PAGE}, "kind")
    tool("neighbors", "Page effective incident edges, ordered by edge ID, with direction, endpoints and neighboring records. A staged node deletion does not hide its remaining edges. Default 20, max 100.",
         {"id": ID, "direction": _choice("in", "out", "both"), **PAGE}, "id")
    tool("read_catalog", "List all node/edge attribute names, or categorical string/boolean values for one attribute, including staged vocabulary. No type filtering or numeric choices/ranges. Offset/limit: 20 default, 100 max.",
         {"kind": KIND, "attribute": STRING, **PAGE}, "kind")
    tool("list_sources", "Page managed source metadata from the published base, including removed status, in source ID order. The pending source is supplied in the event payload. Default 20, max 100.",
         PAGE)
    tool("read_source", "Read a current managed source at the published base, by source ID only. Text offset/limit use characters: default 16000, max 64000; follow next_offset if truncated.",
         {"id": ID, **TEXT_PAGE}, "id")
    tool("read_evidence", "Resolve a full source-event commit from the published base history to its immutable event and before/after source text. Choose version before or after. Character pages default 16000, max 64000. No paths or other revisions.",
         {"commit": {"type": "string", "pattern": "^([0-9a-f]{40}|[0-9a-f]{64})$"},
          "version": _choice("before", "after"), **TEXT_PAGE}, "commit", "version")
    tool("object_history", "Page immutable published node/edge/note/source history; all self references resolve to full source-event commits. Draft excluded. Default 20, max 100.",
         {"id": ID, "kind": SEARCH_KIND, **PAGE}, "id", "kind")
    tool("action_lookup", "Read a shared accepted action at the published base by opaque reference. Audit pages include corrections and withdrawals; current view returns its latest revision. Default 20, max 100.",
         {"action_ref": STRING, "audit": BOOLEAN, **PAGE}, "action_ref")
    tool("actions_history", "Page published Actions independently of graph subjects. Filter immutable revision tags by tag_id; global_only selects revisions with no linked project tag. Filters combine. Current view includes latest non-withdrawn Actions; audit includes all revisions and withdrawals. Default 20, max 100.",
         {"tag_id": STRING, "global_only": BOOLEAN, "audit": BOOLEAN, **PAGE})
    tool("action_timeline", "Page an object's shared action associations at the published base. Historical removed objects are valid. Current view shows current associations; audit includes corrections and withdrawals. Default 20, max 100.",
         {"kind": KIND, "id": ID, "audit": BOOLEAN, **PAGE}, "kind", "id")
    tool("stage_handoff_note", "Replace this event's single main-agent hand-off note: requested or proposed work and claims of completed operational changes the main agent may need to verify or act on (point at relevant note IDs), and the reason for a blocked finish. Never questions: use emit_question. Empty text explicitly means nothing to hand off. Required before publication; a blocked finish requires a nonempty note explaining what blocks completion. Prepared only, never delivered; bounded by source byte limit.",
         {"text": STRING}, "text")
    basis = {"explanation": STRING, "citations": REFS}
    details, developments_help = basis, " GENERAL input cannot record developments."
    if input_mode == ACTION:
        details = {**basis, "developments": _objects({"date": DATE, "description": STRING, "citations": REFS})}
        developments_help = " Optional dated developments are allowed."
        tool("stage_action_associations", "Replace this action's full association set. Date uses ISO or unknown 0; summary/explanations <=150 words. Associate relevant known historical or draft objects; an explicit empty set is valid when no suitable subject exists. Tags are grouping metadata, never graph subjects. Withdrawal needs empty set and previous date. Links cite self automatically.",
             {"date": DATE, "summary": STRING, "associations": _objects({"kind": KIND, "id": ID, "explanation": STRING})},
             "date", "summary", "associations")
    put = ("record", "support_after", "explanation", "citations")
    remove = ("id", "explanation", "citations")
    for kind, ends in (("node", {}), ("edge", {"from_id": ID, "to_id": ID})):
        fields = {"summary": STRING, "attributes": ATTRIBUTES, **ends}
        tool("put_" + kind, f"Stage a complete {kind} record. Omit id to allocate a new ID; supply an existing ID to replace it. Nodes require basic_entity_type. Supply a <=150-word explanation, <=15 commit/self citations, complete support_after, and full support. Endpoints/support are validated at finish. No mutations after finish.{developments_help}",
             {"record": obj({"id": ID, **fields}, fields), "support_after": REFS, **details}, *put)
        tool("remove_" + kind, f"Stage explicit removal of a {kind}. Supply explanation (<=150 words), commit/self citations (<=15). Node removal does not cascade; inspect neighbors and handle edges explicitly. No mutations after finish.{developments_help}",
             {"id": ID, **details}, *remove)
    tool("put_note", "Stage a complete atomic note {id?, text, objects}: one useful proposition or closely connected account, understandable without opening its source, keeping dates, attribution, intentions and uncertainty in the text. objects links zero or more nodes/edges that are known published records or staged in this draft; an empty list is valid. Omit id to allocate a new note; supply an existing note ID to revise it (identity and history are kept). A link states relevance, never a relationship among the linked objects. Supply a <=150-word explanation, <=15 commit/self citations and the complete support_after. A note ID is never evidence. No mutations after finish.",
         {"record": obj({"id": ID, "text": STRING, "objects": _objects({"kind": KIND, "id": ID})}, ("text", "objects")),
          "support_after": REFS, **basis}, *put)
    tool("remove_note", "Stage explicit removal of a note that no remaining source supports. Supply an explanation (<=150 words) and commit/self citations (<=15). Its history stays readable. No mutations after finish.",
         {"id": ID, **basis}, *remove)
    tool("emit_question", "Add one question for the owner or Learnings Applier to resolve later. It is staged outside the Context, delivered only if this event publishes, cannot be edited or removed, and never becomes a note, attribute or evidence. related optionally references this event ('event' with this event's ID) or published/staged nodes, edges and notes the answer would affect. No mutations after finish.",
         {"text": STRING, "related": _objects({"kind": _choice("event", *RECORD_KINDS), "id": ID})}, "text")
    tool("finish_propagation", "Finish with complete or blocked and a brief factual summary/reason. For complete, list the exact required reassessed kind/IDs; validates and seals the draft, returning its digest without publishing. Blocked requires a nonempty handoff note and never publishes. An identical repeat is idempotent. Then end the model turn.",
         {"status": _choice("complete", "blocked"), "summary": STRING,
          "reassessed": _objects({"kind": RECORD_KIND, "id": ID})}, "status", "summary", "reassessed")
    return result


def _pairs(references):
    return {(item["kind"], item["id"]) for item in references}


class EventTools:
    """The tools of one propagation attempt; the method that runs a tool is its name after an underscore."""

    def __init__(self, context, event_id, *, max_response_bytes=256 * 1024):
        self.context, self.event_id = context, identifier(event_id)
        draft = context.inspect_draft(event_id)
        self.base = context.snapshot(draft["base_revision"])
        self.input_mode = draft["input_mode"]
        self.required_reassessment = context.required_reassessment(draft)
        self.max_response_bytes = max_response_bytes
        self.completion = self._finished_with = None
        self._registry = _definitions(self.input_mode)

    @property
    def definitions(self):
        return deepcopy(list(self._registry.values()))

    def dispatch(self, name, arguments):
        try:
            ensure(name in self._registry, "Unknown context tool")
            validate(arguments, self._registry[name]["inputSchema"])
            # The view shares its records with the snapshot, which other readers use too.
            result = {"ok": True, "result": deepcopy(getattr(self, "_" + name)(**arguments))}
            ensure(len(encode(result)) <= self.max_response_bytes,
                   "Tool response exceeds configured byte limit; request a smaller page or narrower query")
            return result
        except (ContextError, OSError) as error:
            message = str(error) if isinstance(error, ContextError) else "Context storage operation failed"
            for path in (self.context.runtime, self.context.root):
                message = message.replace(str(path), "[context]")
            return {"ok": False, "error": {"type": type(error).__name__, "message": message}}

    def _draft(self):
        draft = self.context.inspect_draft(self.event_id)
        ensure(draft["base_revision"] == self.base.revision, "The event base changed", Conflict)
        return draft

    def _effective(self):
        draft = self._draft()
        objects, support = {kind: dict(self.base.records(kind)) for kind in RECORD_KINDS}, dict(self.base.support)
        for change in draft["draft"].values():
            kind, key = change["kind"], change["id"]
            if change["record"] is None:
                objects[kind].pop(key, None)
                support.pop((kind, key), None)
            else:
                objects[kind][key], support[kind, key] = change["record"], change["support_after"]
        return draft, objects, support

    def _known(self, kind, id, problem="No current, historical, or staged object with this kind/ID"):
        draft, objects, support = self._effective()
        ensure(id in objects[kind] or f"{kind}:{id}" in draft["draft"] or (kind, id) in self.base.known_objects, problem)
        return draft, objects, support

    def _view(self, data):
        return {"view": "draft_overlay", "revision": self.base.revision, **data}

    def _published(self, data):
        return {**self._view(data), "view": "published"}

    def _search_context(self, query="", kind=None, attributes=None, limit=20):
        hits, match = self.context.search_matched(query, revision=self.base.revision, kind=kind,
                                                  attributes=attributes, limit=limit + 1)
        more = len(hits) > limit
        notices = [notice for given, notice in (
            (match == "any", "No record holds every word; these hold at least one of them, most relevant first."),
            (more, "Narrow the query to explore more matches.")) if given]
        return self._published({"items": [asdict(hit) for hit in hits[:limit]], "has_more": more,
                                "notice": " ".join(notices) or None})

    def _read_object(self, kind, id):
        draft, objects, support = self._known(kind, id)
        record = objects[kind].get(id)
        result = {"record": record, "support": support.get((kind, id), []), "removed": record is None,
                  "staged": f"{kind}:{id}" in draft["draft"], "historical": (kind, id) in self.base.known_objects}
        if kind != "note":
            linked = sorted(key for key, note in objects["note"].items() if links_to(note["objects"], kind, id))
            result["linked_notes"] = {"count": len(linked), "ids": linked[:20], "has_more": len(linked) > 20}
        elif record is not None:
            result["links"] = link_states(record, objects)
        return self._view(result)

    def _list_linked_notes(self, kind, id, offset=0, limit=20):
        _, objects, support = self._known(kind, id)
        notes = [{"record": note, "support": support.get(("note", key), [])}
                 for key, note in sorted(objects["note"].items()) if links_to(note["objects"], kind, id)]
        return self._view({"kind": kind, "id": id, "current": id in objects[kind], **page(notes, offset, limit)})

    def _read_draft(self, offset=0, limit=20):
        draft = self._draft()
        changes = sorted(draft["draft"].values(), key=lambda change: (change["kind"], change["id"]))
        return self._view({"event_id": self.event_id, "digest": draft["digest"], "input_mode": self.input_mode,
                           **pick(draft, "action", "handoff_note", "action_associations", "record_context", "questions"),
                           "required_reassessment": self.required_reassessment, "completion": self.completion,
                           **page(changes, offset, limit)})

    def _list_objects(self, kind, offset=0, limit=20):
        _, objects, support = self._effective()
        return self._view(page([{"record": record, "support": support.get((kind, key), [])}
                                for key, record in sorted(objects[kind].items())], offset, limit))

    def _neighbors(self, id, direction="both", offset=0, limit=20):
        _, objects, support = self._known("node", id, "No current or staged node with this ID")
        result = []
        for key, edge in sorted(objects["edge"].items()):
            ways = [way for way, end in (("out", "from_id"), ("in", "to_id")) if edge[end] == id]
            if ways and (direction == "both" or direction in ways):
                other = edge["to_id" if "out" in ways else "from_id"]
                result.append({"record": edge, "support": support.get(("edge", key), []),
                               "direction": "self" if len(ways) == 2 else ways[0],
                               "neighbor": {"id": other, "record": objects["node"].get(other),
                                            "support": support.get(("node", other), [])}})
        return self._view(page(result, offset, limit))

    def _read_catalog(self, kind, attribute=None, offset=0, limit=20):
        catalog = deepcopy(self.base.catalogs[kind])
        for change in self._draft()["draft"].values():
            if change["kind"] == kind and change["record"] is not None:
                extend_catalog(catalog, change["record"])
        ensure(attribute is None or attribute in catalog, "Unknown attribute in this catalog")
        return self._view({"kind": kind, "attribute": attribute, **page(
            sorted(catalog) if attribute is None else catalog[attribute], offset, limit)})

    def _list_sources(self, offset=0, limit=20):
        return self._published(page([
            {"source": event["source"], "input_mode": event["input_mode"], "removed": event["operation"] == "remove",
             "commit": self.base.event_commits[event["id"]]}
            for _, event in sorted(self.base.sources.items())], offset, limit))

    def _read_source(self, id, offset=0, limit=16000):
        event = self.base.sources.get(id)
        ensure(event and event["operation"] != "remove",
               "No current managed source with this ID at the published base")
        return self._published({"source": event["source"], "input_mode": event["input_mode"],
                                "commit": self.base.event_commits[event["id"]],
                                **text_page(self.base.files[event["source"]["path"]], offset, limit)})

    def _read_evidence(self, commit, version, offset=0, limit=16000):
        evidence = self.base.source_change(commit)
        return self._published({"commit": commit, "input_mode": evidence["input_mode"], "event": evidence["event"],
                                "version": version, **text_page(evidence[version], offset, limit)})

    def _object_history(self, id, kind, offset=0, limit=20):
        return self._published(page(self.base.history(id, kind=kind), offset, limit))

    def _action_lookup(self, **arguments):
        return self._published(self.base.action(**arguments))

    def _actions_history(self, **arguments):
        return self._published(self.base.actions_history(**arguments))

    def _action_timeline(self, id, kind, **arguments):
        return self._published(self.base.action_timeline(kind, id, **arguments))

    def _mutation(self, refs=(), developments=()):
        ensure(self.completion is None, "This attempt is sealed; no further mutations are allowed", Conflict)
        cited = {"self", *self.base.by_commit}
        ensure(cited.issuperset(refs) and all(cited.issuperset(item["citations"]) for item in developments),
               "Evidence must cite source-event commits within this published base")

    def _stage_handoff_note(self, text):
        self._mutation()
        return self.context.stage_handoff_note(self.event_id, text)

    def _stage_action_associations(self, date, summary, associations):
        self._mutation()
        return self.context.stage_action_associations(self.event_id, date, summary, associations)

    def _emit_question(self, text, related=None):
        self._mutation()
        return self.context.emit_question(self.event_id, text, related)

    def _put(self, kind, record, **details):
        self._mutation(details["citations"] + details["support_after"], details.get("developments", []))
        draft, objects, _ = self._effective()
        name = "a note" if kind == "note" else "an object"
        ensure("id" not in record or record["id"] in self.base.records(kind) or f"{kind}:{record['id']}" in draft["draft"],
               f"Omit id when creating {name}; creation IDs are allocated by Context")
        ensure(all(link["id"] in objects[link["kind"]] or (link["kind"], link["id"]) in self.base.known_objects
                   for link in record.get("objects", [])),
               "A note may link only to known published or staged nodes/edges")
        key = getattr(self.context, "put_" + kind)(self.event_id, record, **details)
        return {"kind": kind, "id": key, "staged": True}

    def _remove(self, kind, id, **details):
        self._mutation(details["citations"], details.get("developments", []))
        getattr(self.context, "remove_" + kind)(self.event_id, id, **details)
        return {"kind": kind, "id": id, "staged": True}

    _put_node, _remove_node = partialmethod(_put, "node"), partialmethod(_remove, "node")
    _put_edge, _remove_edge = partialmethod(_put, "edge"), partialmethod(_remove, "edge")
    _put_note, _remove_note = partialmethod(_put, "note"), partialmethod(_remove, "note")

    def _finish_propagation(self, status, summary, reassessed):
        text(summary, "summary")
        arguments = {"status": status, "summary": summary, "reassessed": reassessed}
        if self.completion is not None:
            ensure(arguments == self._finished_with, "This attempt already finished with different input", Conflict)
            ensure(self.completion["draft_digest"] == self._draft()["digest"], "The sealed draft changed", Conflict)
            return self.completion
        ensure(status == "blocked" or _pairs(reassessed) == _pairs(self.required_reassessment),
               "reassessed must cover the exact required_reassessment set")
        draft = self.context.inspect_draft(self.event_id, validate=status == "complete")
        ensure(status == "complete" or draft.get("handoff_note", {}).get("text"),
               "Blocked completion requires a handoff note explaining what needs resolution")
        result = {**arguments, "draft_digest": draft["digest"], "published": False}
        ensure(len(encode({"ok": True, "result": result})) <= self.max_response_bytes,
               "Completion response exceeds the configured byte limit")
        self.completion, self._finished_with = result, deepcopy(arguments)
        return result
