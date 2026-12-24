#!/usr/bin/env python3
"""Shared helpers of the notes-backlog scripts: the read-only instance view and the owner API client.

Every script reads the instance's database strictly read-only (``mode=ro``) and never writes the instance; the only
writes go through the owner API (``register.py``, ``file.py``) or to the CSV the owner asked for.

The approved backlog arrives as a CSV with at least the columns ``path`` (relative to the instance's ``operations``
folder), ``project_id``, ``action`` (``register`` or anything else, which is skipped), ``file_to_context``
(``yes``/``no``) and an optional ``author_id``; the triage that produced it is a separate workflow.

The column names these helpers query are the committed schema's own; the scripts are operator tools, not product code,
so they open the SQLite file directly instead of composing the service.
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

PROJECTS_DIRECTORY = "projects"
DEFAULT_API = "http://127.0.0.1:1096"
REQUIRED_COLUMNS = ("path", "project_id", "action", "file_to_context")


def connect(instance_root):
    """The instance's operational database, opened read-only. The file must exist."""
    database = Path(instance_root) / "operations" / ".runtime" / "operations.sqlite3"
    if not database.is_file():
        raise SystemExit(f"No operational database at {database}")
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def project_of(connection, project_id):
    """The active project row ``project_id`` names, or ``None`` when there is none."""
    row = connection.execute(
        "SELECT id, slug, name, folder FROM projects WHERE id=? AND archived_at IS NULL", (project_id,)).fetchone()
    return dict(row) if row is not None else None


def project_folder(row):
    """The project's folder below ``operations/projects``: its stored nested folder, else its slug."""
    return row["folder"] or row["slug"]


def registered_paths(connection, project_id):
    """Every path a documents row holds for the project, archived rows included (they still occupy the path)."""
    return {row[0] for row in connection.execute("SELECT path FROM documents WHERE project_id=?", (project_id,))}


def note_path(row, path):
    """The CSV's operations-relative ``path`` as the note's own path relative to the project's folder.

    ``notes_register`` and the document ledger name a project note by its path below the project's folder, so
    ``projects/<folder>/notes/...`` becomes ``notes/...``. ``None`` when the path lies outside that folder."""
    prefix = f"{PROJECTS_DIRECTORY}/{project_folder(row)}/"
    return path[len(prefix):] if path.startswith(prefix) else None


def read_rows(path):
    """The approved backlog CSV as ``{column: value}`` dicts, with unknown columns kept for the owner's own use."""
    with open(path, newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    if not rows or any(column not in rows[0] for column in REQUIRED_COLUMNS):
        raise SystemExit(f"{path} is not an approved backlog CSV: it needs the columns "
                         + ", ".join(REQUIRED_COLUMNS))
    return rows


def add_instance_root(parser):
    parser.add_argument("--instance-root", required=True,
                        help="The instance root (the folder holding operations/ and config/) of the running instance")
    return parser


def envelope_outcome(envelope):
    """``(ok, payload-or-error)`` of one operation envelope: the data on ok, the error code and message otherwise."""
    if envelope.get("status") == "ok":
        return True, envelope.get("data") or {}
    error = envelope.get("error") or {}
    return False, (error.get("code", "error"), error.get("message", "no message"))


class OwnerApi:
    """The owner's dashboard API: the private, tokenless owner route that runs one operation per call.

    The service opens directly as its owner, and mutations require the caller to state the service's own origin, so
    every request carries ``Origin`` and a JSON object body, exactly as the dashboard's own calls do."""

    def __init__(self, base=DEFAULT_API, timeout=120.0):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def post(self, path, body):
        """POST one JSON object; returns ``(status_code, envelope)`` with the operation's typed result envelope."""
        request = urllib.request.Request(self.base + path, method="POST",
                                         data=json.dumps(body).encode("utf-8"),
                                         headers={"Content-Type": "application/json", "Origin": self.base},
                                         # The request states the service's own origin; no browser sends sec-fetch-site,
                                         # and the same-origin check accepts its absence.
                                         )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                code, envelope = response.status, response.read()
        except urllib.error.HTTPError as error:
            code, envelope = error.code, error.read()
        try:
            return code, json.loads(envelope.decode("utf-8"))
        except (ValueError, UnicodeError):
            return code, {"status": "error", "error": {"code": "invalid_response",
                                                       "message": envelope.decode("utf-8", "replace")[:500]}}


def write_report(path, rows, columns):
    with open(path, "w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
