from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

from qorqut_operations.contracts import DomainError
from qorqut_system import locks, private_files
from qorqut.file_viewer.paths import escape_label, viewer_url

MAX_BYTES = 25 * 1024 * 1024
RECEIPT, LOCK = ".receipt.json", ".upload.lock"


def _unavailable(message="The saved attachment is unavailable"):
    return DomainError("file_unavailable", message)


def validate(key, name, data):
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{8,120}", key):
        raise DomainError("validation_error", "A stable upload key is required")
    if (not isinstance(name, str) or name in ("", ".", "..") or len(name.encode("utf-8")) > 255
            or re.search(r"[\x00-\x1f\x7f/\\]", name)):
        raise DomainError("validation_error", "Choose a file with a valid filename")
    if len(data) > MAX_BYTES:
        raise DomainError("payload_too_large", "Files must be 25 MB or smaller")


@contextmanager
def _folder(root, workspace, identity):
    """The folder of one upload key. An ``OSError`` in the block is ``file_unavailable`` too."""
    try:
        parts = Path(workspace).relative_to(root).parts
    except ValueError:
        raise DomainError("forbidden", "The agent workspace is outside this instance") from None
    if not parts or {".", ".."}.intersection(parts):
        raise DomainError("forbidden", "Invalid agent workspace")
    folder = None
    try:
        folder = private_files.open_folder(Path(root))
        for part in (*parts, "downloads", identity):
            parent, folder = folder, private_files.open_child_folder(folder, part, create=True, sync=False)
            parent.close()
        yield folder
    except OSError as error:
        raise _unavailable("The file could not be saved in the agent's downloads") from error
    finally:
        if folder is not None:
            folder.close()


def read(folder, name, limit):
    """None without such an entry."""
    try:
        fd = private_files.open_entry(folder, name, os.O_RDONLY | private_files.nonblocking_file_flag())
    except FileNotFoundError:
        return None
    try:
        found, data = os.fstat(fd), None
        if stat.S_ISREG(found.st_mode) and found.st_size <= limit:
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(limit + 1)
        if data is None or len(data) > limit:
            raise _unavailable()
        return data
    finally:
        os.close(fd)


def _create(folder, name, data):
    """The link never overwrites a file, such as the one a crash left without its receipt."""
    temporary = f".incoming-{uuid.uuid4().hex}"
    fd = private_files.open_entry(folder, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(fd)
        private_files.link_entry(folder, temporary, name)
        private_files.sync_folder(folder)
    finally:
        private_files.remove_entry(folder, temporary)


def save(root, profile, principal_id, binding, key, name, data):
    """A repeat of the same key, file and binding finds the file of the first call."""
    validate(key, name, data)
    agent_id, workspace = profile["agent_id"], profile["workspace"]
    identity = uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([principal_id, agent_id, key])).hex
    filename = re.sub(r"[%<>]", "_", name)  # these break Markdown targets and the viewer's paths
    if filename in (RECEIPT, LOCK):
        filename = "file-" + filename

    def digest(content):
        return hashlib.sha256(content).hexdigest()
    expected = {"agent_id": agent_id, "principal_id": principal_id, "binding": binding, "name": name, "filename": filename,
                "sha256": digest(data), "size": len(data)}
    with _folder(root, workspace, identity) as folder, closing(locks.open_lock(folder, LOCK, nonblock=True)) as lock:
        if not stat.S_ISREG(os.fstat(lock.descriptor).st_mode):
            raise _unavailable("The attachment is unavailable")
        try:
            lock.acquire(exclusive=True, wait=False)
        except BlockingIOError:
            raise DomainError("busy", "This file is still being saved; retry shortly", retryable=True) from None
        receipt = read(folder, RECEIPT, 16384)
        if receipt is not None and json.loads(receipt) != expected:
            raise DomainError("idempotency_conflict", "This upload key already belongs to another file")
        saved = read(folder, filename, MAX_BYTES)
        if saved is None:
            if receipt is not None:
                raise _unavailable("The saved attachment was moved or deleted")
            _create(folder, filename, data)
        elif digest(saved) != expected["sha256"]:
            raise DomainError("idempotency_conflict", "The saved attachment has changed")
        if receipt is None:
            _create(folder, RECEIPT, json.dumps(expected, sort_keys=True).encode())
    path = Path(workspace) / "downloads" / identity / filename
    return {"id": identity, "name": name, "size": len(data), "path": str(path),
            "url": viewer_url(path=path.relative_to(root).as_posix()), "reference": f"[{escape_label(name)}](<{path}>)"}
