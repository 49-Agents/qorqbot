from __future__ import annotations

from datetime import datetime, timezone
from functools import cached_property, partial
from itertools import islice
import json

from qorqut_context.schema import links_to, pick, record_path

SUMMARY_CHARS = 600
ENDPOINT_SUMMARY_CHARS = 200
ATTRIBUTE_NAMES = 40
ATTRIBUTE_MEMBERS = 20
ATTRIBUTE_CHARS = 200
EXCERPT_CHARS = 300
HOME_RELATIONSHIPS = 5
OBJECT_RELATIONSHIPS = 25
LINKED_ITEMS = 50  # subjects of a note, support of a record, records a source supports
CHANGE_ITEMS = 25
NAME_CHARS = 120
EDGE_NAME_CHARS = 80
TITLE_CHARS = 100
KINDS = ("node", "edge", "note", "source")
_ENDS = ("from", "to")


def head(kind, object_id):
    return {"kind": kind, "id": object_id, "ref": f"{kind}:{object_id}"}


def label(attributes, names, limit):
    """The first member of the first named attribute that has a non-empty one."""
    for name in names:
        member = next(iter(attributes.get(name) or ()), "")
        text = member if isinstance(member, str) else json.dumps(member)
        if text:
            return text[:limit]
    return ""


def _brief(kind, object_id, record, **state):
    summary = record["summary"] if record else None
    return {**head(kind, object_id), **state, "summary": summary and summary[:ENDPOINT_SUMMARY_CHARS],
            "truncated": len(summary or "") > ENDPOINT_SUMMARY_CHARS}


def _compact(kind, record):
    summary = record["summary"][:SUMMARY_CHARS]
    attributes = {
        name: [member[:ATTRIBUTE_CHARS] if isinstance(member, str) else member for member in members[:ATTRIBUTE_MEMBERS]]
        for name, members in islice(record["attributes"].items(), ATTRIBUTE_NAMES)}
    return {**head(kind, record["id"]), "summary": summary, "attributes": attributes,
            "truncated": (summary, attributes) != (record["summary"], record["attributes"])}


def _whole(kind, record):
    return {**head(kind, record["id"]), **(
        {"text": record["text"]} if kind == "note" else
        {"summary": record["summary"], "attributes": {name: list(values) for name, values in record["attributes"].items()}})}


def _stored(kind, content):
    """A record as one commit held it, or None where it did not."""
    if content is None:
        return None
    record = json.loads(content)
    links = {"objects": [head(link["kind"], link["id"]) for link in record["objects"]]} if kind == "note" else {}
    return {**_whole(kind, record), **links, **pick(record, "from_id", "to_id")}


def _listed(items, render):
    shown = [render(item) for item in items[:LINKED_ITEMS]]
    return {"count": len(items), "items": [item for item in shown if item], "truncated": len(items) > LINKED_ITEMS}


def _source(event):
    source = event["source"]
    return {"id": source["id"], "ref": f"source:{source['id']}", "title": source["title"], "source_kind": source["kind"],
            "origin": source["origin"], "origin_ref": source.get("origin_ref"), "created_at": source.get("created_at")}


