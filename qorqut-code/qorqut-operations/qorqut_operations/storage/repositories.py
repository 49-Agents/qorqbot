from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any

from qorqut_operations.contracts import DomainError, canonical_bytes, utc_now

UNSET = object()


def decode_row(row) -> dict[str, Any] | None:
    if row is None:
        return None
    return {name: json.loads(value) if value is not None and name.endswith("_json") else value
            for name, value in dict(row).items() if name != "scope_key"}


def _conflict(current=None):
    return DomainError("revision_conflict", "Resource changed", current_revision=current)


def _where(values):
    condition = " AND ".join(f'"{name}" IS NULL' if value is None else f'"{name}" = ?' for name, value in values.items())
    return condition or "1", [value for value in values.values() if value is not None]


class Repository:
    def __init__(self, uow, table: str, project_id=UNSET):
        assembly = uow.database.assembly
        if table not in assembly.tables:
            raise ValueError("Unknown repository")
        self.uow, self.table, self.spec = uow, table, assembly.tables[table]
        self.columns = uow.database.columns(table)
        self.project_id = uow.project_id if project_id is UNSET else project_id
        self._own_keys = [name for name in self.spec.keys if name != self.spec.scope_column]
        if self.spec.scope_column:
            if uow.project_id is not UNSET and self.project_id != uow.project_id:
                raise DomainError("forbidden", "Repository scope cannot differ from invocation scope")
            if self.project_id is UNSET:
                raise DomainError("scope_required", "A scoped repository requires an explicit project namespace")

    def _encoded(self, values):
        if unknown := values.keys() - self.columns:
            raise ValueError(f"Unknown fields for {self.table}: {sorted(unknown)}")
        return {name: value if value is None or not name.endswith("_json")
                else canonical_bytes(json.loads(value) if isinstance(value, str) else value).decode()
                for name, value in values.items()}

    def _scoped(self, values):
        values = dict(values or {})
        if values.keys() - self.columns:
            raise ValueError("Unknown filter field")
        if scope := self.spec.scope_column:
            if values.setdefault(scope, self.project_id) != self.project_id:
                raise DomainError("forbidden", "Resource is outside the repository scope")
        return values

    def _key(self, key):
        names = tuple(self._own_keys)
        if isinstance(key, Mapping):
            if key.keys() != set(names):
                raise ValueError(f"Key requires exactly {names}")
            return self._scoped(key)
        if len(names) == 1:
            key = (key,)
        elif not isinstance(key, tuple) or len(key) != len(names):
            raise ValueError(f"Composite key requires {names}")
        return self._scoped(zip(names, key))

    def get(self, key, *, required: bool = False):
        condition, parameters = _where(self._key(key))
        row = self.uow.connection.execute(f'SELECT * FROM "{self.table}" WHERE {condition}', parameters).fetchone()
        if row is None and required:
            raise DomainError("not_found", "Resource does not exist")
        return decode_row(row)

    def get_many(self, ids) -> dict[str, dict[str, Any]]:
        """By id, the rows of this scope that exist, each as ``get`` gives it."""
        name, = self._own_keys
        condition, parameters = _where(self._scoped({}))
        rows = self.uow.connection.execute(
            f'SELECT * FROM "{self.table}" WHERE {condition} AND "{name}" IN (SELECT value FROM json_each(?))',
            (*parameters, json.dumps([*ids])))
        return {row[name]: decode_row(row) for row in rows}

    def list(self, *, filters=None, limit: int = 50, order_by=(), descending: bool = False):
        if type(limit) is not int or not 0 < limit <= 200:
            raise DomainError("validation_error", "List limit must be between 1 and 200")
        order = tuple(order_by) or [name for name in ("created_at", *self.spec.keys) if name in self.columns]
        if not self.columns.issuperset(order):
            raise ValueError("Unknown ordering column")
        condition, parameters = _where(self._scoped(filters))
        ordering = ", ".join(f'"{name}" {"DESC" if descending else "ASC"}' for name in order)
        rows = self.uow.connection.execute(
            f'SELECT * FROM "{self.table}" WHERE {condition} ORDER BY {ordering} LIMIT ?', (*parameters, limit))
        return [decode_row(row) for row in rows]

    def insert(self, values: Mapping[str, Any]):
        self.uow.require_write()
        now = utc_now()
        defaults = {name: now for name in ("created_at", "updated_at") if name in self.columns}
        if self.spec.revision_column:
            defaults[self.spec.revision_column] = 1
        row = self._encoded({**defaults, **self._scoped(values)})
        columns = ", ".join(f'"{name}"' for name in row)
        self.uow.connection.execute(f'INSERT INTO "{self.table}" ({columns}) VALUES ({", ".join("?" * len(row))})', [*row.values()])
        return self.get({name: row[name] for name in self._own_keys}, required=True)

    def _current(self, key, expected_revision):
        current, filters, revision = self.get(key, required=True), self._key(key), self.spec.revision_column
        if revision:
            if type(expected_revision) is not int or expected_revision < 1:
                raise DomainError("validation_error", "expected_revision is required")
            if current[revision] != expected_revision:
                raise _conflict(current[revision])
            filters[revision] = expected_revision
        return current, filters

    def _require_mutable(self):
        self.uow.require_write()
        if not self.spec.mutable:
            raise DomainError("immutable_record", "This record is append-only")

    def _change(self, statement, parameters, filters):
        condition, more = _where(filters)
        if self.uow.connection.execute(f"{statement} WHERE {condition}", [*parameters, *more]).rowcount != 1:
            raise _conflict()

    def update(self, key, changes: Mapping[str, Any], *, expected_revision: int | None = None, force_revision=False):
        """Leaves a row that would not change as it is, unless ``force_revision`` still advances its revision."""
        self._require_mutable()
        revision = self.spec.revision_column
        fixed = {*self.spec.keys, "created_at", "created_by", self.spec.scope_column, revision}
        if changes.keys() & (fixed | self.uow.database.assembly.immutable_fields.get(self.table, frozenset())):
            raise DomainError("validation_error", "Immutable identity, scope, or revision fields cannot be updated")
        changes = self._encoded(changes)
        current, filters = self._current(key, expected_revision)
        if changes == self._encoded({name: current[name] for name in changes}) and not (force_revision and revision):
            return current
        if "updated_at" in self.columns:
            changes["updated_at"] = utc_now()
        if revision:
            changes[revision] = expected_revision + 1
        assignments = ", ".join(f'"{name}" = ?' for name in changes)
        self._change(f'UPDATE "{self.table}" SET {assignments}', changes.values(), filters)
        return self.get(key, required=True)

    def delete(self, key, *, expected_revision: int | None = None):
        self._require_mutable()
        current, filters = self._current(key, expected_revision)
        self._change(f'DELETE FROM "{self.table}"', (), filters)
        return current
