"""The neutral item lookups: how a shared ``{"type", "id"}`` item is resolved, canonicalised, fingerprinted and enumerated,
with the private-source, availability and membership rules of the records every host has.

Registering these kinds with the ``ItemResolver`` grants nothing: ``resource`` keeps the owner-only journal, excluded
working-memory and active-member guards, ``resolve`` authorizes the domain's own read operation (``authorize_item_read``)
at the original read-check points, and ``fingerprint`` first performs that same authorized read. The dependencies are
explicit; nothing here constructs or reaches the Task service, and published shared Context readability grants none of
these private operational reads.

An ``agent`` item is a descriptive endpoint, not an assignment. A profile is read in Global and in any active selected
project; it is current only as an active supported global. Retired, inactive, unsupported-role and malformed profiles
resolve as archived, so the ``include_archived`` contract keeps them out of normal lists.

The host contributes the records and rules of its own integrations through ``LookupHost``: every method is required and
is called at one fixed point of the flow below. Nothing is discovered by attribute or module."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Any, Protocol

from qorqut_operations.actions.writeback import linked_action, linked_action_items
from qorqut_operations.application.plans import ref, rows
from qorqut_operations.project_lifecycle import active_project_ids
from qorqut_operations.contracts import DomainError, ExpectedTarget, InvocationOptions, canonical_hash
from qorqut_operations.items import authorize_item_read, item_revision
from qorqut_operations.records.references import _bound
from qorqut_operations.records.vocabulary import RAW_KINDS, document_type
from qorqut_operations.tags import item_labels

from qorqut_operations.documents.journal_access import JOURNAL_KINDS, is_owner
from qorqut_operations.project_lifecycle import installation_owner_of, owner_may_act
from qorqut_operations.documents.materials import classification
from qorqut_operations.documents.people import details

# Documents of these kinds are runtime or host-private records, never offered as relationship candidates.
NOT_CANDIDATES = {"working_memory", "email_message", "context_index", "context_map", "plan", "shared_instruction",
                  "shared_instructions", "legacy_agent_document", "legacy_request"}
# The resource tables whose labels live in the shared tag catalog, with the catalog's item type for each.
LABELLED = {"tasks": "task", "action_logs": "action"}


class LookupHost(Protocol):
    """The host's records and rules, each consulted at one fixed point of ``RecordItems`` and ``RecordCandidates``.

    ``material_resource`` is the host's own ``(table, row)`` for a ``material`` identity, or ``None``: called only for a
    material, after both document privacy checks and the document-kind match, and before the person-membership fallback.
    ``current_agent`` says whether a stored ``agent_profiles`` row is a current agent (only asked for that table).
    ``fallback_subtype`` is the subtype of a host row that names neither a material type nor a kind (asked lazily).
    ``relationship_item`` is the canonical relationship endpoint of the already resolved ``(table, row)``.
    ``fingerprint_content`` adds a host table's content to a fingerprint and returns whether it handled the table; an
    unhandled table reads nothing. ``include_candidate`` says whether a resource table is enumerated in this scope."""

    def material_resource(self, ctx, identity: str, uow) -> tuple[str, Mapping[str, Any]] | None: ...

    def current_agent(self, uow, row: Mapping[str, Any]) -> bool: ...

    def fallback_subtype(self, table: str, row: Mapping[str, Any]) -> str | None: ...

    def relationship_item(self, ctx, item: Mapping[str, Any], table: str, row: Mapping[str, Any], uow) -> Mapping[str, Any]: ...

    def fingerprint_content(self, ctx, table: str, row: Mapping[str, Any], content: dict[str, Any], uow) -> bool: ...

    def include_candidate(self, ctx, table: str) -> bool: ...


def agent_row(ctx, uow, identity):
    """The stored profile an ``agent`` item names in Global or in an active selected project."""
    if ctx.project_id is not None and ctx.project_id not in active_project_ids(uow.connection):
        return None
    return uow.repository("agent_profiles").get(identity)


def stored_profile(row):
    """The decoded stored profile, or an empty one when it is malformed (it then reads only as archived history)."""
    profile = row.get("profile_json")
    return profile if isinstance(profile, dict) else {}


def signoff_scope(application, ctx, uow, identity):
    """``(project_id, view)`` of the Signoff with this id in a review scope the caller may read, else ``None``.

    One Signoff is reviewed in one scope, a project or Global, and a note may cite one the caller may read in any of
    them, even from a Task in another project or in Global. Each candidate scope is judged as selecting it would be:
    the ``signoffs_get`` authority in that scope, then its visibility rules, and only a Signoff reviewed in exactly
    that scope counts. The caller's own scope is tried first, then Global, then its projects in order. A caller bound
    to one scope (an owner session, a delegated worker) is offered that one alone, and a Signoff outside the caller's
    reach is never named."""
    if not application.registry.known("signoffs_get"):
        return None
    bound, only = _bound(application, ctx, uow)
    candidates = [only] if bound else [ctx.project_id, None, *sorted(ctx.allowed_project_ids)]
    descriptor = application.registry.get("signoffs_get")
    for project_id in dict.fromkeys(candidates):
        if project_id is not None and project_id not in ctx.allowed_project_ids:
            continue
        selected = replace(ctx, project_id=project_id, review_project_id=project_id)
        try:
            application.authorize(selected, descriptor, (), uow,
                                  namespace="project:" + project_id if project_id else "global")
            view = descriptor.read(selected, {"signoff_id": identity}, InvocationOptions(), uow)["signoff"]
        except DomainError:
            continue
        if view["review_project_id"] == project_id:
            return project_id, view
    return None


class RecordItems:
    """``ItemLookup`` over the neutral records. ``related`` is the related-resource resolver, ``documents`` the document
    service (its store reads files and hashes), ``resource_types`` the ordered ``resource table -> item kind`` map of the
    host's record vocabulary and ``host`` its ``LookupHost``."""

    def __init__(self, application, documents, related, resource_types, host):
        if None in (application, documents, related, resource_types, host):
            raise ValueError("Record items need the Application, the document service, the related resources, "
                             "the resource types and the lookup host")
        self.application, self.documents, self.related = application, documents, related
        self.resource_types, self.host = resource_types, host

    def authorize(self, ctx, operation, uow):
        authorize_item_read(self.application, ctx, operation, uow)

    def resource(self, ctx, item, uow):
        kind, identity = item["type"], item["id"]
        if kind in {"person", "topic", "material"}:
            row = uow.repository("documents", project_id=ctx.project_id).get(identity)
            if row and row['kind'] in JOURNAL_KINDS and not is_owner(ctx, uow):
                raise DomainError('not_found', 'Context item does not exist in this project')
            if row and row['kind'] == 'working_memory':
                raise DomainError('not_found', 'Context item does not exist in this project')
            if row and document_type(row) == kind:
                return "documents", row
            if kind == "material":
                found = self.host.material_resource(ctx, identity, uow)
                if found: return found
            if kind == "person":
                row = uow.repository("principals").get(identity)
                if row and row["kind"] == "human" and owner_may_act(uow.connection, identity, ctx.project_id): return "principals", row
        else:
            table = next((key for key, value in self.resource_types.items() if value == kind), None)
            if table == "action_logs":
                # By action_id, authorized by membership.
                row = linked_action(ctx, uow, identity)
                if row: return table, row
            elif table == "agent_profiles":
                row = agent_row(ctx, uow, identity)
                if row: return table, row
            elif table == "signoffs":
                # The selected scope first, as before; a Signoff reviewed elsewhere is found in its own scope when the
                # caller may read it there (``signoff_scope``).
                row = uow.repository(table, project_id=ctx.project_id).get(identity)
                if row is None:
                    found = signoff_scope(self.application, ctx, uow, identity)
                    row = uow.repository(table, project_id=found[0]).get(identity) if found else None
                if row: return table, row
            elif table:
                row = uow.repository(table, project_id=ctx.project_id).get(identity)
                if row: return table, row
        raise DomainError("not_found", "Context item does not exist in this project")

    def resolve(self, ctx, item, uow, builder=None, *, allow_busy=False):
        table, row = self.resource(ctx, item, uow)
        if table == "signoffs":
            # The Signoff's own review scope is where it is read, authorized and pinned, whatever scope the caller has
            # selected: a note on a Task in one project may cite a Signoff reviewed in another or in Global.
            ctx = replace(ctx, project_id=row["review_project_id"], review_project_id=row["review_project_id"])
        if table == "context_entities":
            self.authorize(ctx, "context_items_get", uow)
            view = {"label": row["label"], "url": row["url"], "revision": row["revision"]}
        elif table in {"principals", "agent_profiles"}:
            self.authorize(ctx, "assignees_list" if table == "principals" else "agents_get", uow)
            view = {"label": row.get("display_name") or stored_profile(row).get("display_name") or row.get("name"), "revision": row["revision"]}
        else:
            view = self.related.get(ctx, uow, table, item["id"], builder, allow_busy=allow_busy)
        if builder:
            if table == "action_logs":
                # The action's true storage identity; a Global-stored action is a read-only Global reference.
                builder.expect(ref(table, row["id"], row["project_id"], None if row["project_id"] else "global"), row)
            elif table == "signoffs":
                # A Signoff is pinned in its review scope; a Global one is a read-only Global reference.
                builder.expect(ref(table, item["id"], ctx.project_id, None if ctx.project_id else "global"), row)
            elif table == "agent_profiles":
                # A global's principal and profile; inside a project plan the profile is a read-only ecosystem pin.
                builder.expect(ref("principals", item["id"], None), uow.repository("principals").get(item["id"]))
                builder.expect(ref(table, item["id"], None, "ecosystem" if ctx.project_id else None), row)
            else:
                builder.expect(ref(table, item["id"], None if table == "principals" else ctx.project_id), row)
        metadata = row.get("metadata_json", {})
        material = classification(row, table)
        subtype = material.get("material_type") or row.get("kind") or self.host.fallback_subtype(table, row)
        archived = bool(row.get("archived") or metadata.get("archived") or
                        (table == "agent_profiles" and not self.host.current_agent(uow, row)) or
                        (table == "principals" and not row["active"]))
        person = {}
        revision = item_revision(row)
        if item["type"] == "person":
            person = details(row, uow, project_id=ctx.project_id)
            if table == "principals":
                stored = uow.repository("project_person_details", project_id=ctx.project_id).get(item["id"])
                revision = stored["revision"] if stored else None
                if builder:
                    builder.expect(ref("project_person_details", item["id"], ctx.project_id), stored)
            person.update({key: metadata.get(key, "") for key in ("name", "role", "org", "about")})
            person["aka"] = metadata.get("aka", [])
        return {**view, **item, **material, "revision": revision, "resource_type": table, "resource_id": item["id"], "subtype": subtype,
                "archived": archived, "raw_source": bool(metadata.get("raw_source") or row.get("kind") in RAW_KINDS),
                "summary": metadata.get("filer_summary") or metadata.get("summary", ""), "created_at": row.get("created_at"), "updated_at": row.get("updated_at"), **person}

    def project_inventory_window(self, ctx, uow, *, kind, project_id, source_project_id, include_links,
                                 after, limit):
        """Bounded identity/sort metadata for the core ``agent`` contribution of a Project inventory.

        Only identifiers, their scope and the profile's source timestamp are selected. The ordinary
        authorized ``resolve`` remains the only way this identity becomes an item; selecting metadata grants nothing.
        """
        if kind != "agent":
            raise DomainError("operation_unavailable", f"Project inventory metadata is unavailable for {kind}")
        limit = max(1, min(int(limit), 100))
        # A Global agent is readable inside an active project by the ordinary agent lookup; it keeps the source's
        # canonical project scope, or none for the Global source.
        sql = "SELECT agent_id id,? project_id,updated_at ts FROM agent_profiles"
        values = [source_project_id]
        if include_links:
            sql += (" UNION ALL SELECT l.target_id id,l.target_project_id project_id,"
                    "COALESCE(a.updated_at,a.created_at) ts FROM project_item_links l "
                    "JOIN agent_profiles a ON a.agent_id=l.target_id "
                    "WHERE l.project_id=? AND l.target_type='agent'")
            values += [project_id]
        grouped = ("SELECT type,scope,id,MAX(ts) ts FROM ("
                   + "SELECT 'agent' type,COALESCE(project_id,'') scope,id,ts FROM (" + sql + ") metadata"
                   + ") GROUP BY type,scope,id")
        where = ""
        if after is not None:
            ts, kind_name, after_scope, identity = after
            after_scope = "" if after_scope is None else after_scope
            where = " WHERE (ts<? OR (ts=? AND (type>? OR (type=? AND (scope>? OR (scope=? AND id>?))))))"
            values += [ts, ts, kind_name, kind_name, after_scope, after_scope, identity]
        rows = [dict(row) for row in uow.connection.execute(
            f"SELECT * FROM ({grouped}){where} ORDER BY ts DESC,type ASC,scope ASC,id ASC LIMIT ?",
            [*values, limit + 1])]
        result = [{"type": "agent", "id": row["id"],
                   "project_id": None if row["scope"] in (None, "") else row["scope"],
                   "updated_at": row["ts"]} for row in rows[:limit]]
        return {"rows": result, "has_more": len(rows) > limit}

    def relationship_item(self, ctx, item, uow):
        table, row = self.resource(ctx, item, uow)
        return self.host.relationship_item(ctx, item, table, row, uow)

    def fingerprint(self, ctx, item, uow, builder=None):
        self.resolve(ctx, item, uow, builder)
        table, row = self.resource(ctx, item, uow)
        if table == "documents":
            store = self.documents.store
            document = store.view(row, uow)
            metadata = document["metadata"]
            content = {"content": document.get("body", document["content_hash"]),
                "title": metadata.get("title"), "source": metadata.get("source"),
                "notes": metadata.get("notes"), "topic": metadata.get("topic")}
            if row["kind"] not in RAW_KINDS:
                content["description"] = {key: metadata.get(key) for key in ("name", "summary", "filer_summary", "filer_evidence", "about", "aka", "org", "role", "material_type", "affiliation", "contact")}
            if builder:
                file = store.file_ref(row["id"], row["path"], ctx.project_id)
                builder.targets[file] = ExpectedTarget(file, content_hash=document["content_hash"], exists=True)
            return canonical_hash(content)
        # Review decisions and their counters are intentionally excluded from content.
        content = {key: value for key, value in row.items() if key not in {"revision", "created_at", "updated_at", "sequence", "assignees_json", "pending_signoff_id"}}
        if table == "signoffs":
            # payload_hash already identifies the immutable binary prepared proposal.
            content.pop("change_set", None)
        if self.host.fingerprint_content(ctx, table, row, content, uow):
            pass
        elif table == "principals":
            content["person"] = details(row, uow, project_id=ctx.project_id)
        elif table == "tasks":
            content["notes"] = rows(uow, "thread_messages", ctx.project_id, where="item_type='task' AND item_id=?", parameters=(row["id"],))
            content["responsibility"] = sorted((edge["role"], edge["to_type"], edge["to_id"]) for edge in rows(uow, "relationships", ctx.project_id,
                where="from_type='task' AND from_id=? AND role IN ('assigned_to','blocked_by')", parameters=(row["id"],)))
        elif table == "data_tables":
            content["rows"] = rows(uow, "data_rows", ctx.project_id, where="table_id=?", parameters=(row["id"],))
        if table in LABELLED:
            content["tags"] = item_labels(uow, row["project_id"], LABELLED[table], row["id"])
        return canonical_hash(content)


