from __future__ import annotations

import json

from ..errors import InvalidRequestError, NotFoundError
from ..util import ensure, is_int, loads
from .appstate import application_dict
from .deltas import read_delta
from .records import decode_cursor, encode_cursor, must, one, text, uuid


def _record(conn, row):
    return json.loads(row["record"])


class Views:
    def __init__(self, layer):
        self.ctx = layer._ctx

    def get_admitted_run(self, run_id):
        text(run_id, "run_id")
        with self.ctx.store.reader() as conn:
            rows = conn.execute("SELECT result FROM overseer_operations WHERE operation_id GLOB 'run:*' AND "
                                "json_extract(result, '$.state')='linked' AND json_extract(result, '$.run_id')=? LIMIT 2",
                                (run_id,)).fetchall()
        must(len(rows) < 2, "evidence_unavailable", "multiple canonical admissions for the run")
        return json.loads(rows[0][0]) if rows else None

    def has_unbound_review_input(self, delta_id, revision):
        uuid(delta_id, "delta_id")
        ensure(is_int(revision, 1), "invalid delta revision")
        with self.ctx.store.reader() as conn:
            return one(conn, "SELECT 1 FROM overseer_inputs WHERE json_extract(record, '$.targets.delta_id')=? AND "
                       "json_extract(record, '$.targets.delta_revision')=? AND json_extract(record, '$.purpose') IN "
                       "('review','reopen') AND json_extract(record, '$.request_ref') IS NULL", delta_id, revision) is not None

    def get_delta_application(self, delta_id):
        """The application of the current acceptance."""
        uuid(delta_id, "delta_id")
        with self.ctx.store.reader() as conn:
            delta = one(conn, "SELECT * FROM deltas WHERE id=?", delta_id)
            ensure(delta, "delta not found", NotFoundError)
            rows = conn.execute("SELECT * FROM delta_applications WHERE delta_id=? AND accepted_revision=? AND "
                                "acceptance_ref=? LIMIT 2", (delta_id, delta["accepted_revision"],
                                                             delta["acceptance_ref"])).fetchall()
        if delta["decision"] != "accepted" or not rows:
            return None
        must(len(rows) == 1, "evidence_unavailable", "multiple applications match the current acceptance")
        return application_dict(rows[0])

    def _page(self, route, filters, limit, cursor, table, conditions, key, decode, newest_first=True):
        """One page in the order of the columns ``key``.

        ``conditions`` are pairs of SQL and its value; a cursor holds the ``key`` of the last item, and is good only for the
        same route and filters."""
        ensure(is_int(limit, 1, 100), "limit must be between 1 and 100")
        conditions, order = [*conditions], " DESC" if newest_first else ""
        if cursor is not None:
            after = self._position(route, filters, cursor)
            is_valid = (lambda value: is_int(value, 1)) if key[0] in ("revision", "ordinal") else (
                lambda value: isinstance(value, str))
            ensure(len(after) == len(key) and all(map(is_valid, after)), "invalid cursor position")
            marks = ",".join("?" * len(key))
            conditions.append((f"({','.join(key)}) {'<' if newest_first else '>'} ({marks})", *after))
        where = " AND ".join(condition[0] for condition in conditions)
        with self.ctx.store.reader() as conn:
            rows = conn.execute(f"SELECT * FROM ({table}) {where and 'WHERE ' + where} ORDER BY "
                                f"{','.join(name + order for name in key)} LIMIT ?",
                                (*(value for condition in conditions for value in condition[1:]), limit + 1)).fetchall()
            items = [decode(conn, row) for row in rows[:limit]]
        more = len(rows) > limit
        return {"schema_version": 1, "items": items, "next_cursor": encode_cursor(json.dumps(
            {"route": route, "filters": filters, "position": [rows[limit - 1][name] for name in key]},
            sort_keys=True, separators=(",", ":"))) if more else None,
            "complete": not more, "availability": "available", "gaps": []}

    @staticmethod
    def _position(route, filters, cursor):
        try:
            value = json.loads(decode_cursor(cursor)) if len(cursor) <= 4096 else None
            position = value.pop("position")
            if value == {"route": route, "filters": filters} and isinstance(position, list) and position:
                return position
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            raise InvalidRequestError("invalid or mismatched cursor") from exc
        raise InvalidRequestError("invalid or mismatched cursor")

    def list_batches(self, *, limit=20, cursor=None):
        return self._page("batches", {}, limit, cursor, "SELECT *, json_extract(record, '$.created_at') AS created_at FROM "
                          "overseer_batches", [], ("created_at", "id"), _record)

    def list_deltas(self, *, decision=None, limit=20, cursor=None):
        ensure(decision in (None, "undecided", "accepted", "rejected"), "invalid decision filter")
        return self._page("deltas", {"decision": decision}, limit, cursor, "SELECT * FROM deltas",
                          [("decision=?", decision)] if decision else [], ("created_at", "id"),
                          lambda conn, row: read_delta(conn, row["id"]))

    def list_applications(self, *, queue=None, delta_id=None, limit=20, cursor=None):
        ensure(queue in (None, "unimplemented"), "invalid queue filter")
        conditions = [("merge IS NULL AND phase != 'complete'",)] if queue else []
        if delta_id is not None:
            uuid(delta_id, "delta_id")
            conditions.append(("delta_id=?", delta_id))
        return self._page("applications", {"queue": queue, "delta_id": delta_id}, limit, cursor,
                          "SELECT * FROM delta_applications", conditions, ("created_at", "id"),
                          lambda conn, row: application_dict(row))

    def list_delta_revisions(self, delta_id, *, limit=20, cursor=None):
        uuid(delta_id, "id")
        return self._page("delta_revisions", {"id": delta_id}, limit, cursor, "SELECT * FROM overseer_delta_revisions",
                          [("delta_id=?", delta_id)], ("revision",), _record)

    def list_application_plans(self, application_id, *, limit=20, cursor=None):
        uuid(application_id, "id")
        return self._page("application_plans", {"id": application_id}, limit, cursor, "SELECT * FROM overseer_plan_revisions",
                          [("application_id=?", application_id)], ("revision",), _record)

    def list_application_events(self, application_id, *, limit=20, cursor=None):
        uuid(application_id, "application_id")
        return self._page("application_events", {"id": application_id}, limit, cursor,
                          "SELECT rowid AS ordinal, * FROM overseer_application_events",
                          [("application_id=?", application_id)], ("ordinal",), lambda conn, row: {
                              "id": row["id"], "created_at": row["created_at"], "record": loads(row["record"])},
                          newest_first=False)

    def list_inputs(self, *, delta_id=None, application_id=None, run_id=None, limit=20, cursor=None):
        filters = {"delta_id": delta_id, "application_id": application_id, "run_id": run_id}
        for name in ("delta_id", "application_id"):
            if filters[name] is not None:
                uuid(filters[name], name)
        if run_id is not None:
            text(run_id, "run_id")
        places = {"delta_id": "targets.delta_id", "application_id": "targets.application_id", "run_id": "run_id"}
        return self._page("inputs", filters, limit, cursor, "SELECT * FROM overseer_inputs", [
            (f"json_extract(record, '$.{places[name]}')=?", value) for name, value in filters.items() if value is not None],
            ("id",), _record, newest_first=False)
