from ..errors import InvalidRequestError, NotFoundError
from ..util import ensure, is_int, loads, unpack
from .records import (array, canonical, decode_cursor, encode_cursor, list_rows, must, mutate, number, obj, one, saved_record,
                      scope, text, texts, uuid, valid, version)

_MEANING = ("summary", "change_direction", "scope", "target_refs")


def delta_row(conn, delta_id):
    row = one(conn, "SELECT * FROM deltas WHERE id=?", delta_id)
    ensure(row, "delta not found", NotFoundError, id=delta_id)
    return row


def delta_revision(conn, delta_id, revision):
    row = one(conn, "SELECT record FROM overseer_delta_revisions WHERE delta_id=? AND revision=?", delta_id, revision)
    ensure(row, "delta revision not found", NotFoundError)
    return loads(row[0])


def read_delta(conn, delta_id, revision=None):
    row = delta_row(conn, delta_id)
    return {"schema_version": 1, **unpack(row, "acceptance_ref"),
            "revision": delta_revision(conn, delta_id, row["current_revision"] if revision is None else revision)}


def _check_revision(record):
    lists = ("target_refs", "proposal_ids", "uncertainties")
    names = ("summary", "change_direction", "created_at", "created_by")
    counts, refs = ("proposal_count", "event_count", "episode_count"), ("event_refs", "episode_refs")
    obj(record, "delta_revision", ("schema_version", "delta_id", "revision", "scope", "support_summary", "ranking_reason",
                                   *names, *lists))
    version(record)
    uuid(record["delta_id"], "delta_id")
    number(record["revision"], "revision")
    texts(record, "", *names)
    scope(record["scope"])
    for name in lists:
        array(record[name], name)
    for item in record["proposal_ids"]:
        uuid(item, "proposal_ids")
    valid(len(set(record["proposal_ids"])) == len(record["proposal_ids"]), "proposal_ids", "must contain distinct proposals")
    reason = record["ranking_reason"]
    valid(isinstance(reason, str) and len(reason.split()) <= 50, "ranking_reason", "must be at most 50 words")
    support = record["support_summary"]
    obj(support, "support_summary", (*counts, *refs))
    for name in counts:
        valid(is_int(support[name], 0), "support_summary." + name)
    for name in refs:
        array(support[name], "support_summary." + name)
        for item in support[name]:
            text(item, "support_summary." + name)


def _insert_revision(conn, record):
    """Refuses proposals of another delta, and a summary that does not count what supports these."""
    delta_id, proposal_ids, summary = record["delta_id"], record["proposal_ids"], record["support_summary"]
    supporting = []
    for proposal_id in proposal_ids:
        proposal = saved_record(conn, "proposed_deltas", proposal_id)
        ensure(proposal, "proposal not found", NotFoundError, id=proposal_id)
        owner = one(conn, "SELECT m.delta_id FROM overseer_memberships m JOIN deltas d ON d.id=m.delta_id AND "
                    "d.current_revision=m.revision WHERE m.proposal_id=? AND m.delta_id != ?", proposal_id, delta_id)
        must(not owner, "invalid_transition", "proposal already belongs to another delta", proposal_id=proposal_id,
             delta_id=owner and owner[0])
        supporting += [link["ref"] for link in proposal["sources"] if link["role"] == "supporting"]
    exact = summary["proposal_count"] == len(proposal_ids)
    for kind, field in (("event", "origin_event_id"), ("episode", "episode_id")):
        found, refs = {ref[field] for ref in supporting} - {None}, summary[kind + "_refs"]
        exact &= summary[kind + "_count"] == len(refs) == len(found) and set(refs) == found
    valid(exact, "support_summary", "must match distinct supporting event and episode references")
    conn.execute("INSERT INTO overseer_delta_revisions VALUES (?,?,?)", (delta_id, record["revision"], canonical(record)))
    conn.executemany("INSERT INTO overseer_memberships VALUES (?,?,?)",
                     [(delta_id, record["revision"], proposal_id) for proposal_id in proposal_ids])


