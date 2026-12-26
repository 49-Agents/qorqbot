"""The versions of a draft that the owner edits. Saving one, or answering the draft, sends nothing."""

import json

from qorqut_operations.errors import require
from .notes import NEWEST

SCHEMA = (
    """CREATE TABLE signoff_draft_revisions (
    signoff_id TEXT NOT NULL REFERENCES signoffs(id),
    revision INTEGER NOT NULL CHECK(revision >= 1),
    field_values_json TEXT NOT NULL CHECK(json_valid(field_values_json) AND json_type(field_values_json)='object'),
    created_by TEXT NOT NULL REFERENCES principals(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY(signoff_id,revision)
)""",
    *(f"CREATE TRIGGER signoff_draft_revisions_no_{event} BEFORE {event.upper()} ON signoff_draft_revisions "
      "BEGIN SELECT RAISE(ABORT,'Draft versions are immutable'); END" for event in ("update", "delete")),
)
PAGE = 20


def is_draft(row):
    return row["category"] == "input_request" and row["preview_json"].get("input", {}).get("kind") == "draft_review"


def validate_values(row, values, *, final=False):
    """A copy of the fields as the owner edited them. A draft that is not ``final`` may still lack required ones."""
    require(is_draft(row), "This signoff is not a draft review", "invalid_transition")
    fields = row["preview_json"]["input"]["draft_fields"]
    require(isinstance(values, dict) and values.keys() == {field["id"] for field in fields}, "Supply exactly the fields in this draft review")
    for field in fields:
        text = values[field["id"]]
        require(isinstance(text, str) and len(text) <= 16000, "Draft fields must be text of at most 16000 characters")
        require(field.get("multiline", True) or not {*"\r\n"} & {*text}, "Single-line draft fields cannot contain line breaks")
        require(not (final and field.get("required")) or text.strip(), f"{field['label']} is required before approving the draft")
    require(sum(map(len, values.values())) <= 32000, "Draft content must contain at most 32000 characters")
    return dict(values)


class DraftReviews:
    def __init__(self, service):
        self.service = service

    @staticmethod
    def _saved(row, uow, before, limit):
        """The newest saved versions before the revision ``before``."""
        return [{"revision": saved["revision"], "values": json.loads(saved["field_values_json"]), "created_by": saved["created_by"],
                 "created_at": saved["created_at"]} for saved in uow.connection.execute(
                     "SELECT * FROM signoff_draft_revisions WHERE signoff_id=? AND revision<? ORDER BY revision DESC LIMIT ?",
                     (row["id"], before, limit))]

    @staticmethod
    def original(row):
        """What the agent proposed, which counts as revision 0."""
        return {"revision": 0, "values": {field["id"]: field["value"] for field in row["preview_json"]["input"]["draft_fields"]},
                "created_by": row["proposer_principal_id"], "created_at": row["created_at"]}

    def current(self, row, uow):
        return (self._saved(row, uow, NEWEST, 1) or [self.original(row)])[0]

    def history(self, row, uow, *, before=None):
        before = NEWEST if before is None else before
        found = self._saved(row, uow, before, PAGE + 1)
        if len(found) > PAGE:
            return {"items": found[:PAGE], "next_before": found[PAGE - 1]["revision"]}
        return {"items": found + ([self.original(row)] if before > 0 else []), "next_before": None}

    def save(self, context, row, values, uow):
        current = self.current(row, uow)
        if values == current["values"]:
            return current
        revision, now = current["revision"] + 1, self.service.clock()
        uow.connection.execute(
            "INSERT INTO signoff_draft_revisions(signoff_id,revision,field_values_json,created_by,created_at) VALUES(?,?,?,?,?)",
            (row["id"], revision, json.dumps(values, ensure_ascii=False), context.principal_id, now))
        return {"revision": revision, "values": values, "created_by": context.principal_id, "created_at": now}
