from __future__ import annotations

from dataclasses import dataclass, replace
from functools import partial
import json
import secrets
import string
from typing import Any, Callable, Protocol

from qorqut_operations.application.plans import PlanBuilder, apply_records
from qorqut_operations.contracts import DomainError, ExpectedTarget, canonical_hash, plain

from ... import Conflict, ContextError, graph_edits as library, personal
from ...git_store import CONFIG_PATH
from ...schema import GRAPH_KINDS, encode, matches, record_path, refuse, sha256, value_key
from ..queue.operations import EXECUTION_FACTS, INPUT_OUTPUT, closed
from ..queue.queue import input_view, lookup, require, scope_of
from . import binding as bindings

ID_SCHEMA = {"type": "string", "pattern": "^[a-z0-9]{5}$"}
COMMIT_SCHEMA = {"type": "string", "pattern": "^([0-9a-f]{40}|[0-9a-f]{64})$"}
TEXT_SCHEMA = {"type": "string", "minLength": 1}
_REFERENCES = {"type": "array", "items": {"type": "string", "pattern": "^(self|[0-9a-f]{40}|[0-9a-f]{64})$"}}
_CITATIONS = {**_REFERENCES, "minItems": 1, "maxItems": 15}
_FIELDS = {"id": ID_SCHEMA, "summary": {"type": "string"}, "attributes": {"type": "object", "additionalProperties": {
    "type": "array", "items": {"type": ["string", "number", "boolean"]}}}}
NODE_SCHEMA = closed(**_FIELDS)
EDGE_SCHEMA = closed(**_FIELDS, from_id=ID_SCHEMA, to_id=ID_SCHEMA)
_UNAVAILABLE = partial(DomainError, "operation_unavailable", retryable=True)


def put_operation(verb, record):
    return closed(op={"const": verb}, record=record, explanation=TEXT_SCHEMA, citations=_CITATIONS,
                  support_after=_REFERENCES)


def remove_operation(verb):
    return closed(op={"const": verb}, id=ID_SCHEMA, explanation=TEXT_SCHEMA, citations=_CITATIONS)


PLAN_SCHEMA = closed(format={"const": library.FORMAT}, expected_revision=COMMIT_SCHEMA, rationale=TEXT_SCHEMA, operations={
    "type": "array", "minItems": 1, "items": {"oneOf": [
        put_operation("put_node", NODE_SCHEMA), put_operation("put_edge", EDGE_SCHEMA),
        *map(remove_operation, ("remove_node", "remove_edge"))]}})
OUTPUT_SCHEMA = closed(input=INPUT_OUTPUT, execution=EXECUTION_FACTS)

CONFLICTS = {
    "unpublished_base": "the edit's base is not in the published Context history",
    "configuration": "the Context configuration changed",
    "record_changed": "a node or edge this edit changes or removes was changed",
    "id_taken": "an ID this edit creates has been used",
    "endpoint_removed": "a node an edge of this edit points at was removed",
    "incident_edge": "an edge now points at a node this edit removes",
    "source_removed": "a source this edit cites or keeps as support was removed",
    "field_changed": "a field or the support of the owner's record that this edit changes was also changed"}
PERSONAL_OPERATION = "personal_set"


def random_id() -> str:
    return "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(5))


class GraphEditRefused(Exception):
    """A queued edit may not run now; ``phase`` is ``authority`` or ``integrity``."""

    def __init__(self, code: str, message: str, phase: str = "authority"):
        super().__init__(message)
        self.code, self.phase = code, phase


class MergeConflict(Exception):
    """``code`` is a key of ``CONFLICTS``."""

    def __init__(self, code: str):
        super().__init__(CONFLICTS[code])
        self.code = code


class SnapshotSource(Protocol):
    def snapshot(self): ...

    def pending(self): ...


