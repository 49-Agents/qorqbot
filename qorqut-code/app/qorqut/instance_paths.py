from __future__ import annotations

from collections.abc import Mapping
import os
import json
from uuid import UUID
from pathlib import Path
import re
from types import MappingProxyType

COMPONENTS = ("app", "operations_engine", "context_engine", "dashboard", "roles")
GRAPH_DIRECTORY = "context-graph"
PROJECTS_DIRECTORY = "projects"
SUBPROJECTS_DIRECTORY = "subprojects"  # inside a project, holding its subprojects
EXTENSIONS_DIRECTORY = "extensions"
# One folder name: no separators, traversal or hidden names.
SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class InstancePathError(ValueError):
    pass


def _absolute(value, label: str) -> Path:
    if not isinstance(value, (str, os.PathLike)):
        raise InstancePathError(f"{label} must be a path")
    path = Path(value)
    if not path.is_absolute():
        raise InstancePathError(f"{label} must be an absolute path")
    if ".." in path.parts or "\0" in str(path):
        raise InstancePathError(f"{label} must not contain traversal or NUL")
    return Path(os.path.realpath(path))


def _segment(value, label: str) -> str:
    if not isinstance(value, str) or SEGMENT.fullmatch(value) is None:
        raise InstancePathError(f"{label} must be one safe path segment")
    return value


