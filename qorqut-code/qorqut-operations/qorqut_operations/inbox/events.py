"""Turns the changes that the triggers captured in a transaction into immutable events for the agents they concern, before it commits.

Tasks and Actions are not told of here: the operations that change them write their events (``discussion.events``).

``host`` of ``EventFinalizer`` supplies, always in the transaction that commits:

* begin_batch(uow): facts of the whole batch, which ``augment_recipients`` gets back.
* coalesced_creation(capture): whether it inserts a record whose creation event also covers the assignments that follow.
* responsible(uow, capture): whether the change concerns the assignees of the record.
* early_targets(uow, capture, data), additional_targets(uow, capture, data, project, actor): the targets (see ``targets``) of a
  capture that only the host understands, before and after the general rules; None for any other.
* terminal_signoff(data, before, after, terminal): ``terminal``, or False for a state that only queues the execution.
* augment_direct(uow, capture, project, record, direct, responsible): adds to the set ``direct``.
* presentation(capture): whether it changes only the presentation; it then never joins the group of a note.
* augment_recipients(uow, project, table, identity, change, recipients, batch): adds to the set ``recipients`` and returns the
  guard for recipient_allowed(uow, agent, project, table, guard).
* presentation_summary(record): the summary of the event, or None for the general one."""

import json

from qorqut_operations.contracts import utc_now
from qorqut_operations.discussion.follows import ThreadItem, followers
from qorqut_operations.records.locate import marks, namespace
from qorqut_operations.records.vocabulary import document_type
from .related import subscribers

ROUTING_METHODS = ("begin_batch", "coalesced_creation", "responsible", "early_targets", "additional_targets", "terminal_signoff",
                   "augment_direct", "presentation", "augment_recipients", "recipient_allowed", "presentation_summary")
IGNORED_FIELDS = {"revision", "status_revision", "sequence"}
# The record that a change of a part of it is told of, by the column that names it.
PARTS = {"project_person_details": ("principals", "principal_id", "details_changed"),
         **dict.fromkeys(("data_rows", "crm_entries"), ("data_tables", "table_id", "rows_changed"))}
TERMINAL_STATES = {"applied", "failed", "conflicted", "cancelled"}
TERMINAL_EXECUTIONS = {"completed", "failed", "canceled", "reconciliation_required"}


def require_methods(host, names, message):
    missing = [name for name in names if not callable(getattr(host, name, None))]
    if missing:
        raise TypeError(message + ", ".join(missing))


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


def assigned(uow, project, kind, identity):
    return {agent for agent, in uow.connection.execute(
        "SELECT to_id FROM relationships WHERE project_id IS ? AND from_type=? AND from_id=? AND to_type='agent' AND role='assigned_to'",
        (project, kind, identity))}


def row_for(uow, table, project, identity, sources=None):
    """The current record of a source; ``sources`` are the handlers of the extensions."""
    handler = None if sources is None else sources.get(table)
    if handler is not None:
        return handler.row(uow, project, identity) if handler.row else None
    query = f"SELECT * FROM {table} WHERE {'review_project_id' if table == 'signoffs' else 'project_id'} IS ? AND id=?"
    if table == "agent_profiles":
        query = "SELECT *,agent_id AS id,NULL AS project_id FROM agent_profiles WHERE ? IS NULL AND agent_id=?"
    elif table == "principals":
        query = ("SELECT p.*,pr.id AS project_id FROM principals p JOIN installation i ON i.owner_principal_id=p.id "
                 "JOIN projects pr ON pr.id=? WHERE p.kind='human' AND p.id=?")
    row = uow.connection.execute(query, (project, identity)).fetchone()
    return dict(row) if row else None


def acknowledgement_note(uow, signoff_id):
    """The id of the note that came with the owner's read-and-acknowledge response, None for a blank one, and False for a Signoff
    without such a response."""
    row = uow.connection.execute("SELECT preview_json,decision_json FROM signoffs WHERE id=?", (signoff_id,)).fetchone()
    preview, decision = (_json(value) or {} for value in row or (None, None))
    answered = (preview.get("input") or {}).get("kind"), decision.get("kind")
    return decision.get("message_id") if answered == ("acknowledge", "respond") else False


def latest_response(uow, signoff_id):
    return uow.connection.execute("SELECT max(id) FROM inbox_events WHERE source_type='signoffs' AND source_id=? "
                                  "AND ','||event_type||',' LIKE '%,response_submitted,%'", (signoff_id,)).fetchone()[0]