@dataclass(frozen=True)
class GraphEditPorts:
    context: SnapshotSource
    source_bytes: int = 256 * 1024
    supervised_pipeline: Any = None

    def __post_init__(self):
        if type(self.source_bytes) is not int or self.source_bytes < 1:
            raise ValueError("The graph-edit source bound is a positive number of bytes")
        if self.supervised_pipeline is not None and not all(
                callable(getattr(self.supervised_pipeline, name, None)) for name in ("preview_supervised", "submit_supervised")):
            raise ValueError("The supervised pipeline must provide preview_supervised and submit_supervised")


def normalized(plan, source_bytes):
    try:
        plan = library.normalize(plan)
        content = library.canonical(plan)
    except ContextError as error:
        raise DomainError("conflict" if isinstance(error, Conflict) else "validation_error", str(error)) from None
    require(len(content) <= source_bytes, f"The graph edit exceeds the configured source limit of {source_bytes} bytes")
    return plan, content.decode(), sha256(content)


def _subject(item):
    return (library.kind(item["op"]), library.object_id(item)) if "op" in item else (item["kind"], item["id"])


def _ends(edge):
    return edge["from_id"], edge["to_id"]


def first_creations(snapshot, wanted: set) -> dict:
    found = {}
    for event_id, event in snapshot.events.items():
        if len(found) == len(wanted):
            break
        for change in event["changes"]:
            if _subject(change) in wanted:
                context = event.get("record_context")
                found.setdefault(_subject(change), {
                    "event_id": event_id, "operation": change["operation"],
                    "scope": context.get("scope") if isinstance(context, dict) else None})
    return found


def ownership_of(first: dict | None, registered: Callable[[str], bool]) -> dict:
    """Who owns a published object: the scope its creation recorded, never what a later change says."""
    event_id, scope = first and first["event_id"], first and first["scope"]
    if first and first["operation"] == "add" and isinstance(scope, dict):
        project_id = scope.get("project_id")
        if scope == {"kind": "global"} or (isinstance(project_id, str) and scope == scope_of(project_id)
                                           and registered(project_id)):
            return {"state": "recorded", "event_id": event_id, "scope": scope}
    return {"state": "unknown", "event_id": event_id, "scope": None}


def targets_of(plan, snapshot, admission, registered):
    """The evidence frozen at preparation: what the plan changes, and as references the ends of its edges and the
    subjects of its notes, before and after, each with its owner. A new object belongs to ``admission``."""
    subjects, created, unattached = {}, set(), set()

    def touch(key, role, change=None):
        entry = subjects.setdefault(key, {"kind": key[0], "id": key[1], "change": "reference", "roles": set()})
        entry["roles"].add(role)
        entry["change"] = change or entry["change"]

    for operation in plan["operations"]:
        kind, target = key = _subject(operation)
        current, record = snapshot.records(kind).get(target), operation.get("record")
        require(record or current, f"{operation['op']} requires a current {kind}: {target}")
        if not current:
            require(target not in snapshot.used_ids,
                    f"Object ID {target} is already reserved or has been published before", "conflict")
            created.add(key)
        touch(key, "target", "remove" if not record else "update" if current else "create")
        for version in filter(None, (current, record)):
            for end in _ends(version) if kind == "edge" else ():
                touch(("node", end), "endpoint")
            for link in version["objects"] if kind == "note" else ():
                touch(_subject(link), "subject")
            if kind == "note" and not version["objects"]:
                unattached.add(key)
    first = first_creations(snapshot, set(subjects) - created)
    return [{**entry, "roles": sorted(entry["roles"]), "ownership":
             {"state": "new", "event_id": None, "scope": scope_of(admission)} if key in created
             else ownership_of(first.get(key), registered),
             **({"unattached": key in unattached} if key[0] == "note" else {})} for key, entry in sorted(subjects.items())]


def analyze(plan, snapshot, admission, registered):
    targets = targets_of(plan, snapshot, admission, registered)
    graph = {kind: dict(snapshot.objects(kind)) for kind in GRAPH_KINDS}
    for operation in plan["operations"]:
        kind, target = _subject(operation)
        graph[kind][target] = operation.get("record")
    for edge in filter(None, graph["edge"].values()):
        for end in _ends(edge):
            require(graph["node"].get(end), f"Edge {edge['id']} would point at node {end}, which is not in the resulting "
                    "graph; account for every incident edge explicitly")
    return targets


