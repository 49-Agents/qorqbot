"""The host object behind ``host``, whose methods are all required:

* ``material_resource(ctx, identity, uow)``: the host's own ``(table, row)`` of a material, or None.
* ``current_agent(uow, row)``: whether the ``agent_profiles`` row is that of a current agent; any other is archived history.
* ``fallback_subtype(table, row)``: the subtype of a row with neither a material type nor a kind.
* ``relationship_item(ctx, item, table, row, uow)``: the item that relationships name for the resolved one.
* ``fingerprint_content(ctx, table, row, content, uow)``: adds a host table's content to the dict; False for any other table.
* ``include_candidate(ctx, table)``: whether the table is listed in this scope."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

from qorqut_operations.actions.writeback import linked_action, linked_action_items
from qorqut_operations.application.plans import ref, rows
from qorqut_operations.contracts import DomainError, ExpectedTarget, InvocationOptions, canonical_hash
from qorqut_operations.documents.journal_access import JOURNAL_KINDS, is_owner
from qorqut_operations.documents.materials import classification
from qorqut_operations.documents.people import details
from qorqut_operations.items import authorize_item_read, item_revision
from qorqut_operations.project_lifecycle import active_project_ids, installation_owner_of, owner_may_act
from qorqut_operations.tags.catalog import item_labels
from .locate import namespace
from .references import _bound
from .resources import pin
from .vocabulary import RAW_KINDS, document_type

DOCUMENT_ITEMS = ("person", "topic", "material")
# Private records of the runtime or the host.
NOT_CANDIDATES = {"working_memory", "email_message", "context_index", "context_map", "plan", "shared_instruction",
                  "shared_instructions", "legacy_agent_document", "legacy_request"}
# Read operations of the tables whose view is made here and not by the related resources.
VIEWED_HERE = {"context_entities": "context_items_get", "principals": "assignees_list", "agent_profiles": "agents_get"}
LABELLED = {"tasks": "task", "action_logs": "action"}
# What a review of the content does not look at, its own decisions and counters among them.
NOT_CONTENT = {"revision", "created_at", "updated_at", "sequence", "assignees_json", "pending_signoff_id"}
DESCRIBED = ("name", "summary", "filer_summary", "filer_evidence", "about", "aka", "org", "role", "material_type", "affiliation",
             "contact")


class RecordItems:
    """The ``ItemLookup`` of the neutral records. ``resource_types`` maps resource tables to item kinds."""

    def __init__(self, application, documents, related, resource_types, host):
        if None in (application, documents, related, resource_types, host):
            raise ValueError("Record items need the Application, the document service, the related resources, "
                             "the resource types and the lookup host")
        self.application, self.documents, self.related = application, documents, related
        self.resource_types, self.host = resource_types, host

    def authorize(self, ctx, operation, uow):
        authorize_item_read(self.application, ctx, operation, uow)

    def resource(self, ctx, item, uow):
        """The table and row of an item. Guards what is private to the owner or to the runtime, but authorizes no read."""
        found = (self._document if item["type"] in DOCUMENT_ITEMS else self._record)(ctx, item["type"], item["id"], uow)
        if not found:
            raise DomainError("not_found", "Context item does not exist in this project")
        return found

    def _document(self, ctx, kind, identity, uow):
        row = uow.repository("documents", project_id=ctx.project_id).get(identity)
        if row:
            if row["kind"] == "working_memory" or row["kind"] in JOURNAL_KINDS and not is_owner(ctx, uow):
                return None
            if document_type(row) == kind:
                return "documents", row
        if kind == "material":
            return self.host.material_resource(ctx, identity, uow)
        if kind == "person":
            row = uow.repository("principals").get(identity)
            if row and row["kind"] == "human" and owner_may_act(uow.connection, identity, ctx.project_id):
                return "principals", row
        return None

    def _record(self, ctx, kind, identity, uow):
        table = next((table for table, item_type in self.resource_types.items() if item_type == kind), None)
        if table is None:
            return None
        if table == "action_logs":
            row = linked_action(ctx, uow, identity)
        elif table == "agent_profiles":
            entered = ctx.project_id is None or ctx.project_id in active_project_ids(uow.connection)
            row = uow.repository(table).get(identity) if entered else None
        else:
            row = uow.repository(table, project_id=ctx.project_id).get(identity)
            if row is None and table == "signoffs":
                row = self._signoff_elsewhere(ctx, identity, uow)
        return row and (table, row)

    def _signoff_elsewhere(self, ctx, identity, uow):
        """The Signoff from the scope of its review, if the caller may read it when it selects that scope."""
        registry = self.application.registry
        if not registry.known("signoffs_get"):
            return None
        descriptor = registry.get("signoffs_get")
        bound, only = _bound(self.application, ctx, uow)
        for project_id in [only] if bound else dict.fromkeys((ctx.project_id, None, *sorted(ctx.allowed_project_ids))):
            if project_id is not None and project_id not in ctx.allowed_project_ids:
                continue
            selected = replace(ctx, project_id=project_id, review_project_id=project_id)
            try:
                self.application.authorize(selected, descriptor, (), uow, namespace=namespace(project_id))
                view = descriptor.read(selected, {"signoff_id": identity}, InvocationOptions(), uow)["signoff"]
            except DomainError:
                continue
            if view["review_project_id"] == project_id:
                return uow.repository("signoffs", project_id=project_id).get(identity)
        return None

    def resolve(self, ctx, item, uow, builder=None, *, allow_busy=False):
        identity = item["id"]
        table, row = self.resource(ctx, item, uow)
        if table == "signoffs":
            # It is read, authorized and pinned where it is reviewed, whatever scope the caller has selected.
            ctx = replace(ctx, project_id=row["review_project_id"], review_project_id=row["review_project_id"])
        if table in VIEWED_HERE:
            self.authorize(ctx, VIEWED_HERE[table], uow)
            if table == "context_entities":
                view = {"label": row["label"], "url": row["url"]}
            else:
                profile = row.get("profile_json")
                named = profile.get("display_name") if isinstance(profile, dict) else None
                view = {"label": row.get("display_name") or named or row.get("name")}
            view["revision"] = row["revision"]
        else:
            view = self.related.get(ctx, uow, table, identity, builder, allow_busy=allow_busy)
        if builder:
            if table == "agent_profiles":
                pin(builder, ctx, "principals", identity, uow.repository("principals").get(identity))
            pin(builder, ctx, table, identity, row)
        metadata, material, revision, person = row.get("metadata_json", {}), classification(row, table), item_revision(row), {}
        subtype = material.get("material_type") or row.get("kind") or self.host.fallback_subtype(table, row)
        archived = bool(row.get("archived") or metadata.get("archived")
                        or table == "agent_profiles" and not self.host.current_agent(uow, row)
                        or table == "principals" and not row["active"])
        if item["type"] == "person":
            person = details(row, uow, project_id=ctx.project_id)
            if table == "principals":
                stored = uow.repository("project_person_details", project_id=ctx.project_id).get(identity)
                revision = stored and stored["revision"]
                if builder:
                    builder.expect(ref("project_person_details", identity, ctx.project_id), stored)
            person = {**person, **{key: metadata.get(key, "") for key in ("name", "role", "org", "about")},
                      "aka": metadata.get("aka", [])}
        return {**view, **item, **material, "revision": revision, "resource_type": table, "resource_id": identity, "subtype": subtype,
                "archived": archived, "raw_source": bool(metadata.get("raw_source") or row.get("kind") in RAW_KINDS),
                "summary": metadata.get("filer_summary") or metadata.get("summary", ""), "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at"), **person}

    def project_inventory_window(self, ctx, uow, *, kind, project_id, source_project_id, include_links, after, limit):
        """A page of ids and sort keys, newest first, that ``resolve`` still has to authorize one by one. ``after`` is the
        ``(updated_at, type, project_id, id)`` of the last one seen."""
        if kind != "agent":
            raise DomainError("operation_unavailable", f"Project inventory metadata is unavailable for {kind}")
        limit = max(1, min(int(limit), 100))
        source, values = "SELECT agent_id id, ? project_id, updated_at ts FROM agent_profiles", [source_project_id]
        if include_links:
            source += (" UNION ALL SELECT l.target_id, l.target_project_id, COALESCE(a.updated_at, a.created_at) FROM project_item_links l "
                       "JOIN agent_profiles a ON a.agent_id=l.target_id WHERE l.project_id=? AND l.target_type='agent'")
            values.append(project_id)
        where = ""
        if after is not None:
            ts, item_type, scope, identity = after
            where = "WHERE ts<? OR (ts=? AND (type, scope, id)>(?, ?, ?))"
            values += [ts, ts, item_type, scope or "", identity]
        found = uow.connection.execute(
            "SELECT * FROM (SELECT 'agent' type, scope, id, MAX(ts) ts FROM (SELECT COALESCE(project_id, '') scope, id, ts "
            f"FROM ({source})) GROUP BY scope, id) {where} ORDER BY ts DESC, scope, id LIMIT ?", (*values, limit + 1)).fetchall()
        return {"rows": [{"type": "agent", "id": row["id"], "project_id": row["scope"] or None, "updated_at": row["ts"]}
                         for row in found[:limit]], "has_more": len(found) > limit}

    def relationship_item(self, ctx, item, uow):
        table, row = self.resource(ctx, item, uow)
        return self.host.relationship_item(ctx, item, table, row, uow)

    def fingerprint(self, ctx, item, uow, builder=None):
        """The hash of what a review of the item is about. Reviews store it, so the content keeps its keys."""
        self.resolve(ctx, item, uow, builder)
        table, row = self.resource(ctx, item, uow)
        if table == "documents":
            store = self.documents.store
            document = store.view(row, uow)
            metadata = document["metadata"]
            content = {"content": document.get("body", document["content_hash"]),
                       **{key: metadata.get(key) for key in ("title", "source", "notes", "topic")}}
            if row["kind"] not in RAW_KINDS:
                content["description"] = {key: metadata.get(key) for key in DESCRIBED}
            if builder:
                file = store.file_ref(row["id"], row["path"], ctx.project_id)
                builder.targets[file] = ExpectedTarget(file, content_hash=document["content_hash"], exists=True)
            return canonical_hash(content)
        content = {key: value for key, value in row.items() if key not in NOT_CONTENT}
        if table == "signoffs":
            content.pop("change_set", None)  # binary, and ``payload_hash`` stands for it
        if self.host.fingerprint_content(ctx, table, row, content, uow):
            pass
        elif table == "principals":
            content["person"] = details(row, uow, project_id=ctx.project_id)
        elif table == "tasks":
            content["notes"] = rows(uow, "thread_messages", ctx.project_id, where="item_type='task' AND item_id=?", parameters=(row["id"],))
            content["responsibility"] = sorted((edge["role"], edge["to_type"], edge["to_id"]) for edge in rows(
                uow, "relationships", ctx.project_id, where="from_type='task' AND from_id=? AND role IN ('assigned_to','blocked_by')",
                parameters=(row["id"],)))
        elif table == "data_tables":
            content["rows"] = rows(uow, "data_rows", ctx.project_id, where="table_id=?", parameters=(row["id"],))
        if table in LABELLED:
            content["tags"] = item_labels(uow, row["project_id"], LABELLED[table], row["id"])
        return canonical_hash(content)


class RecordCandidates:
    """The ``ItemCandidates`` of the neutral records. The lookups of the ``extensions`` (``ItemContribution`` values) list their own
    kinds with an optional ``candidates(ctx, uow, kind)``."""

    def __init__(self, resource_types, host, extensions=()):
        if None in (resource_types, host):
            raise ValueError("Record candidates need the resource types and the lookup host")
        self.resource_types, self.host, self.extensions = resource_types, host, tuple(extensions)

    def candidates(self, ctx, uow, kind=None) -> Iterator[dict[str, str]]:
        for table, item_type in self.resource_types.items():
            if not self.host.include_candidate(ctx, table) or kind and kind != item_type:
                continue
            if table == "action_logs":
                found = linked_action_items(ctx, uow)
            elif table == "agent_profiles":
                # Every agent is global; resolution says which are current.
                found = (row["agent_id"] for row in uow.connection.execute("SELECT agent_id FROM agent_profiles"))
            else:
                found = (row.get("id", row.get("agent_id")) for row in rows(uow, table, ctx.project_id))
            for identity in found:
                yield {"type": item_type, "id": identity}
        for contribution in self.extensions:
            if (not kind or kind in contribution.kinds) and callable(getattr(contribution.lookup, "candidates", None)):
                yield from contribution.lookup.candidates(ctx, uow, kind)
        if not kind or kind in DOCUMENT_ITEMS:
            for row in rows(uow, "documents", ctx.project_id):
                item_type = document_type(row)
                if row["kind"] not in NOT_CANDIDATES and (not kind or kind == item_type):
                    yield {"type": item_type, "id": row["id"]}
        if not kind or kind == "person":
            owner = installation_owner_of(uow.connection)
            person = uow.repository("principals").get(owner) if owner and owner_may_act(uow.connection, owner, ctx.project_id) else None
            if person and person["kind"] == "human":
                yield {"type": "person", "id": person["id"]}
