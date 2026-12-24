"""The generic support for a transform that REMOVES objects (tables, with their indexes and triggers) from the store.

A removal transform declares ``REMOVES``, the ``(type, name)`` keys it takes out, and records their definitions: the DDL
it needs to put them back. It provides, besides the usual ``NAME``, ``OBJECTS`` (empty unless it also adds), ``forward``,
``backward`` and ``held_rows``:

* ``restore(contributions)``: the build's contributions, in order, with the removed objects put back where they stood. The
  chain uses it to derive the states from before the removal, as ``strip`` derives the states before an addition. Use
  ``restored`` to insert a contribution at the right place.
* ``forward``: ``drop(connection, REMOVES)``. Rows go with the tables: whoever needs them exports them first (a pure
  ``export_*(connection, dest_dir)`` function the upgrade's pre-step calls), never a transform.
* ``backward``: ``recreate(connection, DEFINITIONS)``. The objects come back empty and exactly as recorded.

The chain refuses a removal transform whose declared keys are not exactly the objects that differ between the two states.
Run the transform after any transform that takes the references to the removed tables out of the tables that stay."""
from __future__ import annotations

from qorqut_operations.contracts import DomainError


def restored(contributions, contribution, *, before=None):
    """``contributions`` with ``contribution`` inserted ahead of the one owned by ``before`` (at the end when None or absent)."""
    result = list(contributions)
    for position, existing in enumerate(result):
        if before is not None and existing.owner == before:
            result.insert(position, contribution)
            return result
    result.append(contribution)
    return result


def drop(connection, keys):
    """Drop the tables among ``keys`` (their indexes and triggers go with them) and any other listed index or trigger. Refuses,
    changing nothing, when one is not in the store."""
    present = {(kind, name) for kind, name in connection.execute("SELECT type, name FROM sqlite_master")}
    absent = sorted(set(keys) - present)
    if absent:
        raise DomainError('invalid_database', 'The store lacks objects the upgrade removes: ' + ', '.join(f'{kind} {name}' for kind, name in absent))
    tables = [name for kind, name in keys if kind == 'table']
    owners = {name: owner for name, owner in connection.execute("SELECT name, tbl_name FROM sqlite_master WHERE type IN ('index','trigger')")}
    for kind, name in sorted(keys):
        if kind in ('index', 'trigger') and owners.get(name) not in tables:
            connection.execute(f'DROP {kind.upper()} "{name}"')
    for name in tables:
        connection.execute(f'DROP TABLE "{name}"')


def recreate(connection, definitions):
    """Create the objects from their recorded definitions, in the order given (a table before its indexes and triggers)."""
    for sql in definitions:
        connection.execute(sql)
