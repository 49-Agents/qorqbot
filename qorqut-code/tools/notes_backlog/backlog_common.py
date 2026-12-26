"""Shared by the notes-backlog scripts: the instance is only read; writes go through the owner API."""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import urllib.error
import urllib.request
from collections import Counter
from contextlib import closing
from pathlib import Path

PROJECTS_DIRECTORY = "projects"
DEFAULT_API = "http://127.0.0.1:1096"
REQUIRED_COLUMNS = ("path", "project_id", "action", "file_to_context")


def connect(instance_root):
    database = Path(instance_root) / "operations" / ".runtime" / "operations.sqlite3"
    if not database.is_file():
        raise SystemExit(f"No operational database at {database}")
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def project_of(connection, project_id):
    query = "SELECT id, slug, name, folder FROM projects WHERE id=? AND archived_at IS NULL"
    row = connection.execute(query, (project_id,)).fetchone()
    return None if row is None else dict(row)


def project_folder(row):
    return row["folder"] or row["slug"]


def registered_paths(connection, project_id):
    """Archived documents included: they still occupy their paths."""
    return {row[0] for row in connection.execute("SELECT path FROM documents WHERE project_id=?", (project_id,))}


def note_path(row, path):
    prefix = f"{PROJECTS_DIRECTORY}/{project_folder(row)}/"
    return path[len(prefix):] if path.startswith(prefix) else None


def read_rows(path):
    with open(path, newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    if not rows or any(column not in rows[0] for column in REQUIRED_COLUMNS):
        raise SystemExit(f"{path} is not an approved backlog CSV: it needs the columns " + ", ".join(REQUIRED_COLUMNS))
    return rows


def add_instance_root(parser):
    parser.add_argument("--instance-root", required=True,
                        help="The instance root (the folder holding operations/ and config/) of the running instance")
    return parser


def envelope_outcome(envelope):
    """(True, data) or (False, (code, message)) of an operation envelope."""
    if envelope.get("status") == "ok":
        return True, envelope.get("data") or {}
    error = envelope.get("error") or {}
    return False, (error.get("code", "error"), error.get("message", "no message"))


class OwnerApi:
    """The owner's tokenless dashboard route; a mutation must state the service's own origin."""

    def __init__(self, base=DEFAULT_API, timeout=120.0):
        self.base, self.timeout = base.rstrip("/"), timeout

    def post(self, path, body):
        """(HTTP status, envelope); an answer that is not JSON becomes an ``invalid_response`` error envelope."""
        request = urllib.request.Request(self.base + path, data=json.dumps(body).encode("utf-8"), method="POST",
                                         headers={"Content-Type": "application/json", "Origin": self.base})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read()
        try:
            return status, json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            message = raw.decode("utf-8", "replace")[:500]
            return status, {"status": "error", "error": {"code": "invalid_response", "message": message}}


def write_report(path, rows, columns):
    with open(path, "w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def skipped(item, outcome, message):
    return {**item, "outcome": outcome, "code": "", "message": message}


def located(connection, rows, reported, **blank):
    """Yield (item, project) for rows whose note lies in an active project; append the others to reported."""
    for row in rows:
        item = {"row": row, "project": (row.get("project") or "").strip(), "note_path": "", **blank}
        project = project_of(connection, (row.get("project_id") or "").strip())
        if project is None:
            reported.append(skipped(item, "unknown_project", "no active project of this id"))
            continue
        item["project"] = project["slug"]
        relative = note_path(project, (row.get("path") or "").strip())
        if relative is None:
            reported.append(skipped(item, "outside_project", "path is not below the project's folder"))
            continue
        item["note_path"] = relative
        yield item, project


def script_parser(description, epilog, dry_run_help, apply_help):
    parser = add_instance_root(argparse.ArgumentParser(description=description, epilog=epilog))
    parser.add_argument("--approved", required=True, help="The approved backlog CSV")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help=dry_run_help)
    mode.add_argument("--apply", action="store_true", help=apply_help)
    parser.add_argument("--api", default=DEFAULT_API, help=f"The service origin (default {DEFAULT_API})")
    return parser


def planned_rows(parser, argv, plan):
    """(arguments, *plan(connection, rows)); adds --report, the last option of both scripts, before parsing."""
    parser.add_argument("--report", help="A CSV file the full per-row report is written to")
    arguments = parser.parse_args(argv)
    with closing(connect(arguments.instance_root)) as connection:
        return arguments, *plan(connection, read_rows(arguments.approved))


def report(outcomes, reported, outcome_row, *, heading, idle, settled, api, apply, report_path, columns):
    """Add the skipped rows, write the CSV and print the summary; `settled` outcomes are not listed one by one."""
    outcomes += [outcome_row(item, item.get("outcome", "skipped"), item.get("code", ""), item.get("message", ""))
                 for item in reported]
    if report_path:
        write_report(report_path, outcomes, columns)
    counts = Counter(outcome["outcome"] for outcome in outcomes)
    summary = ", ".join(f"{counts[name]} {name}" for name in sorted(counts)) or idle
    mode = "applied through " + api.base if apply else "dry run (nothing was sent)"
    print(f"{heading}, {len(reported)} skipped -> {summary} ({mode})")
    for outcome in outcomes:
        if outcome["outcome"] not in settled:
            print(f"  {outcome['outcome']}: {outcome['path']} — {outcome['message']}")
    return 0