class InstancePaths:
    __slots__ = ("_root", "_components", "_operations")

    def __init__(self, instance_root: Path, components: Mapping[str, Path]):
        if not isinstance(components, Mapping):
            raise InstancePathError("components must be a mapping of component names to absolute paths")
        root = _absolute(instance_root, "instance_root")
        if root == Path(root.anchor):
            raise InstancePathError("instance_root must not be the filesystem root")
        unknown = sorted(str(name) for name in components if name not in COMPONENTS)
        if unknown:
            raise InstancePathError(f"unknown components: {', '.join(unknown)}")
        resolved = {name: _absolute(components[name], f"component {name}")
                    for name in COMPONENTS if name in components}
        operations = root / "operations"
        if Path(os.path.realpath(operations)) != operations:
            raise InstancePathError("the operations root must not be a symlink")
        seen = {}
        for name, path in resolved.items():
            if path in seen:
                raise InstancePathError(f"components {seen[path]} and {name} name the same location")
            seen[path] = name
            if path.is_relative_to(operations) or operations.is_relative_to(path):
                raise InstancePathError(f"component {name} must be separate from the operations root")
            if root.is_relative_to(path):
                raise InstancePathError(f"instance_root must not be a component location or inside component {name}")
        if roles := resolved.get("roles"):
            for name, path in resolved.items():
                if name != "roles" and (path.is_relative_to(roles) or roles.is_relative_to(path)):
                    raise InstancePathError(f"component {name} must be separate from the roles component")
        object.__setattr__(self, "_root", root)
        object.__setattr__(self, "_components", MappingProxyType(resolved))
        object.__setattr__(self, "_operations", operations)

    def __setattr__(self, name, value):
        raise AttributeError("InstancePaths is immutable")

    def __delattr__(self, name):
        raise AttributeError("InstancePaths is immutable")

    def __eq__(self, other):
        return isinstance(other, InstancePaths) and (self._root, self._components) == (other._root, other._components)

    def __hash__(self):
        return hash((self._root, tuple(self._components.items())))

    def __repr__(self):
        return f"InstancePaths({str(self._root)!r}, { {k: str(v) for k, v in self._components.items()} })"

    @property
    def instance_root(self) -> Path:
        return self._root

    @property
    def components(self) -> Mapping[str, Path]:
        return self._components

    @property
    def operations(self) -> Path:
        return self._checked(self._operations)

    @property
    def runtime(self) -> Path:
        return self._checked(self._operations / ".runtime")

    @property
    def locks(self) -> Path:
        return self._checked(self._operations / ".runtime/locks")

    @property
    def database(self) -> Path:
        return self._checked(self._operations / ".runtime/operations.sqlite3")

    @property
    def context(self) -> Path:
        # the published repository, not operations/context
        return self._checked(self._operations / GRAPH_DIRECTORY)

    @property
    def context_runtime(self) -> Path:
        return self._checked(self._operations / ".runtime/context")

    @property
    def agentic_root(self) -> Path:
        return self._checked(self._operations / "agentic")

    @property
    def agentic_runtime(self) -> Path:
        return self._checked(self._operations / ".runtime/agentic")

    @property
    def overseer_archive(self) -> Path:
        return self._checked(self._operations / ".runtime/overseer/archive")

    @property
    def context_questions(self) -> Path:
        return self._checked(self._operations / ".runtime/context-questions.sqlite3")

    @property
    def history(self) -> Path:
        return self._checked(self._operations / ".runtime/history.git")

    @property
    def files(self) -> Path:
        return self._checked(self._operations / "files")

    @property
    def expert_agents(self) -> Path:
        return self._checked(self._operations / "expert-agents")

    def expert_workspace(self, class_id: str) -> Path:
        return self._checked(self._operations / "expert-agents/work" / _segment(class_id, "class id"))

    @property
    def expert_agents_runtime(self) -> Path:
        return self._checked(self._operations / ".runtime/expert-agents")

    @property
    def oncall_runtime(self) -> Path:
        return self._checked(self._operations / ".runtime/oncall")

    @property
    def installed_extensions(self) -> Path:
        return self._checked(self._root / "extensions")

    def extension_home(self, name: str) -> Path:
        return self._checked(self._operations / EXTENSIONS_DIRECTORY / _segment(name, "extension name"))

    def component(self, name: str) -> Path:
        if name not in COMPONENTS:
            raise InstancePathError(f"unknown component: {name!r}")
        try:
            return self._components[name]
        except KeyError:
            raise InstancePathError(f"component {name} is not configured") from None

    def project_root(self, folder: str) -> Path:
        """folder is a slug, or <slug>/subprojects/<slug>... for a subproject."""
        if not isinstance(folder, str):
            raise InstancePathError("project folder must be one safe path segment")
        parts = folder.split("/")
        if len(parts) % 2 == 0 or any(part != SUBPROJECTS_DIRECTORY for part in parts[1::2]):
            raise InstancePathError("project folder must be a project slug or a subproject path")
        for part in parts[::2]:
            _segment(part, "project folder")
        return self._checked(self._operations.joinpath(PROJECTS_DIRECTORY, *parts))

    def project_code(self, folder: str) -> Path:
        return self._checked(self.project_root(folder) / "code")

    def agent_workspace(self, agent_id: str) -> Path:
        agent = _segment(agent_id, "agent id")
        return self._checked(self._operations / "agents" / self.global_agent_workspaces().get(agent, agent))

    def global_agent_workspaces(self) -> dict[str, str]:
        """Explicit agent id to folder name; it chooses a location only, never a role or permission."""
        path = self._checked(self._root / "config/global-agent-workspaces.json")
        try:
            with path.open("rb") as stream:
                raw = stream.read(8193)
        except FileNotFoundError:
            return {}
        try:
            value = json.loads(raw)
            if (len(raw) > 8192 or not isinstance(value, dict) or set(value) != {"version", "agents"}
                    or value["version"] != 1):
                raise ValueError
            agents = value["agents"]
            folders = ("ordubashy", "learning-applier", "founder", "marketing")
            if (not isinstance(agents, dict) or len(set(agents.values())) != len(agents)
                    or any(str(UUID(key)) != key or folder not in folders for key, folder in agents.items())):
                raise ValueError
            return agents
        except (ValueError, TypeError, AttributeError):
            raise InstancePathError("Invalid fixed global-agent workspace mapping") from None

    def agent_files(self, agent_id: str) -> Path:
        return self._checked(self.agent_workspace(agent_id) / "files")

    def agent_transcripts(self, agent_id: str) -> Path:
        return self._checked(self.agent_workspace(agent_id) / "transcripts")

    def _checked(self, path: Path) -> Path:
        # at every access, so that links made after construction are refused too
        if Path(os.path.realpath(path)) != path:
            raise InstancePathError(f"path leaves the instance through a symlink: {path}")
        return path
