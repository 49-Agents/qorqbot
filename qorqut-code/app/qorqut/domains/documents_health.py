import os
from pathlib import Path

from qorqut.composition.locations import agent_workspace, project_root
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError
from qorqut_operations.documents.serialization import BINARY_KINDS
from qorqut_operations.global_agents import global_agent_ids
from qorqut_operations.storage.files import file_hash

from .records_health import HEALTH, owner_or_coordinator

DESCRIPTION = ("Owner and coordinator read. Counts where the notes folders and registered documents disagree with the "
               "filesystem: unregistered .md under each active project's notes/, registered text documents whose file "
               "hash differs from the recorded one, and unregistered .md under agents' own notes/, with a few example "
               "paths of each. Changes nothing.")
KINDS = {"unregistered_notes": "unregistered .md in the project's notes/",
         "stale_registered": "registered text documents whose file no longer matches the recorded hash"}


def _counted(paths):
    return {"count": len(paths), "paths": paths[:20]}


def _unregistered(folder, root, registered):
    """Every .md below ``folder`` that ``registered`` lacks, as sorted paths relative to ``root``; links are not followed."""
    found = sorted(Path(directory) / name for directory, _, files in os.walk(folder) for name in files if name.endswith(".md"))
    return [path for path in (file.relative_to(root).as_posix() for file in found) if path not in registered]


class DocumentsHealth:
    def __init__(self, paths, *, clock=utc_clock):
        self.paths, self.clock = paths, clock

    def register(self, registry):
        registry.register(OperationDescriptor("documents_health", schema({"scope": {"const": "global"}}), effect_kind="read",
                                              description=DESCRIPTION, read=self.read, **HEALTH))
        return self

    @staticmethod
    def allowed(ctx, uow):
        owner_or_coordinator(ctx, uow, "Document health is read by the owner or the coordinator")

    def read(self, ctx, args, options, uow):
        self.allowed(ctx, uow)
        rows = uow.connection.execute(
            "SELECT id, slug, name, folder FROM projects WHERE archived_at IS NULL ORDER BY name, id").fetchall()
        report = {"as_of": timestamp(self.clock), "projects": {}, "agent_workspace_notes": self.agent_notes(uow)}
        projects = report["projects"] = {row["id"]: self.project(uow, row) for row in rows}
        report["totals"] = {"active_projects": len(rows),
                            **{kind: sum(project[kind]["count"] for project in projects.values()) for kind in KINDS},
                            "agent_workspace_notes": report["agent_workspace_notes"]["count"]}
        report["summary"] = self.summary(report)
        return report

    def project(self, uow, row):
        root, registered, stale = project_root(self.paths, row), set(), []
        for path, kind, recorded, current in uow.connection.execute(
                "SELECT path, kind, content_hash, archived=0 AND availability='ready' FROM documents WHERE project_id=? "
                "ORDER BY path", (row["id"],)):
            registered.add(path)
            if not current or not path or kind in BINARY_KINDS:
                continue
            try:
                digest = file_hash(root / path)
            except DomainError:
                digest = None
            if digest != (recorded or "").removeprefix("sha256:"):
                stale.append(path)
        return {"name": row["name"], "slug": row["slug"],
                "unregistered_notes": _counted(_unregistered(root / "notes", root, registered)),
                "stale_registered": _counted(stale)}

    def agent_notes(self, uow):
        """Unregistered notes in the global agents' own workspaces, as paths relative to the operations folder."""
        agents, operations = global_agent_ids(uow.connection), self.paths.operations
        names = dict(uow.connection.execute(
            f"SELECT id, display_name FROM principals WHERE id IN ({','.join('?' * len(agents))})", agents).fetchall())
        registered = {path for path, in uow.connection.execute(
            "SELECT path FROM documents WHERE project_id IS NULL AND path LIKE 'agents/%'")}
        found = {agent: _unregistered(agent_workspace(self.paths, agent) / "notes", operations, registered) for agent in agents}
        return {**_counted(sorted(path for paths in found.values() for path in paths)),
                "by_agent": {agent: {"name": names.get(agent, agent), "count": len(paths)}
                             for agent, paths in found.items() if paths}}

    @staticmethod
    def summary(report):
        lines = [f"{project['name']}: {project[kind]['count']} {meaning}" for project in report["projects"].values()
                 for kind, meaning in KINDS.items() if project[kind]["count"]]
        agents = report["agent_workspace_notes"]["count"]
        return lines + ([f"{agents} unregistered .md in agents' own notes/"] if agents else [])
