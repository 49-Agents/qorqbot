"""Explicit, reviewed maintenance repair of imported extraction costs.

Preview reads SQLite only. Apply requires a closed maintenance gate and an exact
unchanged preview. This never reads transcripts or reruns a provider/job.
"""
import argparse
from collections import Counter
from contextlib import closing
import json
import math
from pathlib import Path
import re

from qorqut.composition.assembly import host_assembly
from qorqut.composition.extension_tables import recorded
from qorqut.extensions import NO_EXTENSIONS, select
from qorqut.installation import extensions_configuration
from qorqut.service.changes import ChangeFeed
from qorqut_operations.contracts import DomainError, canonical_hash, utc_now
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.repositories import decode_row

from qorqut.storage.exports import snapshot_connection


def _plan(connection):
    installation = connection.execute("SELECT installation_id FROM installation WHERE id='service'").fetchone()
    if installation is None:
        raise DomainError("invalid_database", "Registered installation is required")
    imported = []
    for row in map(decode_row, connection.execute(
            "SELECT r.* FROM routine_runs r JOIN routines d ON d.namespace=r.namespace AND d.id=r.routine_id "
            "WHERE d.job_kind='learnings.extract' ORDER BY r.id")):
        named = re.match(r"run ([A-Za-z0-9_-]+)\n", row["result_json"].get("stdout_tail", ""))
        if named and row["result_json"].get("legacy"):
            imported.append((row, (row["project_id"], named[1])))
    linked = Counter(link for _, link in imported)
    changes = []
    for row, link in imported:
        before = row["cost_json"]
        if linked[link] > 1 or row["state"] != "succeeded" or before.get("usd") != 0:
            continue
        for learning in map(decode_row, connection.execute("SELECT * FROM learning_runs WHERE project_id=? AND id=?", link)):
            result = learning["result_json"]
            usd = result.get("usd")
            if (type(usd) in (int, float) and math.isfinite(usd) and usd > 0 and not result.get("errors")
                    and (result.get("start"), result.get("end")) == (row["started_at"], row["finished_at"])):
                changes.append({
                    "routine_run_id": row["id"], "project_id": link[0], "learning_run_id": link[1],
                    "routine_hash": canonical_hash(row), "learning_hash": canonical_hash(learning), "before": before,
                    "after": {**before, "usd": round(usd, 8), **{key: result[key] for key in ("usage", "model") if key in result}}})
    return {"version": 1, "installation_id": installation[0], "changes": changes}


def _apply(database, plan):
    with database.transaction() as uow:
        gate = uow.repository("maintenance_state").get("service")
        if not gate or gate["state"] != "closed":
            raise DomainError("maintenance_required", "Close maintenance and stop the service before applying this reviewed repair")
        if uow.connection.execute("SELECT 1 FROM jobs WHERE state IN ('running','applying','cancel_requested') LIMIT 1").fetchone():
            raise DomainError("busy", "An execution still needs reconciliation before maintenance")
        if canonical_hash(_plan(uow.connection)) != canonical_hash(plan):
            raise DomainError("revision_conflict", "Repair sources changed; generate and review a fresh preview")
        for change in plan["changes"]:
            runs = uow.repository("routine_runs", project_id=change["project_id"])
            run = runs.get(change["routine_run_id"], required=True)
            note = {"reason": "Imported routine cost omitted the linked learning run's recorded usage", "at": utc_now(),
                    **{key: change[key] for key in ("learning_run_id", "learning_hash", "routine_hash")},
                    "original_cost": change["before"]}
            runs.update(run["id"], {"cost_json": change["after"],
                                    "result_json": {**run["result_json"], "cost_reconciliation": note}},
                        expected_revision=run["revision"])
    return {"repaired": len(plan["changes"])}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--apply-plan", type=Path, help="Apply this previously reviewed JSON preview during closed maintenance")
    parser.add_argument("--extensions-config", type=Path, help="The extension configuration the store was made with")
    options = parser.parse_args(argv)
    if options.apply_plan:
        plan = json.loads(options.apply_plan.read_text())
        selection = NO_EXTENSIONS if options.extensions_config is None else select(
            extensions_configuration(options.extensions_config)["extensions"])
        assembly = host_assembly(ChangeFeed(), selection, tables=recorded(options.database))
        with closing(Database(options.database, assembly=assembly).open_existing()) as database:
            result = _apply(database, plan)
    else:
        with closing(snapshot_connection(options.database)) as connection:
            connection.execute("BEGIN")
            result = _plan(connection)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
