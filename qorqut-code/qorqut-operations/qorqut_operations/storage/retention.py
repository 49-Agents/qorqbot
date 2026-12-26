"""Settled bookkeeping that may go: succeeded routine runs with their job when no outside effect was recorded, results of keyed calls
(a key used again later is a new call), and receipts of applied changes without a Signoff. A row that another table references stays."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import sqlite3

from qorqut_operations.contracts import DomainError

DEFAULT_DAYS = 30
MINIMUM_DAYS = 7
BATCH = 500


@dataclass(frozen=True)
class _Rule:
    columns: dict  # required columns, by table
    source: str
    keys: dict  # parameter name in ``deletes`` -> column in ``source``
    age: str
    size: str
    deletes: tuple[str, ...]
    guarded: dict  # alias in ``source`` of the tables whose rows may be referenced


_RULES = {
    "routine-runs": _Rule(
        {"routine_runs": {"id", "state", "started_at", "finished_at", "result_json"},
         "jobs": {"id", "state", "dedupe_key", "definition_ref_json", "result_json", "updated_at"}},
        "FROM routine_runs r JOIN jobs j ON j.id = json_extract(r.result_json, '$.job_id') "
        "WHERE r.state = 'succeeded' AND r.started_at < :before AND r.finished_at < :before "
        "AND j.state = 'succeeded' AND j.updated_at < :before AND j.dedupe_key = j.id "
        "AND json_extract(j.definition_ref_json, '$.routine_run_id') = r.id "
        "AND json_extract(j.result_json, '$.external_receipt') IS NULL AND json_extract(j.result_json, '$.dispatch_intent') IS NULL",
        {"run": "r.id", "job": "j.id"}, "r.started_at",
        "length(r.result_json) + length(j.arguments_json) + length(j.definition_ref_json) + length(coalesce(j.result_json, ''))",
        ("DELETE FROM routine_runs WHERE id = :run AND state = 'succeeded' AND finished_at < :before "
         "AND json_extract(result_json, '$.job_id') = :job",
         "DELETE FROM jobs WHERE id = :job AND state = 'succeeded' AND updated_at < :before AND dedupe_key = id "
         "AND json_extract(definition_ref_json, '$.routine_run_id') = :run"),
        {"routine_runs": "r", "jobs": "j"}),
    "idempotency-receipts": _Rule(
        {"idempotency_receipts": {"created_at", "result_json"}},
        "FROM idempotency_receipts WHERE created_at < :before", {"row": "rowid"}, "created_at", "length(result_json)",
        ("DELETE FROM idempotency_receipts WHERE rowid = :row AND created_at < :before",), {}),
    "apply-receipts": _Rule(
        {"apply_receipts": {"id", "state", "signoff_id", "updated_at", "change_set", "progress_json", "result_json"},
         "resource_claims": {"apply_id"}},
        "FROM apply_receipts a WHERE a.state = 'applied' AND a.signoff_id IS NULL AND a.updated_at < :before "
        "AND NOT EXISTS (SELECT 1 FROM resource_claims c WHERE c.apply_id = a.id)",
        {"receipt": "a.id"}, "a.updated_at",
        "length(a.change_set) + length(a.progress_json) + length(coalesce(a.result_json, ''))",
        ("DELETE FROM apply_receipts WHERE id = :receipt AND state = 'applied' AND signoff_id IS NULL AND updated_at < :before "
         "AND NOT EXISTS (SELECT 1 FROM resource_claims c WHERE c.apply_id = apply_receipts.id)",),
        {"apply_receipts": "a"}),
}
RULES = tuple(_RULES)


def _cutoff(now, days):
    if type(days) is not int or days < MINIMUM_DAYS:
        raise DomainError("validation_error", f"The retention window is at least {MINIMUM_DAYS} days")
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise DomainError("validation_error", "Retention needs the current time with its zone")
    return (now.astimezone(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _references(connection, table):
    """``{(referencing table, key number): [(column, referenced column)]}``"""
    found = {}
    for child, number, column, target in connection.execute(
            'SELECT m.name, f.id, f."from", f."to" FROM sqlite_master m, pragma_foreign_key_list(m.name) f '
            "WHERE m.type = 'table' AND f.\"table\" = ? ORDER BY m.name, f.id, f.seq", (table,)):
        found.setdefault((child, number), []).append((column, target))
    return found


def _selected(connection, name):
    rule = _RULES.get(name)
    if rule is None:
        raise DomainError("validation_error", f"Unknown retention rule: {name}")
    for table, columns in rule.columns.items():
        if not columns <= {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}:
            raise DomainError("invalid_database", f"Retention does not recognise the {table} table of this store")
    source = rule.source
    for table, alias in rule.guarded.items():
        for (child, _), ((column, target), *more) in _references(connection, table).items():
            if more or target not in ("id", None):
                raise DomainError("invalid_database", f"Retention does not understand how {child} references {table}")
            if child != "resource_claims":  # the rule itself names it
                source += f' AND NOT EXISTS (SELECT 1 FROM "{child}" WHERE "{child}"."{column}" = {alias}.id)'
    return rule, source


def inspect(connection, *, now: datetime, days: int = DEFAULT_DAYS, rules=RULES) -> dict:
    before = _cutoff(now, days)
    report = {}
    for name in rules:
        rule, source = _selected(connection, name)
        found = connection.execute(f"SELECT count(*), min({rule.age}), max({rule.age}), coalesce(sum({rule.size}), 0) {source}",
                                   {"before": before}).fetchone()
        report[name] = dict(zip(("rows", "oldest", "newest", "stored_bytes"), found))
    return {"days": days, "before": before, "rules": report}


def apply(connection, *, now: datetime, days: int = DEFAULT_DAYS, rules, batch: int = BATCH) -> dict:
    """The caller owns the store exclusively and gives a connection in autocommit mode."""
    if not rules:
        raise DomainError("validation_error", "Name the retention rules to apply")
    if type(batch) is not int or not 0 < batch <= 10000:
        raise DomainError("validation_error", "A retention batch holds 1 to 10000 records")
    before = _cutoff(now, days)

    def value(pragma):
        return connection.execute(f"PRAGMA {pragma}").fetchone()[0]

    connection.execute("PRAGMA foreign_keys = ON")
    if value("foreign_keys") != 1 or connection.in_transaction:
        raise DomainError("storage_configuration", "Retention needs foreign keys enforced and no open transaction")
    report, removed_from = {}, set()
    for name in dict.fromkeys(rules):
        rule, source = _selected(connection, name)
        records = [{**dict(zip(rule.keys, row)), "before": before} for row in connection.execute(
            f"SELECT {', '.join(rule.keys.values())} {source} ORDER BY {rule.age}, {next(iter(rule.keys.values()))}", {"before": before})]
        for start in range(0, len(records), batch):
            group = records[start:start + batch]
            connection.execute("BEGIN IMMEDIATE")
            try:
                for statement in rule.deletes:
                    if sum(connection.execute(statement, record).rowcount for record in group) != len(group):
                        raise DomainError("revision_conflict", f"The records of {name} changed while they were removed")
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        report[name] = {"removed": len(records)}
        removed_from |= rule.columns.keys() - {"resource_claims"}
    children = {child for table in removed_from for child, _ in _references(connection, table)}
    dangling = sum(row[2] in removed_from for child in children for row in connection.execute(f'PRAGMA foreign_key_check("{child}")'))
    if dangling:
        raise DomainError("invalid_database", "A reference to a removed record remains", details={"count": dangling})
    return {"days": days, "before": before, "rules": report, "free_pages": value("freelist_count"), "page_size": value("page_size")}


def vacuum(connection) -> dict:
    """Needs free disk space of about the size of the file."""
    def pages():
        return connection.execute("PRAGMA page_count").fetchone()[0]

    before = pages()
    try:
        connection.execute("VACUUM")
    except sqlite3.Error as exc:
        raise DomainError("storage_failed", f"The database could not be compacted: {exc}") from exc
    return {"pages_before": before, "pages_after": pages()}
