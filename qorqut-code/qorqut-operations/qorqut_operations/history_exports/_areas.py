from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import combinations
from typing import Any, Union, get_args

from qorqut_operations.errors import DomainError

MAXIMUM_AREAS = 5_000
MAXIMUM_EXCLUDED = 1024
MAXIMUM_SUBTREE = 512


# ``excluded`` lists subtrees, relative to the area, that a domain generates itself.
@dataclass(frozen=True)
class GlobalFiles:
    excluded: tuple[str, ...] = ()

    kind = "global_files"
    identifiers = ()


@dataclass(frozen=True)
class GlobalAgentFiles:
    agent_id: str
    excluded: tuple[str, ...] = ()

    kind = "global_agent_files"

    @property
    def identifiers(self):
        return (self.agent_id,)


@dataclass(frozen=True)
class ProjectFolder:
    project: str
    excluded: tuple[str, ...] = ()

    kind = "project_folder"

    @property
    def identifiers(self):
        return (self.project,)


Area = Union[GlobalFiles, GlobalAgentFiles, ProjectFolder]
AreaProvider = Callable[[Any], Iterable[Area]]


def _label(area):
    return ":".join((area.kind, *area.identifiers))


def invalid(message, **details):
    return DomainError("history_areas_invalid", message, details=details or None)


def _subtree(value):
    if not isinstance(value, str) or not 0 < len(value) <= MAXIMUM_SUBTREE:
        raise invalid("An excluded subtree is a short relative path")
    if "\\" in value or "\0" in value or not {"", ".", ".."}.isdisjoint(value.split("/")):
        raise invalid("An excluded subtree must be a normalized relative path", subtree=value[:80])
    return value


@dataclass(frozen=True)
class ResolvedArea:
    """Where the host placed an area: ``parts`` below the operations root (``excluded`` likewise), or why it is
    ``blocked``."""

    area: Area
    label: str
    parts: tuple[str, ...] | None
    excluded: frozenset[str]
    blocked: str | None = None

    @classmethod
    def located(cls, area: Area, parts: Iterable[str]) -> ResolvedArea:
        parts = tuple(parts)
        return cls(area, _label(area), parts, frozenset("/".join((*parts, _subtree(item))) for item in area.excluded))

    @classmethod
    def refused(cls, area: Area, reason: str = "symlink") -> ResolvedArea:
        return cls(area, _label(area), None, frozenset(), reason)


def validate(raw, safe_segment) -> tuple[Area, ...]:
    areas = tuple(raw)
    if len(areas) > MAXIMUM_AREAS:
        raise invalid("The area provider returned too many areas")
    seen = set()
    for area in areas:
        if type(area) not in get_args(Area):
            raise invalid("Areas are GlobalFiles, GlobalAgentFiles or ProjectFolder values")
        if not all(isinstance(name, str) and safe_segment(name) for name in area.identifiers):
            raise invalid("An area names a registered ID or slug that is not one safe path segment", kind=area.kind)
        excluded = area.excluded
        if not isinstance(excluded, (tuple, list)):
            raise invalid("An area's excluded subtrees are a tuple of relative paths", kind=area.kind)
        if len(excluded) > MAXIMUM_EXCLUDED or len({_subtree(item) for item in excluded}) < len(excluded):
            raise invalid("An area's excluded subtrees are unique and bounded", kind=area.kind)
        label = _label(area)
        # A file system that ignores case would give two such areas one folder.
        if label.casefold() in seen:
            raise invalid("An area is selected more than once", area=label)
        seen.add(label.casefold())
    return tuple(sorted(areas, key=_label))


def check_resolved(selection, resolved) -> tuple[ResolvedArea, ...]:
    try:
        resolved = tuple(resolved)
    except TypeError:
        raise invalid("The area resolver must return an iterable of resolved areas") from None
    if [item.area if type(item) is ResolvedArea else None for item in resolved] != [*selection]:
        raise invalid("The area resolver must return one resolved area for each selected area, in order")
    located = [(item.label, [part.casefold() for part in item.parts]) for item in resolved if item.parts]
    for (first, above), (second, below) in combinations(located, 2):
        depth = min(len(above), len(below))
        if above[:depth] == below[:depth]:
            raise invalid("Areas overlap", first=first, second=second)
    return resolved
