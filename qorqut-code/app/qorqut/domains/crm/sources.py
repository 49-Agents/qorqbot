import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import NamedTuple

from qorqut.read_admission import admit_read, may_read
from qorqut_operations.contracts import DomainError
from qorqut_operations.items import UNAVAILABLE as ITEM_UNAVAILABLE
from qorqut_operations.records.resources import DOCUMENT_READS
from qorqut_operations.tasks import links as task_links
from qorqut_operations.tasks.scope import task_context

# Refusals that mean the caller cannot read the source now: it is skipped without a trace.
UNAVAILABLE = frozenset({*ITEM_UNAVAILABLE, "policy_denied", "validation_error", "project_archived", "context_refresh_required",
                         "scope_required", "invalid_principal"})
BODY = 20000


class Row(NamedTuple):
    key: tuple[str, str]  # (instant, event id): the order of every stream and of their merge
    event: dict


@dataclass(frozen=True)
class Target:
    kind: str  # task, signoff, action or material
    project_id: str | None
    id: str

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.project_id or 'global'}:{self.id}"


def instant(value) -> str:
    """Canonical UTC text with microseconds and ``Z``; a naive time is taken as UTC."""
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    moment = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


def newest(rows, position, limit):
    rows = (row for row in rows if position is None or row.key < tuple(position))
    return sorted(rows, key=lambda row: row.key, reverse=True)[:limit]


def _snippet(text, limit=500):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _actor(uow, identity):
    if not identity:
        return None
    row = uow.connection.execute("SELECT display_name,kind FROM principals WHERE id=?", (identity,)).fetchone()
    return {"id": identity, "display_name": row and row["display_name"] or None, "kind": row["kind"] if row else None}


def _page(uow, select, parameters, prefix, position, as_of, limit, *, time="created_at", identity="id"):
    """The newest ``limit`` rows of ``select`` recorded by ``as_of`` whose ``(time, prefix + identity)`` precedes ``position``."""
    clause, older = "", ()
    if position is not None:
        clause, older = f" AND ({time},? || {identity})<(?,?)", (prefix, *position)
    return uow.connection.execute(f"{select} AND {time}<=?{clause} ORDER BY {time} DESC,{identity} DESC LIMIT ?",
                                  (*parameters, as_of, *older, limit)).fetchall()


