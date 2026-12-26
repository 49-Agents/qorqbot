from __future__ import annotations

import os
from pathlib import Path
import re
import stat
from typing import Any

from qorqut_system import private_files

from .errors import ReleaseError, refuse
from .io import normalized_path

ROOT_UID = 0


def _status(path, what):
    try:
        return os.lstat(path)
    except OSError as exc:
        raise ReleaseError(f"{what} cannot be inspected: {path}") from exc


def _check_release_root(root):
    status = _status(root, "release root")
    refuse(not stat.S_ISDIR(status.st_mode), f"release root must be an existing normal directory: {root}")
    refuse(private_files.owner_of(status) != ROOT_UID or status.st_mode & (stat.S_IWGRP | stat.S_IWOTH),
           f"release root must be root-owned and not group/world writable: {root}")


def _check_entries(entry):
    mode = _status(entry, "staged artifact entry").st_mode
    folder = stat.S_ISDIR(mode)
    refuse(not folder and not stat.S_ISREG(mode),
           f"privileged placement refuses a non-regular staged entry (link, device, FIFO or socket): {entry}")
    refuse(mode & (stat.S_ISUID | stat.S_ISGID), f"privileged placement refuses a setuid/setgid staged entry: {entry}")
    if folder:
        try:
            names = sorted(os.listdir(entry), reverse=True)
        except OSError as exc:
            raise ReleaseError(f"staged artifact directory cannot be read: {entry}") from exc
        for name in names:
            _check_entries(entry / name)


def commands(artifact: Path, release: Path) -> tuple[list[str], list[str], list[str]]:
    """Create, copy and restore the mode. There is no -p: a missing parent or an existing release is an error."""
    sudo = ["sudo", "-n"]
    return (
        [*sudo, "/usr/bin/mkdir", "--mode=0755", "--", str(release)],
        [*sudo, "/usr/bin/cp", "--recursive", "--no-dereference", "--preserve=mode,timestamps", "--no-preserve=ownership",
         "--", f"{artifact}/.", f"{release}/"],
        # The copy gave the new directory the mode of the private staging directory.
        [*sudo, "/usr/bin/chmod", "0755", "--", str(release)],
    )


def place(executor: Any, artifact: Path, release_root: Any, release_id: Any) -> Path:
    """The caller verified the artifact and verifies the copy."""
    refuse(getattr(executor, "host", None), "privileged artifact placement is only supported for the local executor")
    refuse(not isinstance(release_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,95}", release_id),
           "privileged artifact placement needs a validated release id")
    artifact = normalized_path(str(artifact), "staged artifact")
    refuse(not stat.S_ISDIR(_status(artifact, "staged artifact").st_mode), f"staged artifact must be a normal directory: {artifact}")
    root = normalized_path(release_root, "release_root")
    _check_release_root(root)
    release = root / release_id
    refuse(executor.entry_exists(release),
           f"release already exists (including a dangling link); it is never overwritten: {release}")
    _check_entries(artifact)
    interrupted = "failed or was interrupted; the new directory was not removed or retried, reconcile the release before any retry"
    for argv, problem in zip(commands(artifact, release), (
            f"creation of {release} failed; no copy was attempted and nothing was removed",
            f"copy into {release} {interrupted}", f"mode restore of {release} {interrupted}")):
        try:
            executor.run(argv)
        except ReleaseError as exc:
            raise ReleaseError("privileged " + problem) from exc
    return release
