from qorqut_operations.contracts import DomainError


def restored(contributions, contribution, *, before=None):
    """``contribution`` goes ahead of the one that ``before`` owns, or at the end."""
    result = list(contributions)
    place = next((index for index, item in enumerate(result) if before is not None and item.owner == before), len(result))
    result.insert(place, contribution)
    return result


def drop(connection, keys):
    absent = sorted(set(keys) - {(kind, name) for kind, name in connection.execute('SELECT type, name FROM sqlite_master')})
    if absent:
        raise DomainError('invalid_database', 'The store lacks objects the upgrade removes: '
                          + ', '.join(f'{kind} {name}' for kind, name in absent))
    tables = [name for kind, name in keys if kind == 'table']
    parents = dict(connection.execute("SELECT name, tbl_name FROM sqlite_master WHERE type IN ('index','trigger')"))
    for kind, name in sorted(keys):
        # An index or a trigger goes with its table.
        if kind in ('index', 'trigger') and parents.get(name) not in tables:
            connection.execute(f'DROP {kind.upper()} "{name}"')
    for name in tables:
        connection.execute(f'DROP TABLE "{name}"')


def recreate(connection, definitions):
    for sql in definitions:
        connection.execute(sql)
