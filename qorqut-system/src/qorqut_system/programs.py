from __future__ import annotations

import re
import shlex
import sys

if sys.platform == "win32":
    from .programs_windows import (HOOK_QUOTING, client_command, find, headers_launcher, launcher_command,
                                   launcher_text, mode_launcher, rule_path, runnable, system_path, write_launcher)
else:
    from .programs_unix import (HOOK_QUOTING, client_command, find, headers_launcher, launcher_command,
                                launcher_text, mode_launcher, rule_path, runnable, system_path, write_launcher)

__all__ = ["HOOK_CLIENTS", "client_command", "command", "find", "headers_launcher", "helper_command", "hook_command",
           "launcher_command", "launcher_text", "mode_launcher", "powershell_command", "quote", "rule_path", "runnable",
           "system_path", "write_launcher"]

HOOK_CLIENTS = ("claude-code", "codex")
_PLAIN = re.compile(r"^[A-Za-z0-9_.:/\\+=@%-]+$")


def quote(word) -> str:
    return shlex.quote(str(word))


def command(parts) -> str:
    return shlex.join(map(str, parts))


def hook_command(client, parts) -> str:
    if client not in HOOK_QUOTING:
        raise ValueError("This layer has no quoting for the client " + repr(client))
    return (powershell_command if HOOK_QUOTING[client] == "powershell" else command)(parts)


def helper_command(path) -> str:
    return quote(path)


def powershell_command(parts) -> str:
    words = [word if _PLAIN.match(word) else "'" + word.replace("'", "''") + "'" for word in map(str, parts)]
    # PowerShell reads a quoted first word as a string unless its call operator stands before it.
    return ("& " if words and words[0].startswith("'") else "") + " ".join(words)