def _between(snapshot, base, commits):
    """The events of ``commits`` (event ID to commit) that were published after ``base``, each with its commit."""
    earlier = snapshot.git.event_commits(base)
    return [(snapshot.events[event_id], commit) for event_id, commit in commits.items() if event_id not in earlier]


def _changes(event):
    return set(map(_subject, event["changes"]))


def rebase_conflict(plan: dict, targets: list[dict], snapshot, *, merge: tuple | None = None) -> str | None:
    """The key of ``CONFLICTS`` that keeps a plan from running on the newer head ``snapshot``, or None.

    ``targets`` is the evidence of the plan at its base. A change to the subject ``merge`` is left to ``plan_on``.
    """
    base = plan["expected_revision"]
    if base == snapshot.revision:
        return None
    git = snapshot.git
    try:
        git.run("merge-base", "--is-ancestor", base, snapshot.revision)
    except ContextError:
        return "unpublished_base"
    if git.read(base, [CONFIG_PATH])[CONFIG_PATH] != snapshot.files.get(CONFIG_PATH):
        return "configuration"
    later = [event for event, _ in _between(snapshot, base, snapshot.event_commits)]
    changed = set().union(*map(_changes, later))
    created = {_subject(item) for item in targets if item["change"] == "create"}
    operations = {_subject(operation): operation for operation in plan["operations"]}
    for key in sorted(operations):
        if key in created and (key in changed or key[1] in snapshot.used_ids):
            return "id_taken"
        if key not in created and key in changed and key != merge:
            return "record_changed"
    if any("endpoint" in item["roles"] and _subject(item) not in operations and item["id"] not in snapshot.nodes
           for item in targets):
        return "endpoint_removed"
    removed = {operation["id"] for operation in operations.values() if operation["op"] == "remove_node"}
    if any(removed.intersection(_ends(edge)) and ("edge", edge["id"]) not in operations for edge in snapshot.edges.values()):
        return "incident_edge"
    withdrawn = {event["source"]["id"] for event in later if event["operation"] == "remove"}
    evidence = {ref for operation in operations.values()
                for ref in (*operation["citations"], *operation.get("support_after", ()))}
    if any(ref in snapshot.by_commit and snapshot.by_commit[ref]["source"]["id"] in withdrawn for ref in evidence):
        return "source_removed"
    return None


def _mergeable(plan, attribution):
    """The one operation of a ``personal_set``, the only edit whose record may have changed since its base."""
    operation, *others = plan["operations"]
    named = isinstance(attribution, dict) and attribution.get("operation") == PERSONAL_OPERATION
    return operation if named and not others and operation["op"] == "put_node" else None


def _state(snapshot, revision, key):
    content, support = snapshot.git.read(revision, [record_path(*key)])[record_path(*key)], []
    for event_id, commit in snapshot.git.event_commits(revision).items():
        for change in snapshot.events[event_id]["changes"]:
            if _subject(change) == key:
                support = snapshot.resolve_refs(change["support_after"], commit)
    return content and json.loads(content), support


def _same(left, right):
    return encode(left) == encode(right)


def _folded(name):
    return " ".join(name.split()).casefold()


