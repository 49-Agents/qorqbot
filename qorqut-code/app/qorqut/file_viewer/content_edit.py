"""Commits the owner's edit in the content piece's own Git repository; a failure never fails the save."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import stat
import subprocess

logger = logging.getLogger(__name__)
TIMEOUT_SECONDS = 15
SETTINGS = (("core.hooksPath", os.devnull), ("commit.gpgsign", "false"),
            ("user.name", "Owner"), ("user.email", "owner@qorqbot.invalid"))
ENVIRONMENT = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
UNINHERITED = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


def environment():
    return {**{name: value for name, value in os.environ.items() if name not in UNINHERITED}, **ENVIRONMENT}


def repository(folder):
    try:
        return stat.S_ISDIR(os.lstat(folder / ".git").st_mode)
    except OSError:
        return False


def record(piece, relative):
    """(committed, short version) after adding and committing ``relative`` inside ``piece``."""
    folder = Path(piece)
    if not repository(folder):
        return False, None

    def git(*arguments):
        options = [part for key, value in SETTINGS for part in ("-c", f"{key}={value}")]
        return subprocess.run(["git", *options, *arguments], cwd=str(folder), env=environment(),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=TIMEOUT_SECONDS, check=False)

    try:
        for step, arguments in (("add", ("--", relative)), ("commit", ("-m", f"Owner edit: {relative}"))):
            done = git(step, *arguments)
            if done.returncode != 0:
                lines = (done.stderr or done.stdout or b"").decode("utf-8", "replace").strip().splitlines()
                raise OSError(f"git {step} failed ({done.returncode}): {' '.join(lines)}")
        shown = git("rev-parse", "--short", "HEAD")
        version = shown.stdout.decode("utf-8", "replace").strip() if shown.returncode == 0 else ""
        if not version:
            raise OSError(f"git could not report the commit ({shown.returncode})")
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("The edit of %s was saved but not committed: %s", relative, error)
        return False, None
    return True, version
