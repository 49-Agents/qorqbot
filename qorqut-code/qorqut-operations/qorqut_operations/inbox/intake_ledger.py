"""One row for each input of the owner: what its clauses came to, whether it is complete, and how often a disposition was refused.
It never holds the owner's words, and a Signoff submission keeps its clauses in ``signoff_submission_state``.

A source is ``(source_kind, source_id)``. ``intake_start`` holds the moment from which owner messages count, and ``inbox_reads`` when
each agent last began to read its inbox."""

from qorqut_operations.storage.specs import TableSpec

TABLES = {"intake_ledger": TableSpec(("source_kind", "source_id")),
          "intake_start": TableSpec(("id",), mutable=False, revision_column=None),
          "inbox_reads": TableSpec(("agent_id",), revision_column=None)}
LEDGER_EVENT = "intake_ledger"  # the source type of an event about a row itself, as when a clause reopens
# What ``str.isspace`` accepts; SQLite has no such class.
_WHITESPACE = ("char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,"
               "8232,8233,8239,8287,12288)")


def _refuse(name, event, table, message, when=""):
    return f"CREATE TRIGGER {name} BEFORE {event} ON {table}\n{when} BEGIN SELECT RAISE(ABORT,'{message}'); END"


SCHEMA = (
    f"""CREATE TABLE intake_ledger (
 source_kind TEXT NOT NULL CHECK(source_kind IN ('signoff_submission','owner_note','owner_thread','owner_chat')),
 source_id TEXT NOT NULL CHECK(length(source_id)>0 AND source_id NOT GLOB '*['||{_WHITESPACE}||']*'),
 owner_principal_id TEXT NOT NULL REFERENCES principals(id),
 input_at TEXT NOT NULL,
 project_id TEXT REFERENCES projects(id),
 clauses_json TEXT CHECK(clauses_json IS NULL OR json_valid(clauses_json)),
 dispositions_json TEXT CHECK(dispositions_json IS NULL OR json_valid(dispositions_json)),
 refusals_json TEXT NOT NULL DEFAULT '{{}}' CHECK(json_valid(refusals_json)),
 completed_at TEXT,
 completed_by TEXT REFERENCES principals(id),
 handled_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 PRIMARY KEY(source_kind,source_id),
 CHECK((completed_at IS NULL)=(completed_by IS NULL)),
 CHECK(source_kind<>'signoff_submission' OR (clauses_json IS NULL AND dispositions_json IS NULL)))""",
    _refuse("intake_ledger_identity_fixed", "UPDATE", "intake_ledger", "The source, owner and input time of an intake row cannot change",
            """ WHEN NEW.source_kind IS NOT OLD.source_kind OR NEW.source_id IS NOT OLD.source_id
 OR NEW.owner_principal_id IS NOT OLD.owner_principal_id OR NEW.input_at IS NOT OLD.input_at
"""),
    _refuse("intake_ledger_completion_fixed", "UPDATE", "intake_ledger", "A completed intake row keeps its completion time",
            " WHEN OLD.completed_at IS NOT NULL AND NEW.completed_at IS NOT OLD.completed_at\n"),
    _refuse("intake_ledger_no_delete", "DELETE", "intake_ledger", "Intake rows cannot be deleted"),
    """CREATE TABLE intake_start (
 id TEXT PRIMARY KEY CHECK(id='service'),
 started_at TEXT NOT NULL)""",
    _refuse("intake_start_immutable", "UPDATE", "intake_start", "The intake start time cannot change"),
    _refuse("intake_start_retained", "DELETE", "intake_start", "The intake start row cannot be deleted"),
    """CREATE TABLE inbox_reads (
 agent_id TEXT PRIMARY KEY REFERENCES agent_profiles(agent_id),
 last_read_at TEXT NOT NULL) STRICT""",
)


def started_at(uow):
    """Without a stored start, the time of the installation."""
    start = uow.repository("intake_start").get("service")
    return start["started_at"] if start else uow.repository("installation").get("service")["created_at"]


def kind_of(source_id):
    return {"chat": "owner_chat", "message": "owner_chat", "thread": "owner_thread"}.get(source_id.partition(":")[0], "owner_note")


class IntakeLedger:
    def __init__(self, uow):
        self.rows = uow.repository("intake_ledger")

    def get(self, source):
        return self.rows.get(tuple(source))

    def ensure(self, source, owner_principal_id, input_at, project_id=None):
        """The row of the source; one that exists stays as it is, whatever the other arguments are."""
        kind, identity = source
        return self.get(source) or self.rows.insert({
            "source_kind": kind, "source_id": identity, "owner_principal_id": owner_principal_id, "input_at": input_at,
            "project_id": project_id})

    def save(self, row, changes, expected_revision):
        return self.rows.update((row["source_kind"], row["source_id"]), changes, expected_revision=expected_revision)

    def record_refusal(self, source, item_key, fields):
        """How many times in a row the item was refused for exactly these missing fields. Advances the revision of the row."""
        row, fields = self.rows.get(tuple(source), required=True), sorted({*fields})
        earlier = row["refusals_json"].get(item_key, {})
        count = earlier["count"] + 1 if earlier.get("fields") == fields else 1
        self.save(row, {"refusals_json": {**row["refusals_json"], item_key: {"fields": fields, "count": count}}}, row["revision"])
        return count

    def clear_refusal(self, source, item_key):
        """Advances the revision of the row when there was a count."""
        row = self.get(source)
        if row and item_key in row["refusals_json"]:
            left = {key: value for key, value in row["refusals_json"].items() if key != item_key}
            self.save(row, {"refusals_json": left}, row["revision"])
