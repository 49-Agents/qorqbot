"""Read-only counts of where the managed note folders disagree with the document ledger.

A project's ``notes/`` folder is managed surface: every ``.md`` in it belongs to a registered ``documents`` row, and
every registered text document's file must still hash to the ``content_hash`` the ledger recorded. Agents also keep
``notes/`` folders of their own inside their workspaces. Each of those three can drift when a file is written around
the service, edited outside it, or left behind by an archive; this read names each drift, counts it and lists a few
example paths. Nothing is changed.

Archived projects are left out entirely, like every other health read: their folders are not current work. The
``documents`` rows of an archived project still decide nothing here, and a row that is archived itself still counts as
its path's registration, so an archived note's leftover file is not reported as unregistered twice over.

``unregistered_notes`` lists paths relative to the project's folder (the form ``notes_register`` takes).
``agent_workspace_notes`` lists operations-relative paths, the form the document ledger itself stores them under.
"""

from __future__ import annotations

import os
from pathlib import Path

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError
from qorqut_operations.documents.serialization import BINARY_KINDS
from qorqut_operations.global_agents import global_agent_ids
from qorqut_operations.storage.files import file_hash

from qorqut.composition.locations import agent_workspace, project_root
from qorqut.management.identity import configured_ordubashy, installation_owner

EXAMPLES = 20
DESCRIPTION = ("Owner and coordinator read. Counts where the notes folders and registered documents disagree with the "
               "filesystem: unregistered .md under each active project's notes/, registered text documents whose file "
               "hash differs from the recorded one, and unregistered .md under agents' own notes/, with a few example "
               "paths of each. Changes nothing.")
KINDS = {"unregistered_notes": "unregistered .md in the project's notes/",
         "stale_registered": "registered text documents whose file no longer matches the recorded hash"}
NOTE_FOLDER = "notes"


def markdown_files(folder):
    """Every ``.md`` below ``folder`` as an absolute path, without following links; sorted for a stable report.

    Bounded by the tree itself: the walk lists what is there, and the callers keep only counts and a few examples."""
    found = []
    for directory, _subdirectories, files in os.walk(folder, followlinks=False):
        found.extend(Path(directory) / name for name in files if name.endswith(".md"))
    return sorted(found)


class DocumentsHealth:
    """The one read that compares the managed note folders with the document ledger. Read-only, no writes."""

    def __init__(self, paths, *, clock=utc_clock):
        self.paths = paths
        self.clock = clock

    def register(self, registry):
        registry.register(OperationDescriptor("documents_health", schema({"scope": {"const": "global"}}),
            scope_kinds=frozenset({"global"}), global_capability="read_global_context", effect_kind="read",
            supports_signoff=False, exposure=frozenset({"mcp", "dashboard"}), description=DESCRIPTION,
            resolve_namespace=lambda ctx, args: "global", read=self.read))
        return self

    @staticmethod
    def allowed(ctx, uow):
        if ctx.principal_id not in {installation_owner(uow), configured_ordubashy(uow)} - {None}:
            raise DomainError("forbidden", "Document health is read by the owner or the coordinator")

    def read(self, ctx, args, options, uow):
        self.allowed(ctx, uow)
        projects = uow.connection.execute(
            "SELECT id, slug, name, folder FROM projects WHERE archived_at IS NULL ORDER BY name, id").fetchall()
        report = {"as_of": timestamp(self.clock), "projects": {}, "agent_workspace_notes": self.agent_notes(uow)}
        for row in projects:
            report["projects"][row["id"]] = self.project(uow, row)
        totals = {"active_projects": len(projects)}
        totals.update({name: sum(project[name]["count"] for project in report["projects"].values())
                       for name in KINDS})
        totals["agent_workspace_notes"] = report["agent_workspace_notes"]["count"]
        report["totals"] = totals
        report["summary"] = self.summary(report)
        return report

    def project(self, uow, row):
        """One active project's two drift counts, with bounded example paths."""
        root = project_root(self.paths, row)
        registered = {path for (path,) in uow.connection.execute(
            "SELECT path FROM documents WHERE project_id=?", (row["id"],))}
        unregistered = [found.relative_to(root).as_posix() for found in markdown_files(root / NOTE_FOLDER)
                        if found.relative_to(root).as_posix() not in registered]
        stale = []
        for path, kind, content_hash in uow.connection.execute(
                "SELECT path, kind, content_hash FROM documents WHERE project_id=? AND archived=0 "
                "AND availability='ready' ORDER BY path", (row["id"],)):
            if kind in BINARY_KINDS or not path:
                continue
            try:
                digest = file_hash(root / path)
            except DomainError:
                digest = None
            if digest != (content_hash or "").removeprefix("sha256:"):
                stale.append(path)
        return {"name": row["name"], "slug": row["slug"],
                "unregistered_notes": {"count": len(unregistered), "paths": unregistered[:EXAMPLES]},
                "stale_registered": {"count": len(stale), "paths": stale[:EXAMPLES]}}

    def agent_notes(self, uow):
        """Unregistered ``.md`` under current global agents' own ``notes/``, by operations-relative path."""
        agents = global_agent_ids(uow.connection)
        names = {row["id"]: row["display_name"] for row in uow.connection.execute(
            f"SELECT id, display_name FROM principals WHERE id IN ({','.join('?' * len(agents))})", agents)
        } if agents else {}
        operations = self.paths.operations
        registered = {path for (path,) in uow.connection.execute(
            "SELECT path FROM documents WHERE project_id IS NULL AND path LIKE 'agents/%'")}
        found, by_agent = [], {}
        for agent in agents:
            folder = agent_workspace(self.paths, agent).relative_to(operations)
            unregistered = [found.relative_to(operations).as_posix()
                            for found in markdown_files(operations / folder / NOTE_FOLDER)
                            if found.relative_to(operations).as_posix() not in registered]
            if unregistered:
                by_agent[agent] = {"name": names.get(agent, agent), "count": len(unregistered)}
                found.extend(unregistered)
        return {"count": len(found), "paths": sorted(found)[:EXAMPLES], "by_agent": by_agent}

    @staticmethod
    def summary(report):
        """One line per non-zero count, so a reader sees what to fix before the examples of each."""
        lines = []
        for project in report["projects"].values():
            for name, meaning in KINDS.items():
                count = project[name]["count"]
                if count:
                    lines.append(f"{project['name']}: {count} {meaning}")
        agents = report["agent_workspace_notes"]["count"]
        if agents:
            lines.append(f"{agents} unregistered .md in agents' own notes/")
        return lines