def merged_put(operation: dict, base: tuple, head: tuple) -> dict:
    """The put that was planned on the ``base`` (record, support) as a put on the ``head`` one, field by field."""
    (before, before_support), (after, after_support) = base, head
    if before is None or after is None:
        raise MergeConflict("record_changed")
    planned, attributes, summary = operation["record"], dict(after["attributes"]), after["summary"]
    wanted = operation["support_after"]
    added = [ref for ref in wanted if ref not in before_support]
    dropped = set(before_support) - set(wanted)
    clash = bool((set(after_support) ^ set(before_support)) & {*added, *dropped})
    if not _same(planned["summary"], before["summary"]):
        clash |= not _same(summary, before["summary"])
        summary = planned["summary"]
    for name in sorted({*before["attributes"], *planned["attributes"]}):
        mine, theirs, was = (record["attributes"].get(name) for record in (planned, after, before))
        if not _same(mine, was):
            # Another spelling of the name on the head is the same attribute, written concurrently.
            clash |= not _same(theirs, was) or any(
                other != name and _folded(other) == name.casefold() for other in after["attributes"])
            attributes[name] = mine
    if clash:
        raise MergeConflict("field_changed")
    return {**operation, "support_after": [ref for ref in after_support if ref not in dropped] + added, "record": {
        "id": after["id"], "summary": summary,
        "attributes": {name: values for name, values in attributes.items() if values is not None}}}


def _after_removals(operation, base, records, removals):
    """The put and its base as if the removals that were queued before it had already been published.

    ``records`` are the ``(event ID, record)`` states since the base, and ``removals`` maps a folded attribute name to the
    ``events`` that may have changed it and the hashes of the ``values`` to remove (none: the whole attribute).
    """
    def held(record, name):
        found = [item for item in record["attributes"].items() if _folded(item[0]) == name]
        if len(found) > 1:
            raise MergeConflict("field_changed")
        return found[0] if found else (None, None)

    record, support = base
    before, planned = dict(record["attributes"]), dict(operation["record"]["attributes"])
    for name, request in removals.items():
        first = last = held(record, name)
        for event_id, later in records:
            if later is None:
                raise MergeConflict("record_changed")
            now = held(later, name)
            if event_id not in request["events"] and not _same(now, last):
                raise MergeConflict("field_changed")
            last = now
        if _same(first, last):
            continue
        for attributes in (before, planned):
            attributes.pop(first[0], None)
        actual, values = last
        if actual is not None:
            before[actual], selected = values, request["values"]
            kept = [value for value in values if selected and canonical_hash(value_key(value)) not in selected]
            if kept:
                planned[actual] = kept
    return {**operation, "record": {**operation["record"], "attributes": planned}}, ({**record, "attributes": before}, support)


def plan_on(plan: dict, attribution: dict, revision: str, snapshot) -> dict:
    """The plan a queued edit runs on ``revision``, always the same for the same stored plan and revision.

    ``snapshot`` is any published one whose history holds ``revision``. Only a ``personal_set`` whose record changed since
    its base gets another operation, or a ``MergeConflict``.
    """
    base, operation = plan["expected_revision"], _mergeable(plan, attribution)
    if revision == base:
        return plan
    changes = {"expected_revision": revision}
    key = operation and _subject(operation)
    events = operation and [(event, commit) for event, commit in _between(
        snapshot, base, snapshot.git.event_commits(revision)) if key in _changes(event)]
    if events:
        before, removals = _state(snapshot, base, key), attribution.get("pending_removals")
        if removals:
            records = [(event["id"], _state(snapshot, commit, key)[0]) for event, commit in events]
            operation, before = _after_removals(operation, before, records, removals)
        changes["operations"] = [merged_put(operation, before, _state(snapshot, revision, key))]
    return library.normalize({**plan, **changes})


def on_head(plan: dict, snapshot, attribution: dict | None = None) -> dict:
    return plan_on(plan, attribution or {}, snapshot.revision, snapshot)


def namespaces(targets: list[dict], admission: str | None) -> set:
    """The projects, None for Global, whose authority an edit needs. An unknown owner needs the Global one."""
    return {admission, *((item["ownership"]["scope"] or {}).get("project_id") for item in targets
                         if item["ownership"]["state"] != "new")}


def namespace_name(project_id: str | None) -> str:
    return "global" if project_id is None else f"project:{project_id}"


def _registered(uow):
    return lambda project_id: uow.repository("projects").get(project_id) is not None


