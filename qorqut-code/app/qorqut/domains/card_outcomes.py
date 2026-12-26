from __future__ import annotations

import json

from qorqut_operations.contracts import DomainError

from qorqut.oncall.describe import about
from qorqut.signoffs.execution import execution_sql
from qorqut.trace.records import answer_parts

ABOUT = 160
QUESTION = "input_request"
# Approved is not sent: ``applied`` was carried out (its job may still run), the other two were tried and failed.
TRIED_STATES = ("applied", "conflicted", "failed")
TRIED = f"s.category<>'{QUESTION}' AND s.state IN {TRIED_STATES}"
DONE_AT = "coalesce(json_extract(s.execution_json,'$.finished_at'),s.applied_at,s.updated_at)"
EXECUTION = execution_sql("s")
CARD = (f"s.id,s.category,s.operation_name,s.state,s.created_at,s.preview_json,s.decision_json,s.superseded_by_id,"
        f"{DONE_AT} AS done_at,{EXECUTION} AS execution")


class CardOutcomes:
    """What became of the cards (Signoffs) one caller may see; refuses as the caller's own ``signoffs_list`` does."""

    def __init__(self, app, ctx, uow):
        app.authorize(ctx, app.registry.get("signoffs_list"), (), uow, namespace="global")
        service = app.signoffs
        if service is None:
            raise DomainError("operation_unavailable", "Signoffs are not installed")
        self.connection = uow.connection
        self.visible, self.values = service._visibility(service._context(ctx, uow), uow)

    def rows(self, columns, where, values=(), rest="", rest_values=()):
        """``columns`` of the visible cards; SQL names the card ``s``."""
        sql = f"SELECT {columns} FROM signoffs s WHERE {where} AND {self.visible} {rest}"
        return self.connection.execute(sql, (*values, *self.values, *rest_values)).fetchall()

    def card(self, identity):
        """The card, or the last visible one that replaced it."""
        last = None
        while identity is not None and (found := self.rows(CARD, "s.id=?", (identity,))):
            last, = found
            identity = last["superseded_by_id"]
        return last

    def line(self, row):
        preview, decision = json.loads(row["preview_json"]), json.loads(row["decision_json"] or "{}")
        line, state = {"id": row["id"]}, row["state"]
        if row["category"] == QUESTION:
            line.update(about=_cut(preview["title"]), result=state)
        else:
            operation = row["operation_name"]
            line.update(operation=operation, about=_cut(about(preview, operation)),
                        result=row["execution"] if state in TRIED_STATES else state)
        said = self.connection.execute("SELECT id,body FROM signoff_notes WHERE id=?", (decision.get("message_id"),))
        answer = answer_parts(preview, decision, {note["id"]: note for note in said})[1]
        if answer:
            line["answer"] = answer
        return line


def _cut(text):
    """Cuts only a text with a quotation in its first ``ABOUT`` characters: the recipients stand before it and are never cut."""
    if len(text) > ABOUT and "“" in text[:ABOUT]:
        return text[:ABOUT - 1].rstrip() + "…"
    return text
