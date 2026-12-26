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
import hashlib
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backlog_common as common  # noqa: E402

OPERATION = "notes_register"
ROUTE = "/api/project/{slug}/operations/" + OPERATION
REPORT_COLUMNS = ["project", "path", "note_path", "date", "author", "outcome", "code", "message", "document_id"]
BATCH = 10
PAUSE = 1.0


def idempotency_key(project_id, note_path):
    return "notes-register-" + hashlib.sha256(f"{project_id}\n{note_path}".encode()).hexdigest()


def arguments_of(row, note_path, project_id):
    arguments = {"target_project_id": project_id, "path": note_path,
                 "idempotency_key": idempotency_key(project_id, note_path)}
    extras = {name: (row.get(name) or "").strip() for name in ("date", "author_id", "title")}
    return arguments | {name: value for name, value in extras.items() if value}


def plan(connection, rows):
    planned, reported = [], []
    wanted = (row for row in rows if (row.get("action") or "").strip() == "register")
    for item, project in common.located(connection, wanted, reported):
        if item["note_path"] in common.registered_paths(connection, project["id"]):
            reported.append(common.skipped(item, "already_registered", "a documents row holds this path"))
        else:
            planned.append({**item, "project_id": project["id"],
                            "arguments": arguments_of(item["row"], item["note_path"], project["id"])})
    return planned, reported


def outcome_row(item, outcome, code="", message="", document_id=""):
    row = item["row"]
    return {"project": item["project"], "path": row.get("path", ""), "note_path": item.get("note_path", ""),
            "date": row.get("date", ""), "author": row.get("author_id", ""),
            "outcome": outcome, "code": code, "message": message, "document_id": document_id}


def run(planned, reported, api, *, apply, batch, pause, report_path):
    outcomes = [] if apply else [outcome_row(item, "planned") for item in planned]
    for number, item in enumerate(planned if apply else (), 1):
        envelope = api.post(ROUTE.format(slug=item["project"]), item["arguments"])[1]
        ok, payload = common.envelope_outcome(envelope)
        if ok:
            document = (payload.get("document") or {}).get("id", "") if isinstance(payload, dict) else ""
            outcomes.append(outcome_row(item, "registered", document_id=document))
        else:
            outcomes.append(outcome_row(item, "error", *payload))
        if number % batch == 0 and number < len(planned):
            time.sleep(pause)
    return common.report(outcomes, reported, outcome_row, heading=f"{len(planned)} rows to register",
                         idle="nothing to do", settled=("planned", "registered", "already_registered"),
                         api=api, apply=apply, report_path=report_path, columns=REPORT_COLUMNS)


def main(argv=None):
    parser = common.script_parser("Register the approved backlog rows through the owner API.", __doc__,
                                  "Show what would be registered; send nothing", "Register through the owner API")
    parser.add_argument("--batch-size", type=int, default=BATCH,
                        help=f"Rows per batch pause (default {BATCH}); every row is still its own request")
    parser.add_argument("--pause", type=float, default=PAUSE,
                        help=f"Seconds to wait between batches (default {PAUSE})")
    arguments, planned, reported = common.planned_rows(parser, argv, plan)
    return run(planned, reported, common.OwnerApi(arguments.api), apply=arguments.apply,
               batch=arguments.batch_size, pause=arguments.pause, report_path=arguments.report)


if __name__ == "__main__":
    raise SystemExit(main())
