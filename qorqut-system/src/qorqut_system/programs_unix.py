from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil

HOOK_QUOTING = {"claude-code": "posix", "codex": "posix"}
_HEADERS = """#!/bin/sh
# Prints the Qorqut owner-session MCP authorization header for this root.
set -e
printf '{"Authorization":"Bearer %s"}' "$(tr -d '[:space:]' < "$(dirname "$0")/credential")"
"""


def rule_path(path) -> str:
    return "/" + str(path)


def launcher_text(parts, *, forward_arguments=False, header="", quoted=False) -> str:
    """``quoted`` says that the parts are shell words already."""
    words = (" ".join if quoted else shlex.join)(map(str, parts))
    # Added, not formatted: a header that is no text raises TypeError.
    return "#!/bin/sh\n" + header + "exec " + words + (' "$@"\n' if forward_arguments else "\n")


def mode_launcher(commands, *, header="") -> str:
    """``commands`` maps the launcher's single argument to the command it runs."""
    head = "#!/bin/sh\n" + header
    cases = "".join(f"  {mode}) exec {shlex.join(map(str, parts))} ;;\n" for mode, parts in commands.items())
    return f'{head}[ "$#" -eq 1 ] || exit 64\ncase "$1" in\n{cases}  *) exit 64 ;;\nesac\n'


def headers_launcher() -> str:
    return _HEADERS


def _holds(path, text):
    try:
        with open(path) as launcher:
            return launcher.read() == text and os.access(path, os.X_OK)
    except OSError:
        return False


def write_launcher(path, parts, *, mode=0o755, forward_arguments=False, header="", quoted=False,
                   keep_unchanged=False) -> None:
    path = Path(path)
    text = launcher_text(parts, forward_arguments=forward_arguments, header=header, quoted=quoted)
    if keep_unchanged and _holds(path, text):
        return
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(temporary, "w") as launcher:
            launcher.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def launcher_command(launcher) -> list:
    return ["/bin/sh", str(launcher)]


def client_command(program, arguments=(), *, launcher=None) -> list:
    if launcher is None:
        raise ValueError("A client on this system is given a launcher file")
    return launcher_command(launcher)


def system_path() -> str:
    return os.defpath


def find(name):
    return shutil.which(str(name), path=os.defpath)


def runnable(path):
    try:
        return os.path.isfile(path) and os.access(path, os.X_OK)
    except (OSError, ValueError):
        return False
