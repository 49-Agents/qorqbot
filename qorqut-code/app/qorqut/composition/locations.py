from __future__ import annotations

from pathlib import Path, PurePosixPath

from qorqut_operations.contracts import DomainError
from qorqut_operations.projects.hierarchy import folder_of

from qorqut.instance_paths import GRAPH_DIRECTORY, PROJECTS_DIRECTORY, InstancePathError, InstancePaths


def _located(paths, locate):
    if not isinstance(paths, InstancePaths):
        raise DomainError("invalid_configuration", "Locations require the explicit instance paths")
    try:
        return locate()
    except InstancePathError as exc:
        raise DomainError("invalid_configuration", f"Registered location is unavailable: {exc}") from exc


def _folder(project):
    folder = folder_of(project) if hasattr(project, "keys") else None
    if folder and isinstance(folder, str):
        return folder
    raise DomainError("invalid_configuration", "A registered project folder is required")


def project_root(paths, project) -> Path:
    return _located(paths, lambda: paths.project_root(_folder(project)))


def project_code(paths, project) -> Path:
    return _located(paths, lambda: paths.project_code(_folder(project)))


def agent_workspace(paths, agent_id) -> Path:
    """The workspace of a registered agent, or the folder of the Expert class whose principal ``agent_id`` is."""
    expert = None
    try:
        classes = getattr(paths, "expert_agents", None)
    except InstancePathError:
        classes = None
    if classes is not None:
        from qorqut.expert_agents.identity import class_for
        expert = class_for(Path(classes), agent_id)
    return _located(paths, lambda: paths.agent_workspace(agent_id) if expert is None else paths.expert_workspace(expert.id))


def agent_workspace_of(paths, agent_id) -> Path:
    return agent_workspace(paths, agent_id)


def document_root(paths, project, relative_path) -> Path:
    if project is not None:
        return project_root(paths, project)
    # Graph files change only through the Context queue and edit authority.
    if PurePosixPath(relative_path).parts[:1] == (GRAPH_DIRECTORY,):
        raise DomainError("forbidden", "That location belongs to the published Context and cannot hold managed documents")
    return paths.operations


def relative_to_operations(paths, path) -> str:
    try:
        return Path(path).relative_to(paths.operations).as_posix()
    except ValueError as exc:
        raise DomainError("forbidden", "The registered location is outside the operations root") from exc


def document_location(paths, project, relative_path) -> str:
    return relative_to_operations(paths, document_root(paths, project, relative_path) / relative_path)


def document_path_at(paths, project, location):
    """The inverse of ``document_location``; None for a location outside the project's folder."""
    folder = relative_to_operations(paths, project_root(paths, project)) + "/"
    return location[len(folder):] if location.startswith(folder) else None


def document_path_at_global(paths, location):
    """None for a location in the projects, runtime or Context graph tree."""
    return None if location.split("/", 1)[0] in (PROJECTS_DIRECTORY, ".runtime", GRAPH_DIRECTORY) else location
