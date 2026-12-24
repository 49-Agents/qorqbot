#!/usr/bin/env python3
"""File the approved backlog rows into Context through the owner API, with a report.

Reads the approved backlog CSV — at least ``path`` (relative to the instance's ``operations/`` folder),
``project_id``, ``action``, ``file_to_context`` and an optional ``author_id`` — and files every row marked
``file_to_context=yes`` through ``notes_upload`` on the dashboard's own project route for a note's upload, which
reads the note and queues its filing. Only registered notes can be filed: a row whose note path holds no
``documents`` row yet is reported as not registered (run ``register.py`` first), and a note already carrying an
upload is skipped, so the run is idempotent and safe to repeat.

Usage:
    python3 file.py --instance-root <path> --approved approved.csv --dry-run   # what would be filed
    python3 file.py --instance-root <path> --approved approved.csv --apply    # upload through the owner API
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backlog_common as common  # noqa: E402

REPORT_COLUMNS = ["project", "path", "note_path", "document_id", "outcome", "code", "message"]


def note_route(slug, document_id):
    """The dashboard's own upload route for one note: the project the note belongs to, then the note and its upload."""
    return f"/api/project/{slug}/notes/{document_id}/upload"


def plan(connection, rows):
    """The rows marked for Context, with their registered document ids; the rest are reported, never filed."""
    filed, reported = [], []
    for row in rows:
        if (row.get("file_to_context") or "").strip().casefold() != "yes":
            continue
        outcome = {"row": row, "project": (row.get("project") or "").strip(), "note_path": "", "document_id": ""}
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
        found = connection.execute(
            "SELECT id, json_extract(metadata_json, '$.upload_id') AS upload_id FROM documents "
            "WHERE project_id=? AND path=? AND archived=0", (project["id"], note_path)).fetchone()
        if found is None:
            reported.append({**outcome, "outcome": "not_registered", "code": "", "message":
                             "no documents row holds this path; register it first"})
        elif found["upload_id"]:
            reported.append({**outcome, "document_id": found["id"], "outcome": "already_filed", "code": "", "message":
                             "the note already carries an upload"})
        else:
            filed.append({**outcome, "document_id": found["id"], "project_id": project["id"]})
    return filed, reported


def run(filed, reported, api, *, apply, report_path):
    """Dry-run prints the plan; apply posts one upload per marked note. Both write the report."""
    outcomes = [outcome_row(item, "planned") for item in filed]
    for number, item in enumerate(filed):
        if not apply:
            continue
        # A project note names its project: the upload refuses one without target_project_id.
        status, envelope = api.post(note_route(item["project"], item["document_id"]), {"target_project_id": item["project_id"]})
        # The dashboard route answers a successful upload with the note's own view (no ``status`` field), and an error
        # with the usual error envelope.
        if isinstance(status, int) and 200 <= status < 300 and isinstance(envelope, dict) and envelope.get("status") != "error":
            ok, payload = True, envelope
        else:
            ok, payload = common.envelope_outcome(envelope)
        code, message = ("", "") if ok else (payload if isinstance(payload, tuple) else ("error", "no message"))
        # The service refuses a re-submission of the same version with a conflict: that is the filed state.
        outcome = "filed" if ok else ("already_filed" if code == "conflict" else "error")
        outcomes[number] = outcome_row(item, outcome, code, message)
    outcomes += [outcome_row(item, item.get("outcome", "skipped"), item.get("code", ""), item.get("message", ""))
                 for item in reported]
    if report_path:
        common.write_report(report_path, outcomes, REPORT_COLUMNS)
    counts = {}
    for outcome in outcomes:
        counts[outcome["outcome"]] = counts.get(outcome["outcome"], 0) + 1
    summary = ", ".join(f"{count} {name}" for name, count in sorted(counts.items())) or "nothing marked for Context"
    mode = "applied through " + api.base if apply else "dry run (nothing was sent)"
    print(f"{len(filed)} notes to file, {len(reported)} skipped -> {summary} ({mode})")
    for outcome in outcomes:
        if outcome["outcome"] not in ("planned", "filed", "already_filed"):
            print(f"  {outcome['outcome']}: {outcome['path']} — {outcome['message']}")
    return 0


def outcome_row(item, outcome, code="", message=""):
    row = item["row"]
    return {"project": item["project"], "path": row.get("path", ""), "note_path": item.get("note_path", ""),
            "document_id": item.get("document_id", ""), "outcome": outcome, "code": code, "message": message}


def main(argv=None):
    parser = argparse.ArgumentParser(description="File the approved backlog rows into Context through the owner API.",
                                     epilog=__doc__)
    common.add_instance_root(parser)
    parser.add_argument("--approved", required=True, help="The approved backlog CSV")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Show what would be filed; send nothing")
    mode.add_argument("--apply", action="store_true", help="Upload through the owner API")
    parser.add_argument("--api", default=common.DEFAULT_API, help=f"The service origin (default {common.DEFAULT_API})")
    parser.add_argument("--report", help="A CSV file the full per-row report is written to")
    arguments = parser.parse_args(argv)

    connection = common.connect(arguments.instance_root)
    try:
        filed, reported = plan(connection, common.read_rows(arguments.approved))
    finally:
        connection.close()
    return run(filed, reported, common.OwnerApi(arguments.api), apply=arguments.apply,
               report_path=arguments.report)


if __name__ == "__main__":
    raise SystemExit(main())