class Deltas:
    def __init__(self, ctx):
        self.ctx = ctx

    def create(self, record: dict, operation_id: str):
        _check_revision(record)
        valid(record["revision"] == 1, "revision", "must be 1 for creation")
        valid(record["proposal_ids"], "proposal_ids", "must contain at least one proposal on creation")
        delta_id, now = record["delta_id"], record["created_at"]

        def write(conn):
            must(not one(conn, "SELECT 1 FROM deltas WHERE id=?", delta_id), "operation_conflict", "delta ID already exists")
            conn.execute("INSERT INTO deltas VALUES (?,1,'undecided',NULL,NULL,?,?)", (delta_id, now, now))
            _insert_revision(conn, record)
            return read_delta(conn, delta_id)
        return mutate(self.ctx, operation_id, "deltas.create", record, write)

    def revise(self, record: dict, expected_revision: int, operation_id: str):
        _check_revision(record)
        number(expected_revision, "expected_revision")
        delta_id = record["delta_id"]

        def write(conn):
            row = delta_row(conn, delta_id)
            must(row["current_revision"] == expected_revision == record["revision"] - 1, "stale_revision",
                 "delta revision changed", current_revision=row["current_revision"])
            previous = delta_revision(conn, delta_id, expected_revision)
            must(row["decision"] == "undecided" or set(previous["proposal_ids"]) <= set(record["proposal_ids"]),
                 "invalid_transition", "decided-delta membership cannot be detached")
            same = all(record[name] == previous[name] for name in _MEANING)
            must(same or row["decision"] != "rejected", "invalid_transition",
                 "rejected meaning cannot change before reopening")
            must(same or not one(conn, "SELECT 1 FROM delta_applications WHERE delta_id=? AND phase='complete'", delta_id),
                 "invalid_transition", "completed delta meaning cannot change; create a new delta")
            _insert_revision(conn, record)
            conn.execute("UPDATE deltas SET current_revision=?, updated_at=? WHERE id=?",
                         (record["revision"], record["created_at"], delta_id))
            return read_delta(conn, delta_id)
        return mutate(self.ctx, operation_id, "deltas.revise", {"record": record, "expected_revision": expected_revision},
                      write)

    def get(self, id: str, revision: int | None = None, history_limit: int = 50, history_cursor: str | None = None):
        uuid(id, "id")
        if revision is not None:
            number(revision, "revision")
        ensure(is_int(history_limit, 1, 200), "history_limit must be between 1 and 200")
        after = 0
        if history_cursor is not None:
            try:
                delta_id, position = decode_cursor(history_cursor).split(":", 1)
                after = int(position) if delta_id == id and position.isdigit() else 0
            except Exception as exc:
                raise InvalidRequestError("invalid history cursor") from exc
            ensure(after, "invalid history cursor")
        with self.ctx.store.reader() as conn:
            result = read_delta(conn, id, revision)
            rows = conn.execute(
                "SELECT r.rowid AS ordinal, r.* FROM overseer_owner_responses r JOIN overseer_inputs i ON i.id=r.binding_id "
                "WHERE r.rowid > ? AND json_extract(i.record, '$.targets.delta_id')=? ORDER BY r.rowid LIMIT ?",
                (after, id, history_limit + 1)).fetchall()
        more = len(rows) > history_limit
        return {**result, "decision_history": [
            {"binding_id": row["binding_id"], "canonical_digest": row["digest"], "response": loads(row["record"]),
             "result": loads(row["result"])} for row in rows[:history_limit]],
            "history_next_cursor": encode_cursor(f"{id}:{rows[history_limit - 1]['ordinal']}") if more else None,
            "history_complete": not more}

    def list(self, limit: int = 50, cursor: str | None = None):
        return list_rows(self.ctx, "deltas", limit, cursor, lambda conn, row: read_delta(conn, row["id"]))
