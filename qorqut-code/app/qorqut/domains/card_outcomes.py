"""What became of a card (Signoff), in one short line, for the reads that set the owner's asks beside what was done.

Every send in the owner's name and every change the owner approves is a card, so the card is the record of it. Its line says who
it goes to and what it is (``oncall.describe.about``) and, in ``result``, what became of it. Approved is not sent:
``completed`` means that its job ended well, ``applied`` that the change was made at once, ``queued`` that its job has not
ended; ``failed`` and ``conflicted`` were tried and not carried out. A card nobody has carried out shows its state.

Only cards the caller may see are read, by the rule of the Signoff list itself.
"""
from __future__ import annotations

import json

from qorqut_operations.contracts import DomainError

from qorqut.oncall.describe import about
from qorqut.signoffs.execution import execution_sql
from qorqut.trace.records import answer_parts

ABOUT = 160
QUESTION = "input_request"
TRIED_STATES = ("applied", "conflicted", "failed")
# The approved cards that were carried out or tried, and when that ended.
TRIED = f"s.category<>'{QUESTION}' AND s.state IN {TRIED_STATES}"
DONE_AT = "coalesce(json_extract(s.execution_json,'$.finished_at'),s.applied_at,s.updated_at)"
EXECUTION = execution_sql("s")
CARD = (f"s.id,s.category,s.operation_name,s.state,s.created_at,s.preview_json,s.decision_json,s.superseded_by_id,"
        f"{DONE_AT} AS done_at,{EXECUTION} AS execution")


class CardOutcomes:
    """The cards one caller may see. Raises the refusal of the caller's own ``signoffs_list``."""

    def __init__(self, app, ctx, uow):
        app.authorize(ctx, app.registry.get("signoffs_list"), (), uow, namespace="global")
        if app.signoffs is None:
            raise DomainError("operation_unavailable", "Signoffs are not installed")
        self.connection = uow.connection
        self.visible, self.values = app.signoffs._visibility(app.signoffs._context(ctx, uow), uow)

    def rows(self, columns, where, values=(), rest="", rest_values=()):
        return self.connection.execute(f"SELECT {columns} FROM signoffs s WHERE {where} AND {self.visible} {rest}",
                                       [*values, *self.values, *rest_values]).fetchall()

    def card(self, identity):
        """The card itself, or the last one that replaced it."""
        found = None
        while identity is not None:
            rows = self.rows(CARD, "s.id=?", (identity,))
            if not rows:
                break
            found = rows[0]
            identity = found["superseded_by_id"]
        return found

    def line(self, row):
        """``{id, operation, about, result}``, with ``answer`` where the owner said or chose something."""
        preview, decision = json.loads(row["preview_json"]), json.loads(row["decision_json"] or "{}")
        if row["category"] == QUESTION:
            what = {"about": _cut(preview["title"]), "result": row["state"]}
        else:
            what = {"operation": row["operation_name"], "about": _cut(about(preview, row["operation_name"])),
                    "result": row["execution"] if row["state"] in TRIED_STATES else row["state"]}
        notes = {note["id"]: note for note in self.connection.execute(
            "SELECT id,body FROM signoff_notes WHERE id=?", (decision.get("message_id"),))}
        answer = answer_parts(preview, decision, notes)[1]
        return {"id": row["id"], **what, **({"answer": answer} if answer else {})}


def _cut(text):
    """At most ``ABOUT`` characters, but every recipient: they come first and are the part no quotation mark precedes."""
    return text if len(text) <= ABOUT or "“" not in text[:ABOUT] else text[:ABOUT - 1].rstrip() + "…"


__all__ = ["CARD", "DONE_AT", "EXECUTION", "TRIED", "TRIED_STATES", "CardOutcomes"]
