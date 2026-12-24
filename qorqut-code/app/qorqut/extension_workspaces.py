"""The pane's record-list workspace types that installed extensions declare (docs/EXTENSION-CONTRACT.md section 6).

``HostWorkspaceTypes`` is the provider the workspace service asks at each ``workspace_types`` read. It reads each installed
extension's manifest through the registry, never a dashboard file: an extension whose manifest declares a ``workspace``
gives one workspace type while it is ``ready`` and in effect for at least one agent, exactly as its record types exist
(``qorqut.extension_records``). The type's key is ``ext_`` and the extension's own id, so an extension can never take the
key of one of the pane's own views; its lists are drawn by the dashboard's ``record_lists`` renderer, and the extension
ships no code for them. The roles it is offered to are the roles of the agents it is in effect for now, so a switch or a
status change shows without a restart.

The type is owner-facing only: it declares no presentation fields and no agent tool drives it. Whatever goes wrong here
gives no type, never a failed call.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from qorqut.extension_contract import WorkspaceList

LOGGER = logging.getLogger(__name__)
# The dashboard renderer that draws these types; it ships with Qorqbot (dashboard/js/record-lists.js).
RENDERER = "record_lists"
# A workspace type's key names the extension, in a namespace the pane's own view keys cannot take.
KEY_PREFIX = "ext_"


@dataclass(frozen=True)
class RecordListType:
    """One workspace type an installed extension declares: its key, name, the roles it is on for and its lists."""

    key: str
    display_name: str
    supported_roles: frozenset[str]
    lists: tuple[WorkspaceList, ...]
    renderer: str = RENDERER
    presentation_actions: tuple[str, ...] = ()

    def view(self) -> dict:
        """The type as ``workspace_types`` answers it: the shape of ``qorqut.workspaces.WorkspaceType.view`` plus the
        lists the renderer draws."""
        return {"key": self.key, "display_name": self.display_name, "supported_roles": sorted(self.supported_roles),
                "renderer": self.renderer, "presentation_actions": list(self.presentation_actions), "description": "",
                "lists": [{"id": item.id, "label": item.label, "icon": item.icon,
                           "record_types": list(item.record_types)} for item in self.lists]}


class HostWorkspaceTypes:
    """The record-list workspace types of the installed extensions, read from the registry at each call."""

    def __init__(self, registry):
        self.registry = registry
        self._told: set = set()

    def fault(self, finding):
        """One fault of the registry read, logged once, so a broken store does not fill the log."""
        if finding in self._told:
            return
        self._told.add(finding)
        LOGGER.warning("Record-list workspace types are not offered: %s", finding)

    def types(self, *, connection=None) -> tuple[RecordListType, ...]:
        """One type for each extension that is ``ready``, declares a ``workspace`` and is in effect for some agent."""
        try:
            entries = self.registry.list(connection=connection)
        except Exception as error:  # a broken read gives no type; the call goes on
            self.fault(f"the installed extensions cannot be read ({type(error).__name__}).")
            return ()
        found = []
        for entry in entries:
            workspace = entry.manifest.workspace if entry.manifest is not None else None
            if entry.status != "ready" or workspace is None or not entry.roles:
                continue
            found.append(RecordListType(f"{KEY_PREFIX}{entry.id}", workspace.name, frozenset(entry.roles),
                                        workspace.lists))
        return tuple(found)
