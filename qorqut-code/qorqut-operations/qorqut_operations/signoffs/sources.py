"""Which Tasks and records wait for an answer of the owner: links from a pending Signoff to its sources. They revise neither end."""

from dataclasses import replace
import json

from qorqut_operations.application.plans import UUID, PlanBuilder, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.records.locate import marks, namespace
from qorqut_operations.records.references import Ref, References
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec
from qorqut_operations.tasks import scope
from .about import TABLE as ABOUT_TABLE
from .lookup import LOCATED
from .ports import ABSENT
from .prefix import SIGNOFF_ID, complete_signoff_id
from .reports import clock_triggers, named

TABLE = "signoff_source_links"
BRIEF_SUBMIT = "brief_submit"  # the retired operation of the private briefs, which not every reader of a source may see
SOURCE = named(type={"enum": ["task", "table", "project", "reference"]})
SCOPE = scope.SCOPE
# What the operations on Signoffs share.
COMMON = {**scope.COMMON, "supports_signoff": False,
          "resolve_namespace": lambda ctx, args: namespace(None if args.get("scope") == "global" else ctx.project_id or "")}
SCHEMA = (
    """CREATE TABLE signoff_source_links (
 id TEXT PRIMARY KEY CHECK(length(id)=36),
 signoff_id TEXT NOT NULL REFERENCES signoffs(id),
 source_type TEXT NOT NULL CHECK(source_type IN ('task','table','project','reference')),
 source_id TEXT NOT NULL CHECK(length(source_id) BETWEEN 1 AND 300),
 source_project_id TEXT REFERENCES projects(id),
 source_namespace TEXT NOT NULL CHECK(source_namespace=CASE WHEN source_project_id IS NULL THEN 'global' ELSE 'project:' || source_project_id END),
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 UNIQUE(signoff_id,source_type,source_namespace,source_id)
)""",
    "CREATE INDEX signoff_source_links_source ON signoff_source_links(source_type,source_id,source_project_id)",
    *clock_triggers(TABLE),
    """CREATE TRIGGER signoff_source_state AFTER UPDATE OF state,superseded_by_id ON signoffs
 WHEN OLD.state<>NEW.state OR OLD.superseded_by_id IS NOT NEW.superseded_by_id
 BEGIN UPDATE change_sequences SET value=value+1 WHERE name='signoffs'; END""",
)
_NAMED = "l.source_type=? AND l.source_id=? AND l.source_project_id IS ?"
# The plus keeps SQLite from starting at the Signoffs that nothing replaced, nearly all there are, instead of at the sources.
_WAITED_FOR = "s.state='pending' AND +s.superseded_by_id IS NULL"
_JOINED = "signoff_source_links l JOIN signoffs s ON s.id=l.signoff_id"
# Refusals of a read that only leave the Signoff out.
_UNREADABLE = {"forbidden", "policy_denied", "not_found", "inactive_agent", "operation_unavailable", "invalid_principal"}


def storage_contribution():
    return StorageContribution("signoff-sources", {TABLE: TableSpec(("id",))}, schema=SCHEMA)


def in_scope(ctx, args):
    return replace(ctx, project_id=None, review_project_id=None) if args.get("scope") == "global" else ctx


def source_key(source):
    return source["type"], source["id"], source["project_id"]


def _key_of(link):
    return link["source_type"], link["source_id"], link["source_project_id"]


def hidden_briefs(service, ctx, identities, uow):
    """The briefs among these Signoffs that the caller may not read; without a service, all of them."""
    rows = uow.connection.execute(
        "SELECT id AS signoff_id,review_project_id FROM signoffs WHERE operation_name=? AND id IN (SELECT value FROM json_each(?))",
        (BRIEF_SUBMIT, json.dumps([*identities]))).fetchall() if identities else []
    visible = service.sources.readable(ctx, rows, uow) if rows and service is not None else {}
    return {row["signoff_id"] for row in rows} - visible.keys()


