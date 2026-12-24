#!/usr/bin/env python3
"""Register the approved backlog rows through the owner API, in batches, idempotently, with a report.

Reads the approved backlog CSV — at least ``path`` (relative to the instance's ``operations/`` folder),
``project_id``, ``action`` (``register`` or anything else, which is skipped), ``file_to_context`` and an optional
``author_id`` — and registers every row whose action column says ``register`` through ``notes_register`` on the
owner's own route that runs one operation per call: the same private, tokenless route the dashboard uses, so every
request states the service's own origin and nothing else is required.

Idempotent twice over: a row whose note path already holds a ``documents`` row is skipped before any request, and
every request carries a stable idempotency key (the hash of its project and note path), so an interrupted run is
re-run as-is and never registers the same note twice.

Usage:
    python3 register.py --instance-root <path> --approved approved.csv --dry-run   # what would be registered
    python3 register.py --instance-root <path> --approved approved.csv --apply    # register through the owner API
"""
from __future__ import annotations

import argparse
import hashlib
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backlog_common as common  # noqa: E402

OPERATION = "notes_register"
# notes_register is a project-scoped write: it runs on the project route, which selects the project by its slug.
ROUTE = "/api/project/{slug}/operations/" + OPERATION
REPORT_COLUMNS = ["project", "path", "note_path", "date", "author", "outcome", "code", "message", "document_id"]
BATCH = 10
PAUSE = 1.0


def idempotency_key(project_id, note_path):
    """One stable key per note: the digest of the project and note path it names, whatever else the row says."""
    digest = hashlib.sha256(f"{project_id}\n{note_path}".encode("utf-8")).hexdigest()
    return f"notes-register-{digest}"


def arguments_of(row, note_path, project_id):
    """The notes_register arguments one approved row carries: its project, note path, and the extras it names."""
    arguments = {"target_project_id": project_id, "path": note_path,
                 "idempotency_key": idempotency_key(project_id, note_path)}
    for column, argument in (("date", "date"), ("author_id", "author_id"), ("title", "title")):
        value = (row.get(column) or "").strip()
        if value:
            arguments[argument] = value
    return arguments


def plan(connection, rows):
    """The registerable rows with their resolved note paths; everything else is reported, never registered."""
    planned, reported = [], []
    for row in rows:
        if (row.get("action") or "").strip() != "register":
            continue
        outcome = {"row": row, "project": (row.get("project") or "").strip(), "note_path": ""}
        project = common.project_of(connection, (row.get("project_id") or "").strip())
        if project is None:
            reported.append({**outcome, "outcome": "unknown_project", "code": "", "message":
                             "no active project of this id"})
            continue
        outcome["project"] = project["slug"]
        note_path = common.note_path(project, (row.get("path") or "").strip())
        if note_path is None:
            reported.append({**outcome, "outcome": "outside_project", "code": "", "message":
                             "path is not below the project's folder"})
            continue
        outcome["note_path"] = note_path
        if note_path in common.registered_paths(connection, project["id"]):
            reported.append({**outcome, "outcome": "already_registered", "code": "", "message":
                             "a documents row holds this path"})
            continue
        planned.append({**outcome, "project_id": project["id"],
                        "arguments": arguments_of(row, note_path, project["id"])})
    return planned, reported


def run(planned, reported, api, *, apply, batch, pause, report_path):
    """Dry-run prints the plan; apply posts each row through the owner API in batches. Both write the report."""
    outcomes = [outcome_row(item, "planned") for item in planned]
    for number, item in enumerate(planned):
        if not apply:
            continue
        _code, envelope = api.post(ROUTE.format(slug=item["project"]), item["arguments"])
        ok, payload = common.envelope_outcome(envelope)
        document = (payload.get("document") or {}).get("id", "") if ok and isinstance(payload, dict) else ""
        code, message = ("", "") if ok else (payload if isinstance(payload, tuple) else ("error", "no message"))
        outcomes[number] = outcome_row(item, "registered" if ok else "error", code, message, document)
        if (number + 1) % batch == 0 and number + 1 < len(planned):
            time.sleep(pause)
    outcomes += [outcome_row(item, item.get("outcome", "skipped"), item.get("code", ""), item.get("message", ""))
                 for item in reported]
    if report_path:
        common.write_report(report_path, outcomes, REPORT_COLUMNS)
    counts = {}
    for outcome in outcomes:
        counts[outcome["outcome"]] = counts.get(outcome["outcome"], 0) + 1
    summary = ", ".join(f"{count} {name}" for name, count in sorted(counts.items())) or "nothing to do"
    mode = "applied through " + api.base if apply else "dry run (nothing was sent)"
    print(f"{len(planned)} rows to register, {len(reported)} skipped -> {summary} ({mode})")
    for outcome in outcomes:
        if outcome["outcome"] not in ("planned", "registered", "already_registered"):
            print(f"  {outcome['outcome']}: {outcome['path']} — {outcome['message']}")
    return 0


def outcome_row(item, outcome, code="", message="", document_id=""):
    row = item["row"]
    return {"project": item["project"], "path": row.get("path", ""), "note_path": item.get("note_path", ""),
            "date": row.get("date", ""), "author": row.get("author_id", ""),
            "outcome": outcome, "code": code, "message": message, "document_id": document_id}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Register the approved backlog rows through the owner API.",
                                     epilog=__doc__)
    common.add_instance_root(parser)
    parser.add_argument("--approved", required=True, help="The approved backlog CSV")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Show what would be registered; send nothing")
    mode.add_argument("--apply", action="store_true", help="Register through the owner API")
    parser.add_argument("--api", default=common.DEFAULT_API, help=f"The service origin (default {common.DEFAULT_API})")
    parser.add_argument("--batch-size", type=int, default=BATCH,
                        help=f"Rows per batch pause (default {BATCH}); every row is still its own request")
    parser.add_argument("--pause", type=float, default=PAUSE,
                        help=f"Seconds to wait between batches (default {PAUSE})")
    parser.add_argument("--report", help="A CSV file the full per-row report is written to")
    arguments = parser.parse_args(argv)

    connection = common.connect(arguments.instance_root)
    try:
        planned, reported = plan(connection, common.read_rows(arguments.approved))
    finally:
        connection.close()
    return run(planned, reported, common.OwnerApi(arguments.api), apply=arguments.apply,
               batch=arguments.batch_size, pause=arguments.pause, report_path=arguments.report)


if __name__ == "__main__":
    raise SystemExit(main())
