"""A file an extension saves for the owner (contract section 10, rule 15).

The file goes into the calling agent's own folder, ``<workspace>/exports/<extension id>/<name>``, where the owner's
file viewer already serves it. The answer carries the viewer link, which the agent gives the owner in chat; the owner
previews and downloads the file there. A file is never replaced: a name that exists is a conflict.

The folder is reached and the file written as ``native_chat.uploads`` writes an owner's upload, through the system
layer (``qorqut_system.private_files``): one walk from the operations root, a symbolic link anywhere on the way
refused, a missing folder made with mode 0700, and the file written under a temporary name and linked to its own, so
an existing file is never overwritten. Constructing an ``ExportFolder`` creates and reads nothing.

Nothing here logs, and no error names a path, an agent or a value: an error raised here carries a fixed message and no
chained cause, so a traceback cannot show a path either.
"""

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

# One plain file name. It never starts with a dot, so it never meets the temporary names used here, and it holds no
# separator, space, ``%``, ``<`` or ``>``.
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")
EXPORTS = "exports"


def _name_refused():
    return DomainError("validation_error", "The export file name is not usable")


def _content_refused():
    return DomainError("validation_error", "The export file content is not usable")


def _unavailable():
    return DomainError("file_unavailable", "The export file could not be saved")


def _walk(operations, parts):
    """Open ``operations`` and then each of ``parts`` below it, one folder at a time, making a missing folder with
    mode 0700. The last ``Folder`` is returned; a folder is never left open on a failure."""
    folder = private_files.open_folder(operations)
    try:
        for part in parts:
            child = private_files.open_child_folder(folder, part, create=True, sync=False)
            folder.close()
            folder = child
    except BaseException:
        folder.close()
        raise
    return folder


def _create(folder, name, data):
    """Write ``data`` under a temporary name, sync it and link it to ``name``: an existing file is never overwritten.
    The temporary name is removed in every case."""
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


class ExportFolder:
    """The export folder of one extension, in the folder of whichever agent calls it."""

    def __init__(self, paths, extension_id):
        if not isinstance(extension_id, str) or not EXTENSION_ID.fullmatch(extension_id):
            raise DomainError("invalid_configuration", "An extension id is a lowercase name")
        self.paths = paths
        self.extension_id = extension_id

    def save(self, agent_id: str, name: str, data: bytes) -> dict:
        """Save ``data`` as ``name`` in the agent's ``exports/<extension id>/`` and answer its file-viewer link:
        ``name``, ``size``, ``path`` (relative to the operations root), ``url`` and ``markdown``. There is no size
        limit. A name that exists is a ``conflict`` and the file is left as it was."""
        if not isinstance(name, str) or not FILE_NAME.fullmatch(name):
            raise _name_refused()
        if not isinstance(data, bytes):
            raise _content_refused()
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
            folder = _walk(operations, (*parts, EXPORTS, self.extension_id))
            _create(folder, name, data)
        except (OSError, LayerError):
            raise _unavailable() from None
        finally:
            if folder is not None:
                folder.close()
        return {"name": name, "size": len(data), "path": path, "url": url, "markdown": markdown_link(name, url)}
