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

_REQUEST = '{"operation":"lifecycle.recover","arguments":{}}'


def _outside_installation():
    """The package folders this interpreter needs PYTHONPATH for: none when installed, the sources of a checkout."""
    installed = [Path(sysconfig.get_path(name)).resolve() for name in ("purelib", "platlib")]
    folders = [Path(package.__file__).resolve().parents[1] for package in (qorqut_agentic, qorqut_system)]
    return list(dict.fromkeys(str(folder) for folder in folders if folder not in installed))


def _powershell(value):
    # PowerShell also ends a quoted word at a typographic quote.
    return "'" + "".join(char * 2 if char in "'‘’‚‛" else char for char in value) + "'"


def recovery_command(paths, *, windows=None):
    if windows is None:
        windows = platform.family() == "windows"
    roots, sources, git = dict(ROOTS), _outside_installation(), shutil.which("git")
    # -I would ignore PYTHONPATH, so a checkout uses -P.
    words = [sys.executable, "-P" if sources else "-I", "-B", "-m", "qorqut_agentic",
             "--root", str(paths.agentic_root), "--state", str(paths.agentic_runtime),
             *(["--git-executable", os.path.abspath(git)] if git else []),
             "--instance-lock", str(paths.runtime / LOCK_NAME),
             "--overseer-worktrees", str(roots["application_worktrees"](paths)),
             "--overseer-states", str(roots["application_states"](paths))]
    if windows:
        prefix = f"$env:PYTHONPATH={_powershell(';'.join(sources))}; " if sources else ""
        return f"{prefix}{_powershell(_REQUEST)} | & " + " ".join(map(_powershell, words))
    if sources:
        words[:0] = ["env", "PYTHONPATH=" + ":".join(sources)]
    return f"printf '%s\\n' {shlex.quote(_REQUEST)} | {shlex.join(words)}"