class GraphEditAuthority:
    """``roles`` may edit the Context; ``coordinator(uow)`` gives the one agent that may edit the owner's profile."""

    def __init__(self, application, *, roles, name: str = "context_edit", coordinator=None):
        self.application, self.roles, self.name, self.coordinator = application, frozenset(roles), name, coordinator

    @property
    def descriptor(self):
        return self.application.registry.get(self.name)

    def check_personal(self, uow, ctx, snapshot, plan):
        try:
            affected = personal.edits_profile(snapshot, plan)
        except ContextError as error:
            raise DomainError("validation_error", str(error)) from error
        require(not affected or ctx.principal_kind == "agent" and self.coordinator is not None
                and ctx.principal_id == self.coordinator(uow),
                "Only the configured Ordubashy may maintain personal context", "forbidden")

    @staticmethod
    def with_delegation(ctx, delegation: dict | None):
        require(delegation is None, "This graph edit was queued by a delegated worker, and delegation no longer exists",
                "forbidden")
        return ctx

    def caller(self, uow, attribution: dict, project_id: str | None):
        ctx = self.application.policy.context_for(attribution["principal_id"], project_id=project_id,
                                                  review_project_id=None, uow=uow)
        require(ctx.principal_kind == attribution["principal_kind"],
                "The principal's kind changed since the edit was queued", "invalid_principal")
        return self.with_delegation(ctx, attribution.get("delegation"))

    def _owner(self, ctx, uow) -> bool:
        owner = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
        return bool(owner) and owner[0] == ctx.principal_id

    def _namespace(self, ctx, uow, arguments=None) -> None:
        if ctx.principal_kind == "agent":
            require(getattr(ctx.role_artifact_ref, "id", None) in self.roles, "This role cannot edit the context base",
                    "forbidden")
        else:
            _require_actor(ctx)
            require(self._owner(ctx, uow), "Only the installation owner may edit the context base", "forbidden")
        self.application.authorize(ctx, self.descriptor, (), uow, namespace=namespace_name(ctx.project_id),
                                   arguments=arguments)

    def check(self, uow, ctx, needed: set, arguments=None) -> None:
        self._namespace(ctx, uow, arguments)
        others = needed - {ctx.project_id} if ctx.principal_kind != "human" else ()
        for project_id in sorted(others, key=lambda item: item or ""):
            other = self.application.policy.refresh_context(replace(ctx, project_id=project_id), uow)
            # A registration may resolve to another namespace than the one asked for.
            require(other.project_id == project_id, "The agent's registration has no authority in the namespace of an object "
                    "this edit changes", "forbidden")
            self._namespace(other, uow, arguments)

    def recheck(self, uow, binding: dict, snapshot) -> dict:
        attribution, project_id = binding["attribution"], binding["project_id"]
        try:
            stored = library.normalize(binding["plan"])
        except ContextError as error:
            raise GraphEditRefused("edit_invalid", f"The stored edit is not a valid plan: {error}", "integrity") from None
        own = _mergeable(stored, attribution)
        merge = _subject(own) if own and own["record"]["id"] == snapshot.personal_context_node else None
        conflict = rebase_conflict(stored, binding["targets"], snapshot, merge=merge)
        try:
            plan = None if conflict else plan_on(stored, attribution, snapshot.revision, snapshot)
        except MergeConflict as error:
            conflict = error.code
        if conflict:
            raise GraphEditRefused("stale_base", f"The published Context moved from the edit's base "
                                   f"{binding['expected_revision']} to {snapshot.revision} and {CONFLICTS[conflict]} since. "
                                   "Read the Context again and submit a newly reviewed plan")
        try:
            targets = analyze(plan, snapshot, project_id, _registered(uow))
        except (ContextError, DomainError) as error:
            raise GraphEditRefused("edit_invalid", "The edit no longer fits the published Context: "
                                   f"{getattr(error, 'message', error)}", "integrity") from None
        if targets != binding["targets"]:
            raise GraphEditRefused("targets_changed", "The edit's target ownership no longer matches the evidence frozen at "
                                   "preparation; discard it and submit a newly reviewed plan", "integrity")
        try:
            caller = self.caller(uow, attribution, project_id)
            self.check_personal(uow, caller, snapshot, plan)
            if attribution.get("operation") == PERSONAL_OPERATION:
                self.application.authorize(caller, self.application.registry.get(PERSONAL_OPERATION), (), uow,
                                           namespace=namespace_name(caller.project_id))
            self.check(uow, caller, namespaces(targets, project_id), {"edit": binding["plan"]})
        except DomainError as error:
            raise GraphEditRefused("authority_revoked", "The original caller no longer holds the authority this edit needs: "
                                   f"{error.message}") from None
        return plan


