from __future__ import annotations

import base64
import json
from uuid import UUID

from ..errors import AgenticError, InvalidRequestError, NotFoundError, ValidationFailedError
from ..util import canonical_json, check_operation_id, ensure, is_int, loads, matches, sha256_hex

SHA256 = r"[0-9a-f]{64}\Z"
COMMIT = r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z"


def valid(ok, field, message="is invalid"):
    ensure(ok, f"{field} {message}", ValidationFailedError, field=field)


def must(ok, code, message, **details):
    ensure(ok, message, AgenticError, code=code, **details)


def obj(value, field, required):
    valid(isinstance(value, dict), field, "must be an object")
    missing = sorted(set(required) - value.keys())
    valid(not missing, field, "is missing " + ", ".join(missing))


def text(value, field):
    valid(isinstance(value, str) and value.strip(), field, "must be a nonempty string")


def texts(record, prefix, *names):
    for name in names:
        text(record[name], prefix + name)


def uuid(value, field):
    try:
        ok = isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        ok = False
    valid(ok, field, "must be a canonical UUID")


def array(value, field):
    valid(isinstance(value, list), field, "must be an array")


def number(value, field):
    valid(is_int(value, 1), field)


def hashes(value, field, path_field=None):
    valid(isinstance(value, dict), field)
    for path, sha in value.items():
        text(path, path_field or field)
        valid(matches(SHA256, sha), field)


def version(record):
    valid(is_int(record.get("schema_version"), 1, 1), "schema_version", "must be 1")


def namespace(value, field):
    obj(value, field, ("kind", "project_id"))
    valid(value["kind"] == "project" or value["kind"] == "global" and value["project_id"] is None, field)
    if value["kind"] == "project":
        uuid(value["project_id"], field + ".project_id")


def scope(value):
    lists = ("project_ids", "work_types", "workflow_refs", "conditions", "exceptions")
    obj(value, "scope", ("description", *lists))
    text(value["description"], "scope.description")
    for name in lists:
        array(value[name], "scope." + name)
        for item in value[name]:
            text(item, "scope." + name)


def _source(ref):
    required = ("provider", "kind", "record_id", "revision", "content_hash")
    optional = ("origin_event_id", "episode_id", "actor_id", "actor_kind", "occurred_at")
    obj(ref, "source.ref", (*required, *optional, "locator", "scope", "provenance", "availability", "namespace"))
    texts(ref, "source.ref.", *required, *(name for name in optional if ref[name] is not None))
    origin = ref["provenance"]
    valid(isinstance(ref["locator"], dict) and isinstance(origin, dict), "source.ref",
          "requires locator and provenance objects")
    obj(origin, "source.ref.provenance", ("producer_id", "original_refs", "overseer_origin"))
    if origin["producer_id"] is not None:
        text(origin["producer_id"], "source.ref.provenance.producer_id")
    array(origin["original_refs"], "source.ref.provenance.original_refs")
    valid(origin["overseer_origin"] is None or isinstance(origin["overseer_origin"], bool),
          "source.ref.provenance.overseer_origin")
    scope(ref["scope"])
    text(ref["availability"], "source.ref.availability")
    namespace(ref["namespace"], "source.ref.namespace")


def sources(links):
    for link in links:
        obj(link, "source", ("ref", "role"))
        valid(link["role"] in ("supporting", "contextual", "contrary"), "source.role")
        _source(link["ref"])
        valid(link["ref"]["provenance"]["overseer_origin"] is not True, "sources",
              "must not include Overseer-origin extraction material")
    valid(any(link["role"] == "supporting" for link in links), "sources", "must include a supporting reference")


