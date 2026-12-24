"""Host-owned registration and lifecycle wiring for operational history.

The snapshot engine is ``qorqut_operations.history_exports``. This module gives it the installation's facts: where the
operations root and history repository are, how a registered area maps to a folder, which identifiers are safe path
segments, the catalog of exported rows, the area provider and the clock. The location and area adapters go through
``InstancePaths`` on every call, so its symlink and traversal refusals are re-applied each time, and a refused path
becomes the same ``DomainError`` (or blocked area) as before; nothing resolved here is remembered.
"""
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.history_exports import (ProjectFolder, GlobalAgentFiles, GlobalFiles,
                                               History, HistoryObserver, ResolvedArea)
from qorqut_operations.history_exports._areas import MAXIMUM_EXCLUDED

from qorqut.instance_paths import SEGMENT, InstancePathError, InstancePaths

from .catalog import catalog

# The least time between two automatic snapshots, and the periodic scan for file changes. Every committed write is a
# hint, and the service commits bookkeeping every second, so this is in practice how often a snapshot runs. A snapshot
# reads every exported row; one a minute was a steady share of the service's processor time for a history whose
# intermediate edits are allowed to coalesce.
SNAPSHOT_SECONDS = 1800.0  # half an hour: on a large store one pass can hold the database for many seconds


# These are projections or independently protected sources, not authored
# working notes. Runtime/config/nested repositories also have capture rules.
PROJECT_EXCLUDED = ("exports", "tables", "context/email", "context/agent-memory",
                    "agents", "code", "sessions", "transcripts", "logs", "browser")


def registered_areas(uow):
    areas = [GlobalFiles()]
    rows = uow.connection.execute("SELECT id,slug,folder FROM projects").fetchall()
    areas.extend(GlobalAgentFiles(row["agent_id"])
                 for row in uow.connection.execute("SELECT agent_id FROM agent_profiles ORDER BY agent_id"))
    # A subproject's folder sits inside its top-level Project's folder, so it is captured as part of that area, with the
    # same exclusions applied below it (bounded by the engine's limit: past it, the rest is captured rather than failing).
    nested = {}
    for row in rows:
        if row["folder"]:
            top, below = row["folder"].split("/", 1)
            nested.setdefault(top, []).append(below)
    areas.extend(ProjectFolder(row["slug"], excluded=(*PROJECT_EXCLUDED, *(
                     f"{below}/{item}" for below in sorted(nested.get(row["slug"], ())) for item in PROJECT_EXCLUDED))[:MAXIMUM_EXCLUDED])
                 for row in sorted(rows, key=lambda row: row["slug"]) if not row["folder"])
    return areas


def locations_of(paths):
    """``() -> (operations root, history repository)`` through ``InstancePaths``, validated again on every call."""
    def locations():
        try:
            return paths.operations, paths.history
        except InstancePathError as error:
            raise DomainError("history_unavailable", "The history location is not available",
                              details={"reason": "unsafe_path"}) from error
    return locations


def area_resolver(paths):
    """``(validated areas) -> resolved areas``: each registered ID or slug becomes its folder through ``InstancePaths``.

    A folder whose existing path crosses a symlink is not an error of the selection: it is returned refused, and the
    capture reports it as an excluded symlink without reading any of it."""
    def resolve(areas):
        operations = paths.operations
        resolved = []
        for area in areas:
            try:
                if isinstance(area, GlobalFiles):
                    folder = paths.files
                elif isinstance(area, GlobalAgentFiles):
                    folder = paths.agent_files(area.agent_id)
                else:
                    folder = paths.project_root(area.project)
            except InstancePathError:
                resolved.append(ResolvedArea.refused(area))
                continue
            resolved.append(ResolvedArea.located(area, folder.relative_to(operations).parts))
        return tuple(resolved)
    return resolve


def history_over(database, paths, *, catalog, areas, clock, git_runner=None, git_timeout=300):
    """The engine bound to one explicit ``InstancePaths``; ``history_for`` is the installation's own selection of the rest."""
    if not isinstance(paths, InstancePaths):
        raise TypeError("History needs the explicit InstancePaths")
    return History(database, locations=locations_of(paths), resolve_areas=area_resolver(paths),
                   safe_segment=SEGMENT.fullmatch, catalog=catalog, areas=areas, clock=clock, git_runner=git_runner,
                   git_timeout=git_timeout)


def history_for(database, paths, extensions=()):
    return history_over(database, paths, catalog=catalog(extensions), areas=registered_areas, clock=utc_now)


def bind(runtime):
    # The store's recorded extension tables, and the record itself, are classified and not exported; so is the frozen storage of
    # a retired extension that the store carries.
    from qorqut.composition import retired_storage
    from qorqut.composition.extension_tables import history
    runtime.history = history_for(runtime.database, runtime.paths,
                                  (*runtime.selection.history(),
                                   *retired_storage.history(runtime.database.assembly, runtime.selection.ids),
                                   *history(runtime.database.assembly)))
    runtime.history_observer = HistoryObserver(runtime.history.snapshot, interval=SNAPSHOT_SECONDS)
    runtime.changes.add_commit_listener(runtime.history_observer.notify_commit)


def start(runtime):
    runtime.history.validate()  # serving never initializes or repairs a target
    runtime.history_observer.start()
