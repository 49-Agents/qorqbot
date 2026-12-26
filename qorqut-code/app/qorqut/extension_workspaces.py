from __future__ import annotations

from dataclasses import dataclass
import logging

from qorqut.extension_contract import WorkspaceList

LOGGER = logging.getLogger(__name__)
RENDERER = "record_lists"  # dashboard/js/record-lists.js
KEY_PREFIX = "ext_"  # keeps clear of the pane's own view keys


@dataclass(frozen=True)
class RecordListType:
    key: str
    display_name: str
    supported_roles: frozenset[str]
    lists: tuple[WorkspaceList, ...]
    renderer: str = RENDERER
    presentation_actions: tuple[str, ...] = ()

    def view(self) -> dict:
        """The shape of `qorqut.workspaces.WorkspaceType.view`, plus `lists`."""
        return {"key": self.key, "display_name": self.display_name, "supported_roles": sorted(self.supported_roles),
                "renderer": self.renderer, "presentation_actions": list(self.presentation_actions), "description": "",
                "lists": [{**vars(item), "record_types": list(item.record_types)} for item in self.lists]}


class HostWorkspaceTypes:
    def __init__(self, registry):
        self.registry = registry
        self._told: set = set()

    def fault(self, finding):
        if finding not in self._told:
            self._told.add(finding)
            LOGGER.warning("Record-list workspace types are not offered: %s", finding)

    def types(self, *, connection=None) -> tuple[RecordListType, ...]:
        try:
            entries = self.registry.list(connection=connection)
        except Exception as error:
            self.fault(f"the installed extensions cannot be read ({type(error).__name__}).")
            return ()
        return tuple(RecordListType(f"{KEY_PREFIX}{entry.id}", space.name, frozenset(entry.roles), space.lists)
                     for entry in entries
                     if entry.status == "ready" and entry.roles
                     and (space := entry.manifest and entry.manifest.workspace))
