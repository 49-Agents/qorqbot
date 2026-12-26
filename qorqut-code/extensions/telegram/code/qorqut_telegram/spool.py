import json
import os
from pathlib import Path
import re
import secrets
import time

from qorqut.private_files import read_private_file, require_private_directory, write_private_file
from qorqut_operations.contracts import DomainError
from .store import parse

SUFFIX = ".spool"
MAX_SPOOL_BYTES = 80_000


class SecretSpool:
    def __init__(self, directory):
        self.directory = Path(directory)

    def ensure(self):
        require_private_directory(self.directory, create=True)
        return self

    def _path(self, spool_id):
        if not re.fullmatch("[0-9a-f]{32}", spool_id or ""):
            raise DomainError("validation_error", "Invalid spool reference")
        return self.directory / (spool_id + SUFFIX)

    def put(self, text, expires_at):
        data = json.dumps({"expires_at": expires_at, "text": text}, ensure_ascii=False).encode("utf-8")
        if len(data) > MAX_SPOOL_BYTES:
            raise DomainError("validation_error", "Sensitive input is too large")
        spool_id = secrets.token_hex(16)
        write_private_file(self.directory, spool_id + SUFFIX, data)
        return spool_id

    def take(self, spool_id, now):
        """None when it is missing, unreadable or expired."""
        try:
            data = json.loads(read_private_file(self._path(spool_id), max_bytes=MAX_SPOOL_BYTES).decode("utf-8"))
            if isinstance(data, dict) and isinstance(data.get("text"), str) and parse(data["expires_at"]) > parse(now):
                return data["text"]
            self.delete(spool_id)
        except (DomainError, ValueError, KeyError):
            pass
        return None

    def delete(self, spool_id):
        try:
            path = self._path(spool_id)
            try:
                with open(path, "r+b") as handle:
                    handle.write(bytes(os.fstat(handle.fileno()).st_size))
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                pass
            path.unlink()
        except (DomainError, FileNotFoundError):
            return False
        return True

    def sweep(self, referenced, now, *, orphan_grace=60.0, wall=time.time):
        """``referenced`` None means unknown: only expired files go. A file younger than ``orphan_grace`` seconds may belong to a
        batch that is not committed yet."""
        def old(path):
            return wall() - path.stat().st_mtime >= orphan_grace

        def regular(*patterns):
            return [path for pattern in patterns for path in self.directory.glob(pattern) if path.is_file() and not path.is_symlink()]
        removed = 0
        for path in regular("*" + SUFFIX):
            spool_id = path.name.removesuffix(SUFFIX)
            if not re.fullmatch("[0-9a-f]{32}", spool_id):
                continue
            try:
                expired = parse(json.loads(path.read_bytes().decode("utf-8"))["expires_at"]) <= parse(now)
            except (OSError, ValueError, KeyError):
                expired = True
            try:
                orphan = old(path) and referenced is not None and spool_id not in referenced
            except OSError:
                continue
            if expired or orphan:
                removed += self.delete(spool_id)
        for path in regular("*.tmp", "paste-*.paste"):
            try:
                if orphan_grace <= 0 or old(path):
                    path.unlink(missing_ok=True)
            except OSError:
                continue
        return removed