class Sources:
    """Opens the directly linked records with the caller's current authority and pages through their events."""

    def __init__(self, application, items, tasks, signoffs):
        self.app, self.items, self.tasks, self.signoffs = application, items, tasks, signoffs

    def open(self, ctx, target, uow):
        """The source's label, row and whether its ``discussion`` may be read, or None when it is unavailable now."""
        return self._available(lambda: getattr(self, "open_" + target.kind)(ctx, target, uow))

    def rows(self, target, opened, uow, as_of, position, limit):
        """At most ``limit`` Rows, newest first, strictly older than ``position`` and recorded by ``as_of``."""
        return getattr(self, "rows_" + target.kind)(target, opened, uow, as_of, position, limit)

    @staticmethod
    def _available(read):
        try:
            return read()
        except DomainError as error:
            if error.code in UNAVAILABLE:
                return None
            raise

    def _context(self, ctx, target, uow):
        if target.project_id is None:
            return replace(task_context(ctx, {"scope": "global"}, uow), review_project_id=None)
        return self.app.current_context(replace(ctx, project_id=target.project_id, review_project_id=target.project_id), uow)

    def _ask(self, check, selected, operation, target, argument, uow):
        """``admit_read`` raises when refused, ``may_read`` answers; both judge the direct call on exactly this record."""
        arguments = {argument: target.id}
        if "scope" in self.app.registry.get(operation).input_schema.get("properties", {}):
            arguments["scope"] = "project" if target.project_id else "global"
        return check(self.app, selected, operation, arguments, uow)

    def _discussion(self, selected, operation, target, argument, uow):
        return bool(self._available(lambda: self._ask(may_read, selected, operation, target, argument, uow)))

    def open_task(self, ctx, target, uow):
        row = task_links.resolve(self.tasks, ctx, {"project_id": target.project_id, "task_id": target.id}, uow)
        selected = self._context(ctx, target, uow)
        return {"label": row["title"], "discussion": self._discussion(selected, "tasks_thread_get", target, "task_id", uow)}

    def open_signoff(self, ctx, target, uow):
        selected = self._context(ctx, target, uow)
        self._ask(admit_read, selected, "signoffs_get", target, "signoff_id", uow)
        row = self.signoffs._row(self.signoffs._context(selected, uow), target.id, uow)
        if row["review_project_id"] != target.project_id:
            raise DomainError("not_found", "Select this signoff's owning review scope")
        return {"label": (row["preview_json"] or {}).get("title") or target.id, "row": row,
                "discussion": self._discussion(selected, "signoffs_notes_list", target, "signoff_id", uow)}

    def open_action(self, ctx, target, uow):
        selected = self._context(ctx, target, uow)
        view = self.items.resolve(selected, {"type": "action", "id": target.id}, uow)
        self._ask(admit_read, selected, "actions_get", target, "action_id", uow)
        row = uow.connection.execute("SELECT * FROM action_logs WHERE id=?", (target.id,)).fetchone()
        if row is None or row["project_id"] != target.project_id:
            raise DomainError("not_found", "Select this Action's owning scope")
        return {"label": view.get("label") or _snippet(row["action_text"], 80), "row": row,
                "discussion": self._discussion(selected, "actions_thread_get", target, "action_id", uow)}

    def open_material(self, ctx, target, uow):
        selected, document = self._context(ctx, target, uow), None
        view = self.items.resolve(selected, {"type": "material", "id": target.id}, uow)
        if view.get("resource_type") == "documents":
            document = uow.connection.execute("SELECT * FROM documents WHERE id=?", (target.id,)).fetchone()
        if document is not None:
            if document["project_id"] != target.project_id:
                raise DomainError("not_found", "Select this document's owning scope")
            operation = DOCUMENT_READS.get(document["kind"], "context_get")
            required = self.app.registry.get(operation).input_schema.get("required") or ()
            if len(required) != 1:
                raise DomainError("operation_unavailable", "This read has no single record selector")
            self._ask(admit_read, selected, operation, target, required[0], uow)
        return {"label": view.get("label") or view.get("title") or target.id, "row": document, "discussion": False}

    @staticmethod
    def _row(uow, target, opened, name, when, actor, summary, *, kind="development", recorded=None, **more):
        when = instant(when)
        event = {"id": f"{target.key}:{name}", "kind": kind, "occurred_at": when,
                 **({"recorded_at": instant(recorded)} if recorded else {}), "actor": _actor(uow, actor), "summary": summary,
                 "source": {"type": "document" if target.kind == "material" else target.kind, "id": target.id,
                            "project_id": target.project_id, "label": opened["label"]}, "origin": "linked", **more}
        return Row((when, event["id"]), event)

    def rows_task(self, target, opened, uow, as_of, position, limit):
        """The thread of a Task or Action, system entries included; nothing unless the caller may read the discussion."""
        if not opened["discussion"]:
            return []
        rows = []
        for entry in _page(uow, "SELECT * FROM thread_messages WHERE project_id IS ? AND item_type=? AND item_id=?",
                           (target.project_id, target.kind, target.id), f"{target.key}:thread:", position, as_of, limit):
            more, comment = {}, entry["kind"] == "comment"
            relay = json.loads(entry["attribution_json"] or "{}")
            if comment:
                if relay.get("kind") not in (None, "self"):
                    # Who relayed it, never the relayed text.
                    more = {"attribution": {key: relay[key] for key in ("kind", "owner_id", "agent_id") if key in relay},
                            "recorded_by": _actor(uow, entry["recorder_id"])}
                more["body"] = entry["body"][:BODY]
            elif entry["change_json"]:
                more["change"] = json.loads(entry["change_json"])
            rows.append(self._row(uow, target, opened, f"thread:{entry['id']}", entry["created_at"],
                                  entry["author_id"] or entry["recorder_id"], _snippet(entry["summary"] or entry["body"]),
                                  kind="comment" if comment else "development", **more))
        return rows

    def rows_action(self, target, opened, uow, as_of, position, limit):
        action, rows = opened["row"], self.rows_task(target, opened, uow, as_of, position, limit)
        for entry in _page(uow, "SELECT * FROM action_revisions WHERE action_id=? AND operation<>'add'", (target.id,),
                           f"{target.key}:revision:", position, as_of, limit, identity="CAST(revision AS TEXT)"):
            operation, revision = entry["operation"], entry["revision"]
            wording = {"edit": "Action edited: ", "remove": "Action withdrawn: "}[operation]
            rows.append(self._row(
                uow, target, opened, f"revision:{revision}", entry["created_at"], entry["recorded_by"],
                _snippet(wording + str(json.loads(entry["snapshot_json"]).get("text", ""))),
                change={"kind": "action", "operation": operation, "revision": revision}))
        # An Action may be recorded long after it happened; one recorded after the cutoff is not in this listing.
        if instant(action["created_at"]) <= as_of:
            rows.append(self._row(uow, target, opened, "added", action["occurred_at"],
                                  action["performed_by"] or action["recorded_by"], "Action recorded",
                                  recorded=action["created_at"], change={"kind": "action", "operation": "add", "revision": 1}))
        return newest(rows, position, limit)

    def rows_signoff(self, target, opened, uow, as_of, position, limit):
        signoff, rows = opened["row"], []
        # The notes of these quote a recipient or a message, which stays in the Signoff itself.
        sensitive = signoff["operation_name"] in ("whatsapp_send", "whatsapp_send_file", "slack_send", "imessage_send")
        for note in _page(uow, "SELECT * FROM signoff_notes WHERE signoff_id=?", (target.id,), f"{target.key}:note:",
                          position, as_of, limit) if opened["discussion"] else ():
            rows.append(self._row(uow, target, opened, f"note:{note['id']}", note["created_at"], note["created_by"],
                                  "Note added" if sensitive else _snippet(note["summary"] or note["body"]), kind="comment",
                                  **({} if sensitive else {"body": note["body"][:BODY]})))
        decision = signoff["decision_json"] or {}
        answer = {"approve": "approved", "reject": "rejected", "respond": "answered"}.get(decision.get("kind"), "decided")
        for state, when, summary, who in (
                ("proposed", signoff["created_at"], "proposed", signoff["proposer_principal_id"]),
                ("decided", decision.get("at"), answer, decision.get("by")),
                ("applied", signoff["applied_at"], "applied", None)):
            if when and instant(when) <= as_of:
                rows.append(self._row(uow, target, opened, state, when, who, f"Signoff {summary}",
                                      change={"kind": "signoff", "state": state}))
        return newest(rows, position, limit)

    def rows_material(self, target, opened, uow, as_of, position, limit):
        document = opened["row"]
        if document is None:
            return []
        stored = (document["namespace"], target.id)
        # The document store writes +00:00 where positions use Z.
        rows = [self._row(uow, target, opened, f"version:{number}", when, author,
                          "Document added" if number == 1 else f"Document updated (version {number})",
                          change={"kind": "document", "version": number})
                for number, author, when in _page(
                    uow, "SELECT version,author_id,created_at FROM qdv_document_versions WHERE namespace=? AND document_id=?",
                    stored, f"{target.key}:version:", position, as_of, limit,
                    time="replace(created_at,'+00:00','Z')", identity="CAST(version AS TEXT)")]
        # A file-backed document has no stored versions and is known by its record alone.
        if instant(document["created_at"]) <= as_of and not uow.connection.execute(
                "SELECT 1 FROM qdv_document_versions WHERE namespace=? AND document_id=? LIMIT 1", stored).fetchone():
            rows.append(self._row(uow, target, opened, "added", document["created_at"], None, "Document added",
                                  change={"kind": "document", "version": None}))
        return newest(rows, position, limit)
