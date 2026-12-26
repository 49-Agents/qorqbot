"""Bounded, read-only queries for the host's Overseer presentation layer."""
from __future__ import annotations

import base64
import json

from ..errors import AgenticError, InvalidRequestError, NotFoundError
from . import validation as v
from .appstate import _application
from .deltas import _read


# The orders of a list: the row columns its cursor holds, their type, the condition for the rows after a cursor, and the sorting.
NEWEST = (('created_at', 'id'), str, '(created_at, id) < (?, ?)', 'created_at DESC, id DESC')
LATEST_REVISION = (('revision',), int, 'revision < ?', 'revision DESC')
AS_RECORDED = (('ordinal',), int, 'rowid > ?', 'rowid')
BY_ID = (('id',), str, 'id > ?', 'id')


def _record(conn, row):
    return json.loads(row['record'])


class Views:
    def __init__(self, layer):
        self.ctx = layer._ctx

    def get_admitted_run(self, run_id):
        v.string(run_id, 'run_id')
        with self.ctx.store.reader() as conn:
            rows = conn.execute("""SELECT result FROM overseer_operations
                WHERE operation_id GLOB 'run:*' AND json_extract(result, '$.state')='linked'
                  AND json_extract(result, '$.run_id')=? LIMIT 2""", (run_id,)).fetchall()
        if len(rows) > 1:
            raise AgenticError('multiple canonical admissions for the run', code='evidence_unavailable')
        return json.loads(rows[0]['result']) if rows else None

    def has_unbound_review_input(self, delta_id, revision):
        v.uuid(delta_id, 'delta_id')
        if type(revision) is not int or revision < 1:
            raise InvalidRequestError('invalid delta revision')
        with self.ctx.store.reader() as conn:
            row = conn.execute('''SELECT 1 FROM overseer_inputs
                WHERE json_extract(record,'$.targets.delta_id')=?
                  AND json_extract(record,'$.targets.delta_revision')=?
                  AND json_extract(record,'$.purpose') IN ('review','reopen')
                  AND json_extract(record,'$.request_ref') IS NULL LIMIT 1''', (delta_id, revision)).fetchone()
        return row is not None

    def get_delta_application(self, delta_id):
        v.uuid(delta_id, 'delta_id')
        with self.ctx.store.reader() as conn:
            delta = conn.execute('SELECT decision, accepted_revision, acceptance_ref FROM deltas WHERE id=?', (delta_id,)).fetchone()
            if delta is None:
                raise NotFoundError('delta not found')
            if delta['decision'] != 'accepted':
                return None
            rows = conn.execute('''SELECT * FROM delta_applications WHERE delta_id=? AND accepted_revision=?
                AND acceptance_ref=? LIMIT 2''', (delta_id, delta['accepted_revision'], delta['acceptance_ref'])).fetchall()
        if len(rows) > 1:
            raise AgenticError('multiple applications match the current acceptance', code='evidence_unavailable')
        return _application(rows[0]) if rows else None

    @staticmethod
    def _cursor(route, filters, cursor):
        if cursor is None:
            return None
        try:
            if not isinstance(cursor, str) or len(cursor) > 4096:
                raise ValueError('invalid cursor size')
            raw = base64.b64decode(cursor.encode('ascii'), altchars=b'-_', validate=True)
            value = json.loads(raw.decode('utf-8'))
            if (not isinstance(value, dict) or set(value) != {'route', 'filters', 'position'}
                    or value['route'] != route or value['filters'] != filters
                    or not isinstance(value['position'], list) or not value['position']):
                raise ValueError('invalid cursor')
            return value['position']
        except (ValueError, TypeError, UnicodeError, AttributeError) as exc:
            raise InvalidRequestError('invalid or mismatched cursor') from exc

    @staticmethod
    def _encode(route, filters, position):
        raw = json.dumps({'route': route, 'filters': filters, 'position': position},
                         sort_keys=True, separators=(',', ':')).encode()
        return base64.urlsafe_b64encode(raw).decode('ascii')

    def _page(self, route, filters, limit, cursor, select, order, decode, where=()):
        """One page of the ``select`` rows that meet every ``(condition, *values)`` of ``where``, in one of the orders below."""
        columns, kind, after, sorting = order
        if type(limit) is not int or not 1 <= limit <= 100:
            raise InvalidRequestError('limit must be between 1 and 100')
        position = self._cursor(route, filters, cursor)
        conditions = [*where]
        if position is not None:
            if len(position) != len(columns) or any(type(x) is not kind or kind is int and x < 1 for x in position):
                raise InvalidRequestError('invalid cursor position')
            conditions.append((after, *position))
        clause = ' WHERE ' + ' AND '.join(condition for condition, *_ in conditions) if conditions else ''
        values = [value for _, *given in conditions for value in given]
        with self.ctx.store.reader() as conn:
            rows = conn.execute(f'{select}{clause} ORDER BY {sorting} LIMIT ?', (*values, limit + 1)).fetchall()
            more = len(rows) > limit
            rows = rows[:limit]
            items = [decode(conn, row) for row in rows]
        next_cursor = self._encode(route, filters, [rows[-1][name] for name in columns]) if more else None
        return {'schema_version': 1, 'items': items, 'next_cursor': next_cursor,
                'complete': not more, 'availability': 'available', 'gaps': []}

    def list_batches(self, *, limit=20, cursor=None):
        return self._page('batches', {}, limit, cursor,
                          "SELECT id, record, json_extract(record,'$.created_at') AS created_at FROM overseer_batches", NEWEST, _record)

    def list_deltas(self, *, decision=None, limit=20, cursor=None):
        if decision not in (None, 'undecided', 'accepted', 'rejected'):
            raise InvalidRequestError('invalid decision filter')
        return self._page('deltas', {'decision': decision}, limit, cursor, 'SELECT id, created_at FROM deltas', NEWEST,
                          lambda conn, row: _read(conn, row['id']), [('decision=?', decision)] if decision else [])

    def list_applications(self, *, queue=None, delta_id=None, limit=20, cursor=None):
        if queue not in (None, 'unimplemented'):
            raise InvalidRequestError('invalid queue filter')
        where = [("merge IS NULL AND phase != 'complete'",)] if queue else []
        if delta_id is not None:
            v.uuid(delta_id, 'delta_id')
            where.append(('delta_id=?', delta_id))
        return self._page('applications', {'queue': queue, 'delta_id': delta_id}, limit, cursor, 'SELECT * FROM delta_applications',
                          NEWEST, lambda conn, row: _application(row), where)

    def list_delta_revisions(self, delta_id, *, limit=20, cursor=None):
        v.uuid(delta_id, 'id')
        return self._page('delta_revisions', {'id': delta_id}, limit, cursor, 'SELECT revision, record FROM overseer_delta_revisions',
                          LATEST_REVISION, _record, [('delta_id=?', delta_id)])

    def list_application_plans(self, application_id, *, limit=20, cursor=None):
        v.uuid(application_id, 'id')
        return self._page('application_plans', {'id': application_id}, limit, cursor, 'SELECT revision, record FROM overseer_plan_revisions',
                          LATEST_REVISION, _record, [('application_id=?', application_id)])

    def list_application_events(self, application_id, *, limit=20, cursor=None):
        v.uuid(application_id, 'application_id')
        return self._page('application_events', {'id': application_id}, limit, cursor,
                          'SELECT rowid AS ordinal, id, created_at, record FROM overseer_application_events', AS_RECORDED,
                          lambda conn, row: {'id': row['id'], 'created_at': row['created_at'], 'record': json.loads(row['record'])},
                          [('application_id=?', application_id)])

    def list_inputs(self, *, delta_id=None, application_id=None, run_id=None, limit=20, cursor=None):
        where = []
        for name, value, path, check in (('delta_id', delta_id, '$.targets.delta_id', v.uuid),
                                         ('application_id', application_id, '$.targets.application_id', v.uuid),
                                         ('run_id', run_id, '$.run_id', v.string)):
            if value is not None:
                check(value, name)
                where.append((f"json_extract(record, '{path}')=?", value))
        return self._page('inputs', {'delta_id': delta_id, 'application_id': application_id, 'run_id': run_id}, limit, cursor,
                          'SELECT id, record FROM overseer_inputs', BY_ID, _record, where)