class PublishedGraph:
    """The JSON views of one snapshot; whatever a compact view cuts off, it reports."""

    def __init__(self, snapshot):
        self.snapshot, self.revision = snapshot, snapshot.revision

    @cached_property
    def _adjacency(self):
        adjacency = {}
        for edge_id, edge in sorted(self.snapshot.edges.items()):
            for node_id in {edge["from_id"], edge["to_id"]}:
                adjacency.setdefault(node_id, []).append(edge_id)
        return adjacency

    def adjacency(self, node_id):
        """The IDs of the edges at a node, sorted."""
        return self._adjacency.get(node_id, [])

    @cached_property
    def order(self):
        """Every node ID, the most connected first."""
        return sorted(self.snapshot.nodes, key=lambda node_id: (-len(self.adjacency(node_id)), node_id))

    @cached_property
    def _times(self):
        rows = self.snapshot.git.run("log", "--format=%H %ct", "--end-of-options", self.revision).decode().split()
        return {commit: datetime.fromtimestamp(int(seconds), timezone.utc).isoformat().replace("+00:00", "Z")
                for commit, seconds in zip(rows[::2], rows[1::2])}

    @cached_property
    def _supported(self):
        """The ``(kind, id)`` of the current records that an event of each source supports."""
        supported, snapshot = {}, self.snapshot
        for (kind, object_id), commits in sorted(snapshot.support.items()):
            if object_id in snapshot.records(kind):
                for source_id in {snapshot.by_commit[commit]["source"]["id"] for commit in commits
                                  if commit in snapshot.by_commit}:
                    supported.setdefault(source_id, []).append((kind, object_id))
        return supported

    def totals(self):
        return {"nodes": len(self.snapshot.nodes), "edges": len(self.snapshot.edges),
                "sources": sum(event["operation"] != "remove" for event in self.snapshot.sources.values()),
                "events": len(self.snapshot.events)}

    def locate(self, kind, object_id):
        """``(kind, id)`` of a published object, which its ID alone names too, or None."""
        for candidate in KINDS:
            if kind in (None, candidate) and object_id in getattr(self.snapshot, candidate + "s"):
                return candidate, object_id
        return None

    def owner(self):
        """The reference, summary and attributes of the owner's personal record, or None."""
        owner = self.snapshot.personal_context_node
        return pick(self.record("node", owner), "ref", "summary", "attributes") if owner else None

    # Compact views

    def entity(self, kind, object_id):
        if kind == "edge":
            return self.relationship(object_id)
        if kind == "node":
            return _compact(kind, self.snapshot.nodes[object_id])
        if kind == "note":
            note = self.snapshot.notes[object_id]
            return {**head(kind, object_id), "text": note["text"][:SUMMARY_CHARS],
                    "truncated": len(note["text"]) > SUMMARY_CHARS, "subject_count": len(note["objects"])}
        view, text = self.source(object_id), self.source_text(object_id)
        del view["operation"]
        return {**view, "excerpt": text and text[:EXCERPT_CHARS], "truncated": len(text or "") > EXCERPT_CHARS}

    def _with_ends(self, view, edge):
        nodes = self.snapshot.nodes
        return {**view, **{end: _brief("node", edge[end + "_id"], nodes.get(edge[end + "_id"])) for end in _ENDS}}

    def relationship(self, edge_id, focus=None, **extra):
        """``focus`` is the node that the direction of the edge is told from."""
        edge = self.snapshot.edges[edge_id]
        if focus is not None:
            extra = {"direction": "self" if edge["from_id"] == edge["to_id"] else "out" if edge["from_id"] == focus else "in",
                     **extra}
        return {**self._with_ends(_compact("edge", edge), edge), **extra}

    def relationships(self, node_id, limit):
        incident = self.adjacency(node_id)
        return {"relationship_count": len(incident),
                "relationships": [self.relationship(edge_id, node_id) for edge_id in incident[:limit]],
                "relationships_truncated": len(incident) > limit}

    def home_node(self, node_id):
        return {**self.entity("node", node_id), **self.relationships(node_id, HOME_RELATIONSHIPS)}

    def overview_node(self, node_id):
        attributes = self.snapshot.nodes[node_id]["attributes"]
        return {"id": node_id, "name": label(attributes, ("name",), NAME_CHARS),
                "type": label(attributes, ("basic_entity_type",), NAME_CHARS), "degree": len(self.adjacency(node_id))}

    def overview_edge(self, edge):
        return {"id": edge["id"], "from": edge["from_id"], "to": edge["to_id"],
                "name": label(edge["attributes"], ("name", "tags"), EDGE_NAME_CHARS),
                "tag": label(edge["attributes"], ("tags",), EDGE_NAME_CHARS)}

    def titled(self, first):
        """``(place, text)`` of every record with a title, for ``near_spellings``; those of the ``first`` kind lead."""
        rows = [("node", key, label(node["attributes"], ("name",), TITLE_CHARS) or node["summary"], " ".join(
            [node["summary"], *(str(value) for values in node["attributes"].values() for value in values)]))
            for key, node in self.snapshot.nodes.items()]
        rows += [("note", key, note["text"], note["text"]) for key, note in self.snapshot.notes.items()]
        rows += [("source", key, event["source"]["title"], event["source"]["title"])
                 for key, event in self.snapshot.sources.items() if event["operation"] != "remove"]
        for kind, key, title, text in sorted(rows, key=lambda row: row[0] != first):
            yield {"ref": f"{kind}:{key}", "title": title[:TITLE_CHARS]}, text

    # Full records and their evidence

    def record(self, kind, object_id):
        record = self.snapshot.records(kind)[object_id]
        view = _whole(kind, record)
        return self._with_ends(view, record) if kind == "edge" else view

    def source(self, source_id):
        event = self.snapshot.sources[source_id]
        return {"kind": "source", **_source(event), **pick(event, "input_mode", "operation"), "withdrawn": event["operation"] == "remove"}

    def source_text(self, source_id):
        """The committed text, or None once the source is withdrawn."""
        event = self.snapshot.sources[source_id]
        content = None if event["operation"] == "remove" else self.snapshot.files.get(event["source"]["path"])
        return None if content is None else content.decode(errors="replace")

    def support(self, kind, object_id):
        def evidence(commit):
            event = self.snapshot.by_commit.get(commit)
            return event and {"commit": commit, **self._heading(event), "source": _source(event)}
        return _listed(self.snapshot.support.get((kind, object_id), []), evidence)

    def subjects(self, note_id):
        def subject(link):
            record = self.snapshot.records(link["kind"]).get(link["id"])
            return _brief(link["kind"], link["id"], record, status="current" if record else "removed")
        return _listed(self.snapshot.notes[note_id]["objects"], subject)

    def supports(self, source_id):
        return _listed(self._supported.get(source_id, []), lambda located: self.entity(*located))

    # Events

    def events(self, kind=None, object_id=None):
        """The published events, newest first: all of them, or those of a source or that changed a record."""
        return [event for event in reversed(self.snapshot.events.values())
                if kind is None or (event["source"]["id"] == object_id if kind == "source"
                                    else links_to(event["changes"], kind, object_id))]

    def _heading(self, event):
        commit = self.snapshot.event_commits[event["id"]]
        return {"event_id": event["id"], "commit": commit, "recorded_at": self._times[commit],
                "input_mode": event["input_mode"]}

    def history(self, kind, object_id, events):
        """What each of the events did to the object, with the record before and after it."""
        if kind == "source":
            return [{**self._heading(event), "operation": event["operation"], "change_count": len(event["changes"])}
                    for event in events]
        path, commits = record_path(kind, object_id), self.snapshot.event_commits
        stored = self.snapshot.git.at((revision, path) for event in events
                                      for revision in (event["base_revision"], commits[event["id"]]))
        entries = []
        for event in events:
            commit = commits[event["id"]]
            resolved = partial(self.snapshot.resolve_refs, commit=commit)
            change = next(change for change in event["changes"] if (change["kind"], change["id"]) == (kind, object_id))
            entries.append({
                **self._heading(event), **pick(change, "operation", "explanation"),
                "citations": resolved(change["citations"]), "support_after": resolved(change["support_after"]),
                "developments": [{**item, "citations": resolved(item["citations"])} for item in change["developments"]],
                "source": _source(event), "before": _stored(kind, stored[event["base_revision"], path]),
                "after": _stored(kind, stored[commit, path])})
        return entries

    def change_event(self, event):
        heading, changes, action = self._heading(event), event["changes"], event.get("action")
        return {
            **heading, **pick(event, "operation", "submitted_by"),
            "source": {**_source(event), "path": event["source"]["path"]},
            "changes": [{**head(change["kind"], change["id"]), **pick(change, "operation", "explanation"),
                         "citations": self.snapshot.resolve_refs(change["citations"], heading["commit"])}
                        for change in changes[:CHANGE_ITEMS]],
            "change_count": len(changes), "changes_truncated": len(changes) > CHANGE_ITEMS,
            "handoff_disposition": event.get("handoff_note", {}).get("disposition"),
            "action": action and {"action_ref": action["action_ref"], "revision_ref": action.get("revision_ref"),
                                  "tags": [dict(tag) for tag in action["tags"]]}}

    def expansion(self, origin, depth, direction):
        """``(edge id, depth, via)`` of the edges around a node, the nearest first; ``via`` is the nearer end."""
        edges, reached, visited, frontier = self.snapshot.edges, {}, {origin}, {origin}
        ends = [end for way, end in (("out", "from_id"), ("in", "to_id")) if direction in (way, "both")]
        for level in range(1, depth + 1):
            found = {}
            for node_id in sorted(frontier):
                for edge_id in self.adjacency(node_id):
                    if edge_id not in reached and node_id in [edges[edge_id][end] for end in ends]:
                        found.setdefault(edge_id, node_id)
            reached.update((edge_id, (edge_id, level, found[edge_id])) for edge_id in sorted(found))
            frontier = {edges[edge_id][end] for edge_id in found for end in ("from_id", "to_id")} - visited
            visited |= frontier
        return list(reached.values())