def source_summary(record, table):
    record = record or {}
    metadata, preview, profile = (_json(record.get(f"{name}_json")) or {} for name in ("metadata", "preview", "profile"))
    named = ([record.get(name) for name in ("title", "subject", "summary", "label", "display_name")] + [profile.get("display_name")]
             + [metadata.get(name) for name in ("title", "name", "filename")] + [preview.get("title"), record.get("path")])
    return str(next(filter(None, named), None) or table.replace("_", " ").rstrip("s"))[:500]


def reference_namespace(project):
    return namespace(project)


def signoff_recipients(uow, pairs):
    """The assignees of the Tasks whose notes name one of these Signoffs, by ``(reference_namespace, signoff_id)``. A note names it in
    the scope where the note was written, which a moved Task keeps beside the note."""
    pairs, found = {*pairs}, {}
    identities = sorted({identity for _, identity in pairs})
    for scope, identity, agent in uow.connection.execute(
            "SELECT coalesce(n.reference_namespace,iif(n.project_id IS NULL,'global','project:'||n.project_id)), "
            "json_extract(j.value,'$.id'), a.to_id FROM thread_messages n JOIN json_each(n.refs_json) j "
            "JOIN relationships a ON a.project_id IS n.project_id AND a.from_type='task' AND a.from_id=n.item_id "
            "AND a.role='assigned_to' AND a.to_type='agent' WHERE n.item_type='task' AND n.kind='comment' AND n.refs_json<>'[]' "
            f"AND json_extract(j.value,'$.type')='signoff' AND json_extract(j.value,'$.id') IN {marks(identities)}",
            identities) if pairs else ():
        if (scope, identity) in pairs:
            found.setdefault((scope, identity), set()).add(agent)
    return found


def _answered(table, change):
    return table == "signoffs" and not {"response_submitted", "action_outcome"}.isdisjoint(change["types"])