class RecordCandidates:
    """``ItemCandidates``: enumeration in v1's order (resource tables, then documents, then human members). Listing a
    candidate grants nothing; the relationship service resolves each one before it exposes any detail. A selected extension's
    lookup that enumerates its own kinds (``candidates(ctx, uow, kind)``) is listed after the resource tables.
    ``resource_types`` is the same ordered map as the lookup's and ``host`` its ``LookupHost`` (``include_candidate``)."""

    def __init__(self, resource_types, host, extensions=()):
        if None in (resource_types, host):
            raise ValueError("Record candidates need the resource types and the lookup host")
        self.resource_types, self.host, self.extensions = resource_types, host, tuple(extensions)

    def candidates(self, ctx, uow, kind=None) -> Iterator[dict[str, str]]:
        for table, item_type in self.resource_types.items():
            if not self.host.include_candidate(ctx, table): continue
            if kind and kind != item_type: continue
            if table == "action_logs":
                for identity in linked_action_items(ctx, uow):
                    yield {"type": item_type, "id": identity}
                continue
            if table == "agent_profiles":
                # A project's own historical rows, then every global's; resolution says which are current.
                for project in ([ctx.project_id] if ctx.project_id is None else [ctx.project_id, None]):
                    for row in rows(uow, table, project):
                        yield {"type": item_type, "id": row["agent_id"]}
                continue
            for row in rows(uow, table, ctx.project_id):
                yield {"type": item_type, "id": row.get("id", row.get("agent_id"))}
        for contribution in self.extensions:
            if (not kind or kind in contribution.kinds) and callable(getattr(contribution.lookup, "candidates", None)):
                yield from contribution.lookup.candidates(ctx, uow, kind)
        if not kind or kind in {"person", "topic", "material"}:
            for row in rows(uow, "documents", ctx.project_id):
                if row["kind"] in NOT_CANDIDATES: continue
                item_type = document_type(row)
                if not kind or kind == item_type: yield {"type": item_type, "id": row["id"]}
        if not kind or kind == "person":
            owner = installation_owner_of(uow.connection)
            principal = uow.repository("principals").get(owner) if owner and owner_may_act(uow.connection, owner, ctx.project_id) else None
            if principal and principal["kind"] == "human": yield {"type": "person", "id": principal["id"]}
