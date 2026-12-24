"""The intake ledger: one row per owner input, for all four source kinds.

It holds what has no other home: the clause labels and dispositions of owner notes, private threads and direct chat
(a Signoff submission keeps its own in ``signoff_submission_state``), and for every kind the "complete" declaration and
the refusal counts. It never holds owner text: a source is named by its ID only.

A source is the pair ``(source_kind, source_id)``.

The go-live time lives beside it: ``intake_start`` holds the moment the ledger began, written once when the upgrade
step runs. Owner messages count as unaccounted only when received at or after it.

The read marker lives beside it too: ``inbox_reads`` holds, per agent, the moment that agent last began an
``inbox_list`` read, which ``new`` counts from. It holds a time only; writing it claims and acknowledges nothing.
"""
from __future__ import annotations

from qorqut_operations.storage.specs import TableSpec

TABLES = {'intake_ledger': TableSpec(('source_kind', 'source_id')),
          'intake_start': TableSpec(('id',), mutable=False, revision_column=None),
          'inbox_reads': TableSpec(('agent_id',), revision_column=None)}

# The source type of an inbox event about a row itself, as when one of its clauses reopens. Its source ID is the row's.
LEDGER_EVENT = 'intake_ledger'

# ``str.isspace`` code points: SQLite has no whitespace class of its own.
_WHITESPACE = ('char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,'
               '8232,8233,8239,8287,12288)')

SCHEMA = (
    f'''CREATE TABLE intake_ledger (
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
 CHECK(source_kind<>'signoff_submission' OR (clauses_json IS NULL AND dispositions_json IS NULL)))''',
    '''CREATE TRIGGER intake_ledger_identity_fixed BEFORE UPDATE ON intake_ledger
 WHEN NEW.source_kind IS NOT OLD.source_kind OR NEW.source_id IS NOT OLD.source_id
 OR NEW.owner_principal_id IS NOT OLD.owner_principal_id OR NEW.input_at IS NOT OLD.input_at
 BEGIN SELECT RAISE(ABORT,'The source, owner and input time of an intake row cannot change'); END''',
    '''CREATE TRIGGER intake_ledger_completion_fixed BEFORE UPDATE ON intake_ledger
 WHEN OLD.completed_at IS NOT NULL AND NEW.completed_at IS NOT OLD.completed_at
 BEGIN SELECT RAISE(ABORT,'A completed intake row keeps its completion time'); END''',
    '''CREATE TRIGGER intake_ledger_no_delete BEFORE DELETE ON intake_ledger
 BEGIN SELECT RAISE(ABORT,'Intake rows cannot be deleted'); END''',
    '''CREATE TABLE intake_start (
 id TEXT PRIMARY KEY CHECK(id='service'),
 started_at TEXT NOT NULL)''',
    '''CREATE TRIGGER intake_start_immutable BEFORE UPDATE ON intake_start
 BEGIN SELECT RAISE(ABORT,'The intake start time cannot change'); END''',
    '''CREATE TRIGGER intake_start_retained BEFORE DELETE ON intake_start
 BEGIN SELECT RAISE(ABORT,'The intake start row cannot be deleted'); END''',
    '''CREATE TABLE inbox_reads (
 agent_id TEXT PRIMARY KEY REFERENCES agent_profiles(agent_id),
 last_read_at TEXT NOT NULL) STRICT''',
)


def started_at(uow):
    """The go-live time from which owner messages count.

    It is the stored ``intake_start`` row. An installation made after the upgrade step has no row, and the time of the
    installation itself stands in for it. This only reads.
    """
    start = uow.repository('intake_start').get('service')
    if start is not None:
        return start['started_at']
    return uow.repository('installation').get('service')['created_at']


def kind_of(source_id):
    """The source kind of an owner message, by the form of its ID."""
    return {'chat': 'owner_chat', 'message': 'owner_chat', 'thread': 'owner_thread'}.get(source_id.partition(':')[0], 'owner_note')


class IntakeLedger:
    """The rows of one existing unit of work; it never opens a transaction."""

    def __init__(self, uow):
        self.rows = uow.repository('intake_ledger')

    def get(self, source):
        return self.rows.get(tuple(source))

    def ensure(self, source, owner_principal_id, input_at, project_id=None):
        """The row of ``source``, created when absent.

        An existing row is returned unchanged, even when the owner, input time or project passed here differ.
        """
        row = self.get(source)
        if row is not None:
            return row
        kind, source_id = source
        return self.rows.insert({'source_kind': kind, 'source_id': source_id, 'owner_principal_id': owner_principal_id,
                                 'input_at': input_at, 'project_id': project_id})

    def save(self, row, changes, expected_revision):
        return self.rows.update((row['source_kind'], row['source_id']), changes, expected_revision=expected_revision)

    def record_refusal(self, source, item_key, fields):
        """How many times in a row ``item_key`` was refused for these missing ``fields``, this time included.

        This bumps the row revision: a later ``save`` needs the new one. A source with no row raises ``not_found``.
        """
        row = self.rows.get(tuple(source), required=True)
        fields = sorted(set(fields))
        previous = row['refusals_json'].get(item_key)
        count = previous['count'] + 1 if previous and previous['fields'] == fields else 1
        self.save(row, {'refusals_json': {**row['refusals_json'], item_key: {'fields': fields, 'count': count}}},
                  row['revision'])
        return count

    def clear_refusal(self, source, item_key):
        """Forget the refusals of ``item_key``.

        Removing a count bumps the row revision: a later ``save`` needs the new one. A source with no row, or an item
        with no count, does nothing.
        """
        row = self.get(source)
        if row is not None and item_key in row['refusals_json']:
            kept = {key: value for key, value in row['refusals_json'].items() if key != item_key}
            self.save(row, {'refusals_json': kept}, row['revision'])
