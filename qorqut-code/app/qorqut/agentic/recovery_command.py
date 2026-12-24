"""The command a refused start names to finish an interrupted change while Qorqbot is stopped.

It is run by an owner in their own shell and folder, so it carries everything this process knows: its interpreter, where
its packages are, its Git and this installation's folders.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import sysconfig

import qorqut_agentic
import qorqut_system
from qorqut_system import platform
from qorqut.service.ownership import LOCK_NAME

from .provisioning import ROOTS

_REQUEST = json.dumps({"operation": "lifecycle.recover", "arguments": {}}, separators=(",", ":"))


def _outside_installation():
    """The source folders the interpreter does not find by itself: none in a package, the checkout's in a checkout."""
    installed = {Path(sysconfig.get_path(name)).resolve() for name in ("purelib", "platlib")}
    folders = (Path(package.__file__).resolve().parents[1] for package in (qorqut_agentic, qorqut_system))
    return list(dict.fromkeys(str(folder) for folder in folders if folder not in installed))


def _powershell(value):
    for quote in "'‘’‚‛":
        value = value.replace(quote, quote * 2)
    return f"'{value}'"


def recovery_command(paths, *, windows=None):
    windows = platform.family() == "windows" if windows is None else windows
    folders = dict(ROOTS)
    sources = _outside_installation()
    # ``-I`` in a package, as the service itself runs; in a checkout ``-P``, which keeps PYTHONPATH and leaves the
    # owner's current folder off the import path.
    arguments = [sys.executable, "-P" if sources else "-I", "-B", "-m", "qorqut_agentic",
                 "--root", str(paths.agentic_root), "--state", str(paths.agentic_runtime)]
    git = shutil.which("git")
    if git:
        arguments += ["--git-executable", os.path.abspath(git)]
    arguments += ["--instance-lock", str(paths.runtime / LOCK_NAME),
                  "--overseer-worktrees", str(folders["application_worktrees"](paths)),
                  "--overseer-states", str(folders["application_states"](paths))]
    if windows:
        path = f"$env:PYTHONPATH={_powershell(';'.join(sources))}; " if sources else ""
        return f"{path}{_powershell(_REQUEST)} | & {' '.join(map(_powershell, arguments))}"
    if sources:
        arguments = ["env", "PYTHONPATH=" + ":".join(sources), *arguments]
    return f"printf '%s\\n' {shlex.quote(_REQUEST)} | {shlex.join(arguments)}"