def _require_actor(ctx):
    require(ctx.principal_kind in ("agent", "human"),
            "Only an owner or an authorized context role may edit the context base", "forbidden")


class GraphEdits:
    def __init__(self, application, ports: GraphEditPorts, *, roles, id_source: Callable[[], str] | None = None,
                 coordinator=None):
        if not isinstance(ports, GraphEditPorts):
            raise TypeError("Graph edits need the typed GraphEditPorts")
        self.ports, self.authority = ports, GraphEditAuthority(application, roles=roles, coordinator=coordinator)
        self._new_id = id_source or random_id

    def _head(self):
        with refuse((ContextError, OSError, KeyError, ValueError), "The published Context cannot be read now", _UNAVAILABLE):
            return self.ports.context.snapshot()

    def _pending_ids(self) -> set:
        with (refuse((ContextError, OSError), "The pending Context state cannot be read now", _UNAVAILABLE),
              refuse(Conflict, "The Context writer is busy; retry the edit", partial(DomainError, "busy", retryable=True))):
            job = self.ports.context.pending()
        return {job["id"], *job.get("reserved_ids", ())} if job else set()

    _actor, _registered = staticmethod(_require_actor), staticmethod(_registered)

    def _evidence(self, uow, plan: dict, admission: str | None, analyze=analyze) -> tuple[Any, list[dict]]:
        snapshot, base = self._head(), plan["expected_revision"]
        require(snapshot.revision == base, "The published Context is no longer at this edit's expected_revision; read it again "
                "and submit a newly reviewed plan", "conflict",
                details={"expected_revision": base, "published_revision": snapshot.revision})
        return snapshot, analyze(plan, snapshot, admission, _registered(uow))

    def _taken(self, uow, snapshot):
        return bindings.taken_event_ids(uow) | set(snapshot.used_ids) | self._pending_ids()

    def _reserve(self, uow, snapshot, plan: dict) -> str:
        taken = self._taken(uow, snapshot) | library.object_ids(plan)
        for _ in range(1024):
            candidate = self._new_id()
            if matches("[a-z0-9]{5}", candidate) and candidate not in taken:
                return candidate
        raise DomainError("conflict", "Could not reserve an unused Context event ID; try again", retryable=True)

    def prepare(self, ctx, arguments: dict, options, uow, clock, *, operation: str = "context_edit", edit: dict | None = None,
                title: str = "Context Graph Edit", pending_removals=None):
        """Plan the admission of an edit. ``edit`` is a plan that ``operation`` derived from its own ``arguments``, which
        are otherwise a ``context_edit``'s; ``pending_removals`` is described at ``_after_removals``."""
        _require_actor(ctx)
        plan, content, digest = normalized(arguments["edit"] if edit is None else edit, self.ports.source_bytes)
        admission, caller = ctx.project_id, self.application_context(ctx, uow)
        snapshot, targets = self._evidence(uow, plan, admission)
        self.authority.check_personal(uow, caller, snapshot, plan)
        self.authority.check(uow, caller, namespaces(targets, admission), arguments if edit is None else {"edit": plan})
        builder = PlanBuilder(ctx, operation, arguments, title, clock=clock, namespace=namespace_name(admission),
                              affected_scope=scope_of(admission))
        attribution = {**self.attribution(ctx, uow, admission, operation),
                       **({"pending_removals": pending_removals} if pending_removals else {})}
        bindings.admit(builder, uow, plan=plan, content=content, plan_digest=digest, attribution=attribution, targets=targets,
                       reserved_event_id=self._reserve(uow, snapshot, plan), project_id=admission,
                       max_content_bytes=self.ports.source_bytes)
        builder.effects.append("The published Context is not changed now. In queue order the driver rechecks your current authority "
                               "and that nothing this plan depends on changed since its base, then publishes exactly this plan as "
                               "one event on the published head, with no model.")
        return builder.build()

    @staticmethod
    def attribution(ctx, uow, admission, operation: str = "context_edit") -> dict:
        actor = uow.connection.execute("SELECT display_name FROM principals WHERE id=?", (ctx.principal_id,)).fetchone()
        return {"principal_id": ctx.principal_id, "principal_kind": ctx.principal_kind, "display_name": actor and actor[0],
                "agent_id": ctx.agent_id, "role_id": getattr(ctx.role_artifact_ref, "id", None), "project_id": admission,
                "operation": operation, "delegation": None}

    def application_context(self, ctx, uow):
        return self.authority.application.policy.refresh_context(ctx, uow)

    @staticmethod
    def _pair(plan) -> tuple[dict, dict]:
        changes = tuple(plan.changes)
        exactly = "A prepared graph edit is exactly its binding and its queue input"
        require(len(changes) == 2, exactly, "invalid_plan")
        resources = [change.resource for change in changes]
        identity, project_id = resources[0].resource_id, resources[0].project_id
        require([(item.resource_type, item.resource_id, item.project_id, item.namespace) for item in resources]
                == [(table, identity, project_id, None) for table in ("context_graph_edits", "context_inputs")]
                and all((change.kind, change.action, change.operation_name) == ("record", "insert", None) for change in changes)
                and list(plan.expected_targets) == [ExpectedTarget(item, exists=False) for item in resources],
                exactly + ", both new", "invalid_plan")
        companion, queued = (plain(change.values) for change in changes)
        require(companion.get("input_id") == queued.get("id") == identity and queued.get("project_id") == project_id,
                "A prepared graph edit's binding and queue input must share one new identity and scope", "invalid_plan")
        return companion, queued

    def apply(self, ctx, plan, uow) -> dict:
        _require_actor(ctx)
        companion, queued = self._pair(plan)
        stored, attribution, event_id = (companion[name] for name in ("plan_json", "attribution_json", "reserved_event_id"))
        require((attribution["principal_id"], attribution["principal_kind"], attribution.get("delegation"))
                == (ctx.principal_id, ctx.principal_kind, None),
                "A prepared graph edit belongs to the caller that prepared it", "forbidden")
        fresh, content, digest = normalized(stored, self.ports.source_bytes)
        require((fresh, digest, content) == (stored, companion["plan_digest"], queued["payload_json"]["content"]),
                "The prepared graph edit no longer matches its plan", "revision_conflict")
        bindings.check_relation(stored, content, digest, event_id, companion["expected_revision"], attribution,
                                queued["submitted_by"], companion["targets_json"])
        admission = queued["project_id"]
        require(admission == ctx.project_id, "A graph edit is queued in the caller's selected scope", "forbidden")
        snapshot, targets = self._evidence(uow, fresh, admission)
        require(targets == companion["targets_json"],
                "The objects this edit changes were re-owned or removed since preparation", "revision_conflict")
        caller = self.application_context(ctx, uow)
        self.authority.check_personal(uow, caller, snapshot, fresh)
        self.authority.check(uow, caller, namespaces(targets, admission),
                             plan.arguments if plan.operation_name == self.authority.name else {"edit": fresh})
        require(event_id not in self._taken(uow, snapshot),
                "The reserved Context event ID is no longer available; prepare the edit again", "conflict")
        apply_records(ctx, plan, uow)
        row = lookup(uow, admission, queued["id"])
        facts = bindings.execution_facts(bindings.load(uow, row["id"]))
        return {"input": input_view(row, execution=facts), "execution": facts}
