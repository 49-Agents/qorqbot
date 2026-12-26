"""Saving a file for the owner; no error names a path or value or chains a cause."""

from __future__ import annotations

import os
from pathlib import Path
import re
import uuid

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files
from qorqut_system.errors import LayerError

from .composition import locations
from .extensions import EXTENSION_ID
from .file_viewer.paths import markdown_link, viewer_url

FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")
EXPORTS = "exports"


class ExportFolder:
    def __init__(self, paths, extension_id):
        if not isinstance(extension_id, str) or not EXTENSION_ID.fullmatch(extension_id):
            raise DomainError("invalid_configuration", "An extension id is a lowercase name")
        self.paths = paths
        self.extension_id = extension_id

    def save(self, agent_id, name, data):
        if not isinstance(name, str) or not FILE_NAME.fullmatch(name):
            raise DomainError("validation_error", "The export file name is not usable")
        if not isinstance(data, bytes):
            raise DomainError("validation_error", "The export file content is not usable")
        try:
            workspace = locations.agent_workspace(self.paths, agent_id)
        except DomainError:
            raise DomainError("validation_error", "The agent is not usable for an export") from None
        operations = self.paths.operations
        try:
            parts = workspace.relative_to(operations).parts
        except ValueError:
            raise DomainError("forbidden", "The agent workspace is outside this instance") from None
        if not parts or any(part in (".", "..") for part in parts):
            raise DomainError("forbidden", "Invalid agent workspace")
        path = locations.relative_to_operations(self.paths, Path(workspace, EXPORTS, self.extension_id, name))
        url = viewer_url(path=path)
        folder = None
        try:
            folder = private_files.open_folder(operations)
            for part in (*parts, EXPORTS, self.extension_id):
                child = private_files.open_child_folder(folder, part, create=True, sync=False)
                folder.close()
                folder = child
            _create(folder, name, data)
        except (OSError, LayerError):
            raise DomainError("file_unavailable", "The export file could not be saved") from None
        finally:
            if folder is not None:
                folder.close()
        return {"name": name, "size": len(data), "path": path, "url": url, "markdown": markdown_link(name, url)}


def _create(folder, name, data):
    temporary = ".incoming-" + uuid.uuid4().hex
    fd = private_files.open_entry(folder, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            private_files.link_entry(folder, temporary, name)
        except FileExistsError:
            raise DomainError("conflict", "An export file of that name already exists") from None
        private_files.sync_folder(folder)
    finally:
        private_files.remove_entry(folder, temporary, missing_ok=True)