class EventFinalizer:
    """``sources`` are the handlers of the extensions, ``item_types`` maps each source to its item type, and ``feed_only`` names the
    sources whose captures are only for the dashboard."""

    def __init__(self, *, sources, item_types, feed_only, host):
        require_methods(host, ROUTING_METHODS, "EventFinalizer needs a host routing adapter with: ")
        self.sources, self.item_types, self.feed_only, self.host = sources, item_types, feed_only, host
        self.resource_types = {kind: source for source, kind in item_types.items() if source != "documents"}

    def item_type_for(self, table):
        return self.item_types.get(table) or self.sources.item_types.get(table)

    def targets(self, uow, capture):
        """``(source, record, actor, event type, recipients known already)`` for each record that the captured change is told of."""
        table, actor = capture["source_type"], capture["actor_id"]
        before, after = (_json(capture[side]) or {} for side in ("before_json", "after_json"))
        data = after or before
        if table in self.feed_only or table == "documents" and data.get("kind") == "working_memory":
            return []
        early = self.host.early_targets(uow, capture, data)
        if early is not None:
            return early
        project = data.get("project_id", data.get("review_project_id"))
        if capture["action"] == "update" and not any(
                before.get(name) != after.get(name) for name in (before.keys() | after.keys()) - IGNORED_FIELDS):
            return []
        handler = self.sources.get(table)
        if handler is not None and handler.targets is not None:
            return handler.targets(uow, data, project, actor)
        if table == "agent_profiles":
            data = {**data, "id": data["agent_id"], "project_id": None}
        if table == "principals":
            projects = uow.connection.execute(
                "SELECT pr.id FROM projects pr JOIN installation i ON i.owner_principal_id=? ORDER BY pr.id",
                (data["id"],)) if data["kind"] == "human" else ()
            return [(table, {**data, "project_id": owned}, actor, "updated", set()) for owned, in projects]
        if table in PARTS:
            whole, column, event_type = PARTS[table]
            record = row_for(uow, whole, project, data[column])
            return [(whole, record, actor, event_type, set())] if record else []
        if table == "relationships":
            return self._ends(uow, project, actor, filter(None, (before, after)))
        extra = self.host.additional_targets(uow, capture, data, project, actor)
        if extra is not None:
            return extra
        if table == "signoff_attention":
            row = uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (data["signoff_id"],)).fetchone()
            return [("signoffs", dict(row), actor, "attention_changed", set())] if row else []
        # A document is told of when its file is written, and not when a failed receipt only releases it.
        if table == "documents" and (after.get("availability") not in (None, "ready") or before.get("availability") not in (None, "ready")
                                     and (project, data["id"]) not in uow.completed_file_documents):
            return []
        if table == "signoffs" and (answer := self._answer(data, before, after, actor)):
            return [(table, data, *answer)]
        return [(table, data, actor, {"insert": "created", "update": "updated", "delete": "deleted"}[capture["action"]], set())]

    def _answer(self, data, before, after, actor):
        """The actor, event type and recipients of a change that decides or ends a Signoff; None for any other."""
        def reaches(states, old, new):
            return new in states and new != old

        decided = after.get("decision_json") not in (None, before.get("decision_json"))
        ended = self.host.terminal_signoff(data, before, after, reaches(TERMINAL_STATES, before.get("state"), after.get("state")))
        previous, execution = ((_json(state.get("execution_json")) or {}).get("state") for state in (before, after))
        if not (decided or ended or reaches(TERMINAL_EXECUTIONS, previous, execution)):
            return None
        # A worker carries it out with the authority of the proposer, who must still hear of the outcome: it has no actor.
        actor = (_json(after["decision_json"]) or {}).get("by") if decided else None
        return actor, "response_submitted" if decided else "action_outcome", {data.get("proposer_agent_id")} - {None, ""}

    def _ends(self, uow, project, actor, edges):
        known, found = {**self.resource_types, **{kind: source for source, kind in self.sources.item_types.items()}}, []

        def tell(edge, end, event_type, direct=()):
            kind, identity = edge[f"{end}_type"], edge[f"{end}_id"]
            source = known.get(kind)
            record = row_for(uow, source, project, identity, self.sources) if source else None
            if not record and kind in ("topic", "person", "material") and not direct:
                source, record = "documents", row_for(uow, "documents", project, identity)
            if record:
                found.append((source, record, actor or edge.get("created_by"), event_type, {*direct}))

        for edge in edges:
            tell(edge, "from", "relationship_changed")
            tell(edge, "to", "relationship_changed")
            if (edge["role"], edge["to_type"]) == ("assigned_to", "agent"):
                tell(edge, "from", "assignment_changed", {edge["to_id"]})
        return found

    def finalize(self, uow):
        captures = uow.connection.execute("SELECT * FROM inbox_changes ORDER BY id").fetchall()
        # Without the payload of the owner, which can be large: any write comes here again until the submission is handled.
        pending = uow.connection.execute(
            "SELECT s.id,s.signoff_id,s.principal_id,s.input_kind,s.proposal_json,s.decision_json,s.status_revision,"
            "p.event_id AS published_event_id FROM signoff_submissions s JOIN signoff_submission_state p ON p.submission_id=s.id "
            "WHERE p.event_id IS NULL OR p.status<>'handled' ORDER BY s.created_at,s.id").fetchall()
        if not captures and not pending:
            return
        batch, changes = self.host.begin_batch(uow), self._captured(uow, captures)
        self._submitted(uow, pending, changes)
        citing = signoff_recipients(uow, {(reference_namespace(project), identity)
                                          for (project, table, identity, _), change in changes.items() if _answered(table, change)})
        now = utc_now()
        for (project, table, identity, _), change in changes.items():
            recipients = change["direct"]
            guard = self.host.augment_recipients(uow, project, table, identity, change, recipients, batch)
            if _answered(table, change):
                recipients |= citing.get((reference_namespace(project), identity), set())
            if table == "data_tables":
                recipients |= {*followers(uow, ThreadItem(project, "table", identity))}
            item_type = document_type({"kind": None, **change["record"]}) if table == "documents" else self.item_type_for(table)
            recipients |= subscribers(uow, project, item_type, identity)
            recipients |= {agent for agent, in uow.connection.execute(
                "SELECT agent_id FROM inbox_subscriptions WHERE project_id IS ? AND source_type=? AND source_id=?",
                (project, table, identity))}
            active = sorted(agent for agent in recipients - {change["actor"]}
                            if self.host.recipient_allowed(uow, agent, project, table, guard))
            if active:
                # A submission that was told of already keeps its event, and only agents that never had it get it.
                event = change.get("published_event_id") or self._write(uow, project, table, identity, change, now)
                uow.connection.executemany("INSERT OR IGNORE INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)",
                                           [(agent, event) for agent in active])
        uow.connection.execute("DELETE FROM inbox_changes")

    def _captured(self, uow, captures):
        """The changes to tell of, by ``(project, source, record id, what groups them)``."""
        states = [(capture, _json(capture["after_json"]) or {}) for capture in captures]
        noted = {after["signoff_id"] for capture, after in states if after and capture["source_type"] == "signoff_notes"}
        created = {(capture["source_type"], after.get("project_id"), after.get("id"))
                   for capture, after in states if self.host.coalesced_creation(capture)}
        changes = {}
        for capture, after in states:
            source, responsible = capture["source_type"], self.host.responsible(uow, capture)
            assignment = source == "relationships" and (after or _json(capture["before_json"])).get("role") == "assigned_to"
            for table, record, actor, event_type, direct in self.targets(uow, capture):
                project, identity = record.get("project_id", record.get("review_project_id")), record["id"]
                presentation = self.host.presentation(capture)
                self.host.augment_direct(uow, capture, project, record, direct, responsible)
                if assignment and (table, project, identity) in created:
                    continue
                group = "assignment" if assignment else capture["id"]
                if table == "data_tables":
                    group = "table_change"
                elif table == "signoffs" and identity in noted and not presentation:
                    group = "signoff_note_change"
                change = changes.setdefault((project, table, identity, group), {
                    "actor": None, "types": [], "direct": set(), "responsible": responsible, "presentation": presentation})
                change["record"], change["actor"] = record, actor or change["actor"]
                change["direct"] |= direct
                if event_type not in change["types"]:
                    change["types"].append(event_type)
                if table == "signoffs" and source == "signoff_notes" and after:
                    change.setdefault("note_ids", []).append(after["id"])
        return changes

    @staticmethod
    def _submitted(uow, pending, changes):
        """Adds a change for each open submission of the owner, which takes the place of what was captured of the same input."""
        captured = {}
        for key, change in changes.items():
            if key[1] == "signoffs" and not change["presentation"]:
                captured.setdefault(key[2], []).append(key)
        for submission in pending:
            signoff_id, decision = submission["signoff_id"], _json(submission["decision_json"])
            proposal = _json(submission["proposal_json"])
            note_ids = [answer["message_id"] for answer in (*decision.get("answers", ()), decision) if answer.get("message_id")]
            for key in captured.get(signoff_id, ()):
                if key not in changes:
                    continue
                change, told = changes[key], set()
                if (_json(change["record"].get("decision_json")) or {}).get("submission_id") == submission["id"]:
                    told.add("response_submitted")
                if change.get("note_ids"):
                    change["note_ids"] = [note for note in change["note_ids"] if note not in note_ids]
                    if not change["note_ids"]:
                        told.add("note_added")
                change["types"] = [kind for kind in change["types"] if kind not in told]
                if not change["types"]:
                    del changes[key]
            project = proposal["review_project_id"]
            record = row_for(uow, "signoffs", project, signoff_id)
            if record is None:
                continue
            comment = submission["input_kind"] == "comment"
            changes[project, "signoffs", signoff_id, "submission:" + submission["id"]] = {
                # Today's recipients hear of the version that the owner answered.
                "record": {**record, "preview_json": proposal["preview_json"], "decision_json": decision,
                           "status_revision": submission["status_revision"] + (not comment)},
                "actor": submission["principal_id"], "direct": {record.get("proposer_agent_id")} - {None, ""}, "responsible": True,
                "presentation": False, "types": ["note_added" if comment else "response_submitted"], "note_ids": note_ids,
                "submission_id": submission["id"], "published_event_id": submission["published_event_id"]}

    def _write(self, uow, project, table, identity, change, now):
        record, types, submission_id = change["record"], change["types"], change.get("submission_id")
        visibility = {name: record[name] for name in ("kind", "owning_agent_id", "path") if name in record}
        if table == "signoffs" and "response_submitted" in types:
            types = [kind for kind in types if kind != "note_added"]
            note = acknowledgement_note(uow, identity)
            if note is not False:
                visibility["response_note_id"] = note  # which the reader must name to clear the event
        if change.get("note_ids"):
            visibility["note_ids"] = change["note_ids"]
        if submission_id:
            visibility |= {"submission_id": submission_id, "submission_schema_version": 1}
        summary = self.host.presentation_summary(record) or source_summary(record, table)
        event = uow.connection.execute(
            "INSERT INTO inbox_events(project_id,source_type,source_id,source_revision,actor_id,event_type,summary,visibility_json,"
            "created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (project, table, identity, record.get("revision", record.get("status_revision")), change["actor"], ",".join(types),
             str(summary)[:500], json.dumps(visibility), now)).lastrowid
        if submission_id:
            uow.connection.execute("UPDATE signoff_submission_state SET event_id=?,published_at=? "
                                   "WHERE submission_id=? AND event_id IS NULL", (event, now, submission_id))
        return event