def _linked(sources, columns, condition, uow):
    found = []
    for start in range(0, len(sources), 150):
        batch = sources[start:start + 150]
        found += uow.connection.execute(
            f"SELECT l.*,s.review_project_id,s.operation_name,{columns} FROM {_JOINED} "
            f"WHERE ({' OR '.join([f'({_NAMED})'] * len(batch))}) AND {condition} ORDER BY s.created_at,l.id",
            [value for source in batch for value in source_key(source)])
    return found


def task_projection(task, requests, version, *, blocked=False):
    """``blocked``: it waits for a brief that the reader may not know of. A stored ``needs_input`` is from before the links."""
    stored = task.get("work_status", task["status"])
    claimed, needed = stored == "needs_input", blocked or bool(requests)
    work_status = "open" if claimed else stored
    status = "needs_input" if needed else work_status
    return {**task, "work_status": work_status, "status": status, "closed": status in ("done", "cancelled"),
            "paused": status == "waiting", "input_requests": requests, "input_needed": needed, "input_version": version,
            "input_request_missing": claimed and not needed}


class SignoffSources:
    def __init__(self, service):
        self.service = service

    def descriptors(self):
        if self.service.ports.sources is ABSENT:
            return ()

        def change(name, more, description):
            fields = {**SCOPE, "source": SOURCE, "signoff_id": SIGNOFF_ID, "kind": {"enum": ["waiting", "about"]}, **more}
            return OperationDescriptor(
                name, schema(fields, ("source", "signoff_id", *more)), **COMMON,
                locate_scope=self.service.lookup, replay_validator=self.validate_brief_replay, description=f"{description} {LOCATED}",
                complete_references=complete_signoff_id(name, References(Ref(("source",)))),
                prepare=lambda ctx, args, options, uow: self.prepare(name, ctx, args, uow), apply=self.apply)

        return (change("signoffs_source_link", {}, "Make an existing pending owner Signoff the explicit reason a task or record thread "
                       "needs input. Authorizes both ends; never changes the proposal or task revision. kind=about instead records, for "
                       "a Signoff in any state, that it concerns a Task: nothing waits and nobody is notified."),
                change("signoffs_source_unlink", {"link_id": UUID, "expected_link_revision": {"type": "integer", "minimum": 1}},
                       "Remove one response dependency using its current link revision. Keeps the Signoff, answers and work status "
                       "unchanged. The proposer, the owner or the configured Ordubashy may remove it. kind=about removes an about link."))

    def check_source(self, ctx, source, uow):
        self.service.ports.require("sources", "Source-linked Signoffs are not installed").check(self.service.app, ctx, source, uow)

    def check_signoff(self, ctx, row, uow):
        self.service.inputs.authorize_update(ctx, row, "signoffs_source_link", uow)
        form = row["preview_json"]["input"] if row["category"] == "input_request" else None
        if form is None:
            return
        if form.get("kind") == "acknowledge":
            raise DomainError("validation_error", "A read-and-acknowledge request cannot be what a Task or record waits on")
        if form["response_policy"] != "owner_only":
            raise DomainError("validation_error", "Only owner_only input requests may mark a source as needing user input")

    def find(self, identity, source, uow):
        row = uow.connection.execute(f"SELECT * FROM signoff_source_links l WHERE signoff_id=? AND {_NAMED}",
                                     (identity, *source_key(source))).fetchone()
        return row and dict(row)

    def prepare(self, name, ctx, args, uow):
        service, linking, source = self.service, name == "signoffs_source_link", args["source"]
        ctx = service._context(in_scope(ctx, args), uow)
        service.app.authorize(ctx, service.app.registry.get("signoffs_get"), (), uow, namespace=namespace(ctx.project_id))
        row = service._row(ctx, args["signoff_id"], uow)
        about = args.get("kind") == "about"
        # Unlinking a terminal request is allowed, but requires the same source and proposer/owner authority. An about link changes
        # nothing of the card or the Task, so the same authority adds one too.
        if linking and not about:
            self.check_signoff(ctx, row, uow)
        elif ctx.principal_kind == "human":
            service._context(ctx, uow, owner=True)
        elif row["proposer_principal_id"] != ctx.principal_id and not is_coordinator(uow.connection, ctx.principal_id):
            may = "add this link" if linking else "remove this dependency"
            raise DomainError("forbidden", f"Only the proposer, the owner or the coordinator can {may}")
        if about:
            if source["type"] != "task":
                raise DomainError("validation_error", "kind=about links a card to a Task")
            if linking and row["superseded_by_id"]:
                raise DomainError("invalid_transition", f"This card was replaced; link {row['superseded_by_id']} instead")
            task_id, = service.about.tasks(ctx, [source["id"]], uow)
            existing = service.about.find(row["id"], task_id, uow)
        else:
            self.check_source(ctx, source, uow)
            existing = self.find(row["id"], source, uow)
        if not linking and (not existing or (existing["id"], existing["revision"]) != (args["link_id"], args["expected_link_revision"])):
            raise DomainError("revision_conflict", "Read the current source dependency before removing it")
        builder = PlanBuilder(ctx, name, args, "Link owner input" if linking else "Unlink owner input")
        builder.record(ABOUT_TABLE if about else TABLE, existing["id"] if existing else new_id(), existing,
                       {"signoff_id": row["id"], "source": source, **({"task_id": task_id} if about else {})},
                       action="link" if linking else "unlink")
        return builder.build()

    def link(self, ctx, identity, source, uow, *, link_id=None):
        """Makes the link, or finds the one there is."""
        if existing := self.find(identity, source, uow):
            return self.view(existing)
        waiting = uow.connection.execute(f"SELECT count(*) FROM {_JOINED} WHERE {_NAMED} AND {_WAITED_FOR}", source_key(source)).fetchone()[0]
        if waiting >= 100:
            raise DomainError("result_too_large", "Resolve or remove existing input requests before adding more to this source")
        values = (link_id or new_id(), identity, *source_key(source), namespace(source["project_id"]), ctx.principal_id,
                  self.service.clock())
        uow.connection.execute(
            "INSERT INTO signoff_source_links(id,signoff_id,source_type,source_id,source_project_id,source_namespace,created_by,created_at) "
            f"VALUES{marks(values)}", values)
        return self.view(self.find(identity, source, uow))

    def apply(self, ctx, plan, uow):
        # All of the caller's rights again, now inside the writing transaction.
        self.prepare(plan.operation_name, ctx, plain(plan.arguments), uow)
        change = plan.changes[0]
        identity, table, values = change.resource.resource_id, change.resource.resource_type, plain(change.values)
        if change.action == "unlink":
            if uow.connection.execute(f"DELETE FROM {table} WHERE id=? AND revision=?",
                                      (identity, plan.arguments["expected_link_revision"])).rowcount != 1:
                raise DomainError("revision_conflict", "The source dependency changed")
            return {"unlinked": True}
        if table == ABOUT_TABLE:
            row = self.service.about.link(ctx, values["signoff_id"], values["task_id"], uow, link_id=identity)
            project_id, = uow.connection.execute("SELECT project_id FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
            return {"link": self.view({**row, "source_type": "task", "source_id": row["task_id"], "source_project_id": project_id})}
        return {"link": self.link(ctx, values["signoff_id"], values["source"], uow, link_id=identity)}

    @staticmethod
    def view(row):
        return {"id": row["id"], "revision": row["revision"], "signoff_id": row["signoff_id"],
                "source": dict(zip(("type", "id", "project_id"), _key_of(row)))}

    def validate_brief_replay(self, ctx, args, result, uow):
        if hidden_briefs(self.service, ctx, [args["signoff_id"]], uow):
            raise DomainError("not_found", "Proposal does not exist in this review scope")

    def pending(self, ctx, sources, uow):
        """By ``source_key``, what each source waits for. The caller has authorized the reads of the sources."""
        return self._pending(ctx, sources, uow)[0]

    def _pending(self, ctx, sources, uow):
        """Also the keys of the sources that wait for a brief hidden from the caller; ``pending`` says nothing of it."""
        result, hidden = {source_key(source): [] for source in sources}, set()
        links = _linked(sources, "s.created_at AS requested_at", _WAITED_FOR, uow)
        visible = self.readable(ctx, links, uow)
        for link in links:
            identity, entry = link["signoff_id"], {"link_id": link["id"], "link_revision": link["revision"]}
            if identity in visible:
                entry |= {"type": "signoff", "id": identity, "project_id": link["review_project_id"], "title": visible[identity],
                          "created_at": link["requested_at"]}
            elif link["operation_name"] == BRIEF_SUBMIT:
                hidden.add(_key_of(link))
                continue
            else:
                entry["unavailable"] = True
            result[_key_of(link)].append(entry)
        return result, hidden

    def readable(self, ctx, candidates, uow):
        """The titles, by id, of the Signoffs in these rows that the caller may read, each judged in its own review scope."""
        visible, by_project, service = {}, {}, self.service
        for row in candidates:
            by_project.setdefault(row["review_project_id"], {})[row["signoff_id"]] = None
        for project, identities in by_project.items():
            try:
                selected = service._context(replace(ctx, project_id=project, review_project_id=project), uow)
                service.app.authorize(selected, service.app.registry.get("signoffs_get"), (), uow, namespace=namespace(project))
                where, parameters = service._visibility(selected, uow)
                visible.update(map(tuple, uow.connection.execute(
                    f"SELECT s.id,json_extract(s.preview_json,'$.title') FROM signoffs s WHERE {where} "
                    "AND s.id IN (SELECT value FROM json_each(?))", [*parameters, json.dumps([*identities])])))
            except DomainError as error:
                if error.code not in _UNREADABLE:
                    raise
        return visible

    def decided(self, ctx, sources, uow):
        """By ``source_key``, the newest decision on each source that has one. When the caller may not read it, it is
        ``unavailable`` rather than an older one, and a brief is left out. The caller has authorized the reads of the sources."""
        links = _linked(sources, "s.state,s.decision_json,coalesce(json_extract(s.decision_json,'$.at'),s.updated_at) AS decided_at",
                        "s.decision_json IS NOT NULL AND s.state<>'pending'", uow)
        visible, newest = self.readable(ctx, links, uow), {}
        for link in sorted(links, key=lambda link: (link["decided_at"], link["signoff_id"]), reverse=True):
            newest.setdefault(_key_of(link), link)
        result = {}
        for key, link in newest.items():
            identity = link["signoff_id"]
            if identity in visible:
                decision = json.loads(link["decision_json"])
                result[key] = {"type": "signoff", "id": identity, "project_id": link["review_project_id"], "title": visible[identity],
                               "state": link["state"], "decided_at": link["decided_at"],
                               **{name: decision[name] for name in ("kind", "selected_choices", "draft_answer", "talk_first")
                                  if decision.get(name) is not None}}
            elif link["operation_name"] != BRIEF_SUBMIT:
                result[key] = {"unavailable": True}
        return result

    def waiting_ids(self, kind):
        """SQL for the ids of the sources of this kind that wait for a Signoff, in any scope and whoever may read it."""
        if self.service.ports.sources is ABSENT:
            return None
        return f"SELECT l.source_id FROM {_JOINED} WHERE l.source_type='{kind}' AND {_WAITED_FOR}"

    def project_tasks(self, ctx, tasks, uow):
        """The Tasks with a status that says whether they wait for the owner."""
        if self.service.ports.sources is ABSENT:
            return tasks
        sources = [{"type": "task", "id": task["id"], "project_id": task["project_id"]} for task in tasks]
        pending, hidden = self._pending(ctx, sources, uow)
        version = uow.connection.execute("SELECT value FROM change_sequences WHERE name='signoffs'").fetchone()[0]
        return [task_projection(task, pending[key], version, blocked=key in hidden) for task, key in zip(tasks, map(source_key, sources))]
