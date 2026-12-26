"""The installation's facts for the snapshot engine in ``qorqut_operations.history_exports``."""
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.history_exports import (GlobalAgentFiles, GlobalFiles, History, HistoryObserver, ProjectFolder,
                                               ResolvedArea)
from qorqut_operations.history_exports._areas import MAXIMUM_EXCLUDED

from qorqut.instance_paths import SEGMENT, InstancePathError, InstancePaths

from .catalog import catalog

# A pass reads every exported row and holds the database for seconds, so commits are coalesced over this interval.
SNAPSHOT_SECONDS = 1800.0
PROJECT_EXCLUDED = ("exports", "tables", "context/email", "context/agent-memory",
                    "agents", "code", "sessions", "transcripts", "logs", "browser")


def registered_areas(uow):
    rows = uow.connection.execute("SELECT id,slug,folder FROM projects").fetchall()
    areas = [GlobalFiles(), *(GlobalAgentFiles(row["agent_id"]) for row in
                              uow.connection.execute("SELECT agent_id FROM agent_profiles ORDER BY agent_id"))]
    # A subproject's folder lies inside its top-level project's, so it is captured there, with the same exclusions below it.
    nested = {}
    for row in rows:
        if row["folder"]:
            top, below = row["folder"].split("/", 1)
            nested.setdefault(top, []).append(below)
    for row in sorted(rows, key=lambda row: row["slug"]):
        if not row["folder"]:
            below = [f"{folder}/{item}" for folder in sorted(nested.get(row["slug"], ())) for item in PROJECT_EXCLUDED]
            # Past the engine's limit the rest is captured rather than the snapshot failing.
            areas.append(ProjectFolder(row["slug"], excluded=(*PROJECT_EXCLUDED, *below)[:MAXIMUM_EXCLUDED]))
    return areas


def history_for(database, paths, extensions=()):
    if not isinstance(paths, InstancePaths):
        raise TypeError("History needs the explicit InstancePaths")

    # InstancePaths is asked on every call, so its symlink and traversal refusals are never cached.
    def locations():
        try:
            return paths.operations, paths.history
        except InstancePathError as error:
            raise DomainError("history_unavailable", "The history location is not available",
                              details={"reason": "unsafe_path"}) from error

    def resolve(areas):
        operations, resolved = paths.operations, []
        for area in areas:
            try:
                if isinstance(area, GlobalFiles):
                    folder = paths.files
                elif isinstance(area, GlobalAgentFiles):
                    folder = paths.agent_files(area.agent_id)
                else:
                    folder = paths.project_root(area.project)
            except InstancePathError:
                # Refused, not an error: the capture reports it as an excluded symlink without reading it.
                resolved.append(ResolvedArea.refused(area))
                continue
            resolved.append(ResolvedArea.located(area, folder.relative_to(operations).parts))
        return tuple(resolved)

    return History(database, locations=locations, resolve_areas=resolve, safe_segment=SEGMENT.fullmatch,
                   catalog=catalog(extensions), areas=registered_areas, clock=utc_now, git_runner=None, git_timeout=300)


def bind(runtime):
    from qorqut.composition import retired_storage
    from qorqut.composition.extension_tables import history

    # Extension tables, their record and retired extensions' storage must be classified too.
    assembly = runtime.database.assembly
    runtime.history = history_for(runtime.database, runtime.paths,
                                  (*runtime.selection.history(),
                                   *retired_storage.history(assembly, runtime.selection.ids),
                                   *history(assembly)))
    runtime.history_observer = HistoryObserver(runtime.history.snapshot, interval=SNAPSHOT_SECONDS)
    runtime.changes.add_commit_listener(runtime.history_observer.notify_commit)


def start(runtime):
    runtime.history.validate()  # serving never initializes or repairs a target
    runtime.history_observer.start()
