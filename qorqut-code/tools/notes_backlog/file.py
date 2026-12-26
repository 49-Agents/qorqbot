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
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backlog_common as common  # noqa: E402

REPORT_COLUMNS = ["project", "path", "note_path", "document_id", "outcome", "code", "message"]


def note_route(slug, document_id):
    return f"/api/project/{slug}/notes/{document_id}/upload"


def plan(connection, rows):
    filed, reported = [], []
    marked = (row for row in rows if (row.get("file_to_context") or "").strip().casefold() == "yes")
    for item, project in common.located(connection, marked, reported, document_id=""):
        found = connection.execute(
            "SELECT id, json_extract(metadata_json, '$.upload_id') AS upload_id FROM documents "
            "WHERE project_id=? AND path=? AND archived=0", (project["id"], item["note_path"])).fetchone()
        if found is None:
            reported.append(common.skipped(item, "not_registered", "no documents row holds this path; register it first"))
        elif found["upload_id"]:
            reported.append(common.skipped(item | {"document_id": found["id"]}, "already_filed",
                                           "the note already carries an upload"))
        else:
            filed.append(item | {"document_id": found["id"], "project_id": project["id"]})
    return filed, reported


def outcome_row(item, outcome, code="", message=""):
    return {"project": item["project"], "path": item["row"].get("path", ""), "note_path": item.get("note_path", ""),
            "document_id": item.get("document_id", ""), "outcome": outcome, "code": code, "message": message}


def run(filed, reported, api, *, apply, report_path):
    outcomes = [] if apply else [outcome_row(item, "planned") for item in filed]
    for item in filed if apply else ():
        # The upload of a project's note is refused without target_project_id.
        status, envelope = api.post(note_route(item["project"], item["document_id"]),
                                    {"target_project_id": item["project_id"]})
        # A successful upload answers with the note's own view, which has no "status"; errors use the usual envelope.
        accepted = (isinstance(status, int) and 200 <= status < 300 and isinstance(envelope, dict)
                    and envelope.get("status") != "error")
        ok, payload = (True, envelope) if accepted else common.envelope_outcome(envelope)
        if ok:
            outcomes.append(outcome_row(item, "filed"))
        else:
            # "conflict" refuses a second submission of the same version, so the note is filed.
            outcomes.append(outcome_row(item, "already_filed" if payload[0] == "conflict" else "error", *payload))
    return common.report(outcomes, reported, outcome_row, heading=f"{len(filed)} notes to file",
                         idle="nothing marked for Context", settled=("planned", "filed", "already_filed"),
                         api=api, apply=apply, report_path=report_path, columns=REPORT_COLUMNS)


def main(argv=None):
    parser = common.script_parser("File the approved backlog rows into Context through the owner API.", __doc__,
                                  "Show what would be filed; send nothing", "Upload through the owner API")
    arguments, filed, reported = common.planned_rows(parser, argv, plan)
    return run(filed, reported, common.OwnerApi(arguments.api), apply=arguments.apply, report_path=arguments.report)


if __name__ == "__main__":
    raise SystemExit(main())
