from __future__ import annotations

from zoneinfo import ZoneInfo

from qorqut_operations import local_time


def install_sql_functions(connection) -> None:
    """Stored triggers and indexes call these, so every connection needs them. A unit of work rebinds the first two."""
    connection.create_function("inbox_actor", 0, lambda: None)
    connection.create_function("relocation_permits", 3, lambda *_: 0)
    # Existing expression indexes keep this zone, whatever zone the installation uses now.
    zone = ZoneInfo("America/Puerto_Rico")
    for name, function in (("san_juan_date", lambda value: local_time.local_date(value, zone)),
                           ("san_juan_hour", lambda value: local_time.local_hour(value, zone)),
                           ("qorqut_casefold", lambda value: value.casefold() if isinstance(value, str) else value)):
        connection.create_function(name, 1, function, deterministic=True)
