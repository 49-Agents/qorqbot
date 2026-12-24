"""Recording the owner's edit of one content file in that piece's own Git repository.

Only a piece folder that holds a real ``.git`` directory of its own is used: no repository is looked for above it, so
a piece inside another checkout is saved without a commit. The commit is made by a fixed identity, and everything
that could run something else (hooks, signing, a system or global configuration, a credential prompt) is switched
off, while a repository, work tree, index or common directory named by the process that started Qorqbot is never
inherited. Nothing here may fail a save: a missing git, a timeout or a refused command is one logged warning, and the
file the owner wrote stays written.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import stat
import subprocess

logger = logging.getLogger(__name__)
TIMEOUT_SECONDS = 15
# One fixed author for the owner's own edits, whatever this machine's Git is configured with.
SETTINGS = (("core.hooksPath", os.devnull), ("commit.gpgsign", "false"),
            ("user.name", "Owner"), ("user.email", "owner@qorqbot.invalid"))
ENVIRONMENT = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
# A repository, work tree, index or common directory named by whoever started Qorqbot is never inherited: git reads the
# piece folder and nothing else.
UNINHERITED = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


def environment():
    """The environment git is run with: everything else, without an inherited repository and with git's own settings."""
    return {**{name: value for name, value in os.environ.items() if name not in UNINHERITED}, **ENVIRONMENT}


def repository(folder):
    """Whether ``folder`` holds a ``.git`` directory of its own; a symlink or a file named ``.git`` is not one."""
    try:
        return stat.S_ISDIR(os.lstat(folder / ".git").st_mode)
    except OSError:
        return False


def _run(folder, *arguments):
    command = ["git", *[part for key, value in SETTINGS for part in ("-c", f"{key}={value}")], *arguments]
    return subprocess.run(command, cwd=str(folder), env=environment(), stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=TIMEOUT_SECONDS, check=False)


def _output(result):
    return (result.stderr or result.stdout or b"").decode("utf-8", "replace").strip().splitlines()


def record(piece, relative):
    """``(committed, version)``: add and commit ``relative`` (a path inside ``piece``) where that folder is a repository.

    ``(False, None)`` when the piece folder holds no ``.git`` of its own, and also when git is unavailable, slow or
    refuses: in both cases the owner's text is already saved and nothing else changes.
    """
    folder = Path(piece)
    if not repository(folder):
        return False, None
    try:
        added = _run(folder, "add", "--", relative)
        if added.returncode != 0:
            raise OSError(f"git add failed ({added.returncode}): {' '.join(_output(added))}")
        committed = _run(folder, "commit", "-m", f"Owner edit: {relative}")
        if committed.returncode != 0:
            raise OSError(f"git commit failed ({committed.returncode}): {' '.join(_output(committed))}")
        shown = _run(folder, "rev-parse", "--short", "HEAD")
        version = shown.stdout.decode("utf-8", "replace").strip() if shown.returncode == 0 else ""
        if not version:
            raise OSError(f"git could not report the commit ({shown.returncode})")
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("The edit of %s was saved but not committed: %s", relative, error)
        return False, None
    return True, version
