"""Text versions and project events in the shared history library, on the connection of the caller and in its transaction. A
namespace says where a history is stored, not who may read it."""

from __future__ import annotations

from datetime import datetime
import json

from qorqut_docs_versioning import HistoryStore, NotFound

from qorqut_operations.records.locate import namespace as _namespace

BASELINE_AUTHOR = "system:history-baseline"
EXTERNAL_AUTHOR = "system:external-content"


def namespace(project_id):
    return _namespace(project_id or None)


def latest(connection, space, document_id):
    try:
        return HistoryStore(connection).get_document(space, document_id)
    except NotFound:
        return None


def aware(value):
    """``value`` if it is an ISO timestamp with an offset, else None."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return value if moment.utcoffset() is not None else None


def save_text(connection, space, document_id, text, author, reason, *, before=None, drift_author=None, drift_reason=None):
    """The latest version, which is a new one unless it already holds ``text``.

    ``before`` is the proven content before the change. It becomes the first version where there is none, and where it is not
    what the latest one holds, a version of its own by ``drift_author``, if that is given."""
    current = latest(connection, space, document_id)

    def save(content, by, why):
        return HistoryStore(connection).save_document(space, document_id, content, by, reason=why,
                                                      expected_version=current.version if current else 0)

    if before not in (None, text):
        if current is None:
            current = save(before, BASELINE_AUTHOR, "History baseline: content before the first tracked change")
        elif drift_author and current.content != before:
            current = save(before, drift_author, drift_reason)
    return current if current is not None and current.content == text else save(text, author, reason)


def append_event(connection, project_id, event_id, kind, actor_id, summary, *, subject_type, subject_id, occurred_at, data=None):
    """Records nothing for Global, without an actor, or when the time is not known exactly."""
    if not project_id or not actor_id or aware(occurred_at) is None:
        return None
    return HistoryStore(connection).append_event(
        project_id, event_id, kind, actor_id, summary, subject_type=subject_type, subject_id=subject_id, occurred_at=occurred_at,
        data={name: value for name, value in (data or {}).items() if value is not None})


class SqlDocuments:
    """Tables whose rows are documents: some fields of a row, as JSON text, have a history. ``descriptors`` maps a table to the prefix
    of its history ids, its key column and those fields."""

    def __init__(self, descriptors):
        self.descriptors = {}
        for table, (prefix, key, fields) in dict(descriptors).items():
            if not fields or not all(isinstance(name, str) for name in (table, prefix, key, *fields)):
                raise TypeError("A SQL document descriptor is (history prefix, key column, projected field names)")
            self.descriptors[table] = prefix, key, tuple(fields)

    def __iter__(self):
        return iter(self.descriptors)

    def document_id(self, table, row):
        prefix, key, _ = self.descriptors[table]
        return f"{prefix}:{row[key]}"

    def projection(self, table, row):
        *_, fields = self.descriptors[table]
        return json.dumps({name: row.get(name) for name in fields}, ensure_ascii=False, sort_keys=True, indent=2) + "\n"

    def capture(self, connection, table, before, after, *, author, operation):
        row = after or before
        place = connection, namespace(row.get("project_id")), self.document_id(table, row)
        old = self.projection(table, before) if before else None
        if after is None:
            if old is not None and latest(*place) is None:
                save_text(*place, old, BASELINE_AUTHOR, "History baseline: content before deletion; earlier history not recorded")
            return None
        revision = after.get("revision")
        reason = operation if revision is None else f"{operation}; {table} revision {revision}"
        return save_text(*place, self.projection(table, after), author, reason, before=old)
