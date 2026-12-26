import hashlib
import sqlite3
import struct

from .layout_intent import _conflict
from .support import digest, is_hex, relative

MAX_ROWS = 100000
MAX_BYTES = 1024 * 1024 * 1024
MAX_VALUE = 16 * 1024 * 1024


def _encoded(value):
    """The value's type tag, its length in 8 bytes and its bytes."""
    if value is None:
        tag, data = b"n", b""
    elif isinstance(value, int):
        tag, data = b"i", str(value).encode("ascii")
    elif isinstance(value, float):
        tag, data = b"f", struct.pack(">d", value)
    elif isinstance(value, str):
        tag, data = b"t", value.encode("utf-8")
    elif isinstance(value, bytes):
        tag, data = b"b", value
    else:
        raise _conflict("Unsupported SQLite value in managed runtime evidence")
    if len(data) > MAX_VALUE:
        raise _conflict("Runtime value exceeds managed inspection bound")
    return tag + len(data).to_bytes(8, "big") + data


def feed(hasher, *values):
    """Hash the encoded values; gives the number of bytes hashed."""
    raw = b"".join(map(_encoded, values))
    hasher.update(raw)
    return len(raw)


def _feed(hash_, row):
    return feed(hash_, "row", *row)


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def is_content_table(name):
    return not name.startswith("sqlite_") or name == "sqlite_sequence"


def _check_request(conn, paths, change_id, require_unused):
    if not isinstance(paths, (list, tuple)) or len(paths) > MAX_ROWS:
        raise _conflict("Invalid managed runtime path set")
    try:
        for path in paths:
            relative(path)
    except (TypeError, ValueError) as exc:
        raise _conflict("Unsafe managed runtime path") from exc
    if (len(set(paths)) != len(paths) or bool(paths) != bool(change_id)
            or change_id is not None and not (isinstance(change_id, str) and change_id.startswith("chg_") and is_hex(change_id[4:], 32))):
        raise _conflict("Invalid managed runtime event identity")
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE)
    schema = [tuple(row) for row in conn.execute(
        f"SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name LIMIT {MAX_ROWS + 1}")]
    if len(schema) > MAX_ROWS:
        raise _conflict("Runtime schema exceeds managed inspection bound")
    names = {name for kind, name, *_ in schema if kind == "table"}
    if not {"meta", "changes", "change_files", "inventory", "sqlite_sequence"} <= names:
        raise _conflict("Runtime schema lacks required managed evidence tables")
    if require_unused and change_id is not None:
        for table, label in (("changes", "event"), ("change_files", "event file")):
            if conn.execute(f"SELECT 1 FROM {table} WHERE change_id=?", (change_id,)).fetchone():
                raise _conflict(f"Managed {label} identity already exists")
    return schema, names


def snapshot(conn, paths, change_id, *, require_unused=True):
    """The bounded fingerprint of every table, whole and without the rows that the update of ``paths`` changes."""
    schema, names = _check_request(conn, paths, change_id, require_unused)
    # Table: (column, values) of the rows the update may change.
    effects = {"inventory": ("path", set(paths)), "changes": ("change_id", {change_id}), "change_files": ("change_id", {change_id}),
               "sqlite_sequence": ("name", {"changes"})} if paths else {}
    tables, protected, inventory, rows, size = {}, {}, dict.fromkeys(sorted(paths)), 0, 0
    for name in sorted(filter(is_content_table, names)):
        columns = ["rowid", *(row[1] for row in conn.execute(f"PRAGMA table_info({quoted(name)})"))]
        column, changing = effects.get(name, ("rowid", ()))
        position, whole, rest, count, kept = columns.index(column), hashlib.sha256(), hashlib.sha256(), 0, 0
        for row in conn.execute(f"SELECT rowid,* FROM {quoted(name)} ORDER BY rowid"):
            count += 1
            if rows + count > MAX_ROWS:
                raise _conflict("Runtime rows exceed managed inspection bound")
            size += _feed(whole, row)
            if size > MAX_BYTES:
                raise _conflict("Runtime contents exceed managed inspection bound")
            if row[position] not in changing:
                _feed(rest, row)
                kept += 1
            elif name == "inventory":
                inventory[row[position]] = {"sha256": row[columns.index("sha256")], "bytes": row[columns.index("size")]}
        rows += count
        tables[name] = {"rows": count, "sha256": whole.hexdigest()}
        protected[name] = {"rows": kept, "sha256": rest.hexdigest()}
    sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='changes'").fetchone()
    return {"schema_sha256": digest(schema), "tables": tables, "protected": protected, "changed_inventory_before": inventory,
            "changes_sequence_before": sequence and sequence[0],
            "feed_head": conn.execute("SELECT COALESCE(MAX(sequence),0) FROM changes").fetchone()[0],
            "inspection": {"rows": rows, "bytes": size, "row_limit": MAX_ROWS, "byte_limit": MAX_BYTES}}