def canonical(value):
    try:
        return canonical_json(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidRequestError("record must be finite JSON") from exc


def digest(value):
    return sha256_hex(canonical(value).encode())


def is_reserved(operation_id):
    """The operation IDs under which ``runs`` keeps the admitted invocations."""
    return operation_id.lower().startswith("run:")


def one(conn, sql, *args):
    return conn.execute(sql, args).fetchone()


def saved_records(conn, table, column, value):
    """The records whose ``column`` is ``value``, the oldest first."""
    return [json.loads(row[0]) for row in conn.execute(f"SELECT record FROM {table} WHERE {column}=? ORDER BY rowid", (value,))]


def saved_record(conn, table, record_id):
    return next(iter(saved_records(conn, table, "id", record_id)), None)


def saved_result(conn, operation_id, fingerprint):
    """What an operation ID has already given; refused when it was used for something else."""
    row = one(conn, "SELECT fingerprint, result FROM overseer_operations WHERE operation_id=?", operation_id)
    must(not row or row["fingerprint"] == fingerprint, "operation_conflict", "operation ID was used for different input")
    return row and json.loads(row["result"])


def _targets(conn, operation, payload):
    """The application, delta and run a change is about, for the admission guard."""
    if operation in ("proposals.record", "materials.record", "coverage.record", "review.save_batch"):
        return {}
    if operation == "owner_response":
        targets = (saved_record(conn, "overseer_inputs", payload["binding_id"]) or {}).get("targets", {})
        return {name: targets.get(name) for name in ("application_id", "delta_id")}
    record = payload.get("record", payload)
    record = record if isinstance(record, dict) else {}
    targets = record.get("targets") or {}
    return {"application_id": payload.get("application_id") or targets.get("application_id"),
            "delta_id": payload.get("delta_id") or targets.get("delta_id") or record.get("delta_id"),
            "run_id": payload.get("run_id") or record.get("run_id")}


def mutate(ctx, operation_id, operation, payload, write):
    """Runs ``write(conn)`` once for each operation ID, in a transaction under the exclusive lock."""
    check_operation_id(operation_id)
    ensure(not is_reserved(operation_id), "operation ID uses the reserved invocation namespace")
    fingerprint = digest({"operation": operation, "payload": payload})
    with ctx.store.lock(exclusive=True), ctx.store.transaction() as conn:
        saved = saved_result(conn, operation_id, fingerprint)
        if saved is not None:
            return saved
        ctx.guard_overseer_admission(conn, **_targets(conn, operation, payload))
        result = write(conn)
        conn.execute("INSERT INTO overseer_operations VALUES (?,?,?,?)",
                     (operation_id, fingerprint, canonical(result), ctx.now()))
        return result


def record_once(ctx, operation_id, operation, record, table, *fields, message="record already exists"):
    """Saves an immutable record; ``fields`` are those that its row holds beside the record itself."""
    def write(conn):
        must(not one(conn, f"SELECT 1 FROM {table} WHERE id=?", record["id"]), "operation_conflict", message)
        # Only here, because ``mutate`` judges the operation ID before the record.
        row = {"id": record["id"], "record": canonical(record), **{name: record[name] for name in fields}}
        conn.execute(f"INSERT INTO {table}({','.join(row)}) VALUES ({','.join('?' * len(row))})", (*row.values(),))
        return record
    return mutate(ctx, operation_id, operation, record, write)


def get_record(ctx, table, record_id):
    uuid(record_id, "id")
    with ctx.store.reader() as conn:
        record = saved_record(conn, table, record_id)
    ensure(record is not None, "record not found", NotFoundError, id=record_id)
    return record


def encode_cursor(value):
    return base64.urlsafe_b64encode(value.encode()).decode()


def decode_cursor(cursor):
    return base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True).decode()


def list_rows(ctx, table, limit, cursor, decode):
    """A page of a table in the order of its ids; ``decode(conn, row)`` gives the item."""
    ensure(is_int(limit, 1, 200), "limit must be between 1 and 200")
    after = ""
    if cursor is not None:
        try:
            after = decode_cursor(cursor)
            uuid(after, "cursor")
        except Exception as exc:
            raise InvalidRequestError("invalid cursor") from exc
    with ctx.store.reader() as conn:
        rows = conn.execute(f"SELECT * FROM {table} WHERE id > ? ORDER BY id LIMIT ?", (after, limit + 1)).fetchall()
        items = [decode(conn, row) for row in rows[:limit]]
    more = len(rows) > limit
    return {"items": items, "next_cursor": encode_cursor(rows[limit - 1]["id"]) if more else None, "complete": not more,
            "availability": "available"}


class Proposals:
    _table = "proposed_deltas"

    def __init__(self, ctx):
        self.ctx = ctx

    def record(self, record: dict, operation_id: str):
        names = ("extraction_run_id", "summary", "change_direction", "observed_fact", "interpretation", "created_at",
                 "created_by")
        obj(record, "proposal", ("schema_version", "id", *names, "scope", "target_refs", "origin_type", "sources"))
        version(record)
        uuid(record["id"], "id")
        texts(record, "", *names)
        scope(record["scope"])
        array(record["target_refs"], "target_refs")
        valid(record["origin_type"] in ("direct_instruction", "stated_preference", "decision", "inferred_preference",
                                        "inferred_improvement"), "origin_type")
        array(record["sources"], "sources")
        sources(record["sources"])
        return record_once(self.ctx, operation_id, "proposals.record", record, self._table, "extraction_run_id",
                           "created_at", "created_by", message="proposal ID already exists")

    def get(self, id: str):
        return get_record(self.ctx, self._table, id)

    def list(self, limit: int = 50, cursor: str | None = None):
        return list_rows(self.ctx, self._table, limit, cursor, lambda conn, row: loads(row["record"]))
