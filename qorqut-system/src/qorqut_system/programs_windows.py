"""Launchers for our programs on Windows, the folders this system keeps its own programs in, and the command a client
is given instead of a launcher file.

A first version, not shipped and not hardened. The launcher file keeps the same name and the same ``#!/bin/sh`` text as
on Linux and macOS, because the package ships Git Bash and a Claude Code session there runs with the PowerShell tool
turned off, so its agent types the same line (measured in the Windows trial). No ``.cmd`` file is written anywhere.

Not verified: the launcher with Codex, whose agent's shell was never measured on Windows, and with Claude Code's
PowerShell tool turned on, where a command that starts with a quoted path is a syntax error.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import shlex

from . import private_files

SHELL = "/bin/sh"
# The shell each client runs a hook through on this system: Claude Code through the Git Bash it is given, Codex through
# Windows PowerShell (measured in the Windows trial).
HOOK_QUOTING = {"claude-code": "posix", "codex": "powershell"}


def rule_path(path) -> str:
    """A path spelled for an absolute Claude Code permission rule on this system.

    Claude Code normalizes a path to POSIX form before it matches a rule, and reads a single leading ``/`` as relative to
    the settings file: ``C:\\Users\\alice`` is ``//c/Users/alice`` there, so an absolute rule starts with ``//`` and a
    lower-case drive letter. A path with no drive letter (a UNC share) has no spelling the page describes, so it is
    refused rather than guessed."""
    drive, rest = os.path.splitdrive(str(path))
    if not drive or len(drive) != 2 or drive[1] != ":":
        raise ValueError("a permission rule needs a path on a drive: " + str(path))
    return "//" + drive[0].lower() + rest.replace("\\", "/")


def launcher_text(parts, *, forward_arguments=False, header="", quoted=False) -> str:
    """The generated launcher: an ``exec`` of one command, optionally passing the arguments it is called with on.

    The same text as on Linux and macOS: Git Bash runs it, and a program path inside it may hold a space or non-ASCII
    characters, which a ``.cmd`` file cannot."""
    words = " ".join(str(part) for part in parts) if quoted else shlex.join([str(part) for part in parts])
    return "#!/bin/sh\n" + header + "exec " + words + (' "$@"' if forward_arguments else "") + "\n"


def mode_launcher(commands, *, header="") -> str:
    """A launcher that runs one of several commands, chosen by its single argument (today's Codex hook).

    The same text as on Linux and macOS, for the Git Bash the package ships. A mode the launcher does not know ends it
    with exit code 64, as does a call without exactly one argument."""
    text = "#!/bin/sh\n" + header + '[ "$#" -eq 1 ] || exit 64\ncase "$1" in\n'
    text += "".join("  %s) exec %s ;;\n" % (mode, shlex.join([str(part) for part in parts]))
                         for mode, parts in commands.items())
    return text + "  *) exit 64 ;;\nesac\n"


def headers_launcher() -> str:
    """The owner-session MCP authorization header helper: today's ``sh`` script reading ``credential`` beside itself.

    The same text as on Linux and macOS, for the Git Bash the package ships. Not tried on Windows."""
    return ("#!/bin/sh\n"
            "# Prints the Qorqut owner-session MCP authorization header for this root.\n"
            "set -e\n"
            "printf '{\"Authorization\":\"Bearer %s\"}' \"$(tr -d '[:space:]' < \"$(dirname \"$0\")/credential\")\"\n")


def _is_current(path, text) -> bool:
    """Whether ``path`` already holds this launcher's text and this user may run it."""
    try:
        with open(path) as current:
            return current.read() == text and os.access(path, os.X_OK)
    except OSError:
        return False


def write_launcher(path, parts, *, mode=None, forward_arguments=False, header="", quoted=False,
                   keep_unchanged=False) -> None:
    """Write a launcher beside its name through a private file, then give it the name.

    Windows has no permission bits to set, so ``mode`` is accepted and unused: the file is written through the layer's
    exclusive create, which gives it an access list that admits this user only. The folder is not required to be
    private, only to be one this user may write in, which is the condition the Unix half meets when it creates the same
    file. ``keep_unchanged`` leaves a launcher that already holds this text as it is."""
    path = Path(path)
    text = launcher_text(parts, forward_arguments=forward_arguments, header=header, quoted=quoted)
    if keep_unchanged and _is_current(path, text):
        return
    temporary = path.with_name(path.name + "." + str(os.getpid()) + ".tmp")
    private_files.create_entry(path.parent, temporary.name, text.encode("utf-8"))
    try:
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def launcher_command(launcher) -> list:
    """The command that runs a generated launcher file: the shell the package ships, with the launcher's path.

    Not verified: a Codex hook runs through Windows PowerShell, where this form is not known to work."""
    return [SHELL, str(launcher)]


def client_command(program, arguments=(), *, launcher=None) -> list:
    """The command a client is given for one of our programs: the program and its arguments, with no shell at all.

    ``launcher`` is accepted and unused: a client on Windows is registered with the package's own Python and a module, so
    no launcher file stands between the client and the program."""
    return [str(program), *[str(argument) for argument in arguments]]

# The machine's own environment key: the values an installer writes, which only an administrator may change.
_SESSION_MANAGER = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
_VARIABLE = re.compile(r"%([^%]+)%")


def system_path() -> str:
    """The folders this system keeps its own programs in, without this process's PATH.

    The system folder and the Windows folder come from Windows itself (``GetSystemDirectoryW``,
    ``GetSystemWindowsDirectoryW``), not from ``%SystemRoot%`` in this process's environment, which a user can set. The
    machine's ``Path`` follows: the value an installer writes under ``HKLM`` and only an administrator may change, and
    an entry of the expandable kind is expanded with that key's own values and the Windows folder, never with this
    process's environment. An entry that is not an absolute path is dropped: a relative one is the current folder in
    disguise, and this rule never looks there."""
    folders = [_system_folder(), _windows_folder()]
    folders += [entry for entry in _machine_path().split(os.pathsep) if _absolute(entry)]
    return os.pathsep.join(dict.fromkeys(folders))


def find(name):
    """A program of that name in those folders, as a Windows program file, or None.

    Only ``<folder>\\<name>.exe`` is accepted, in the order of ``system_path()``: a ``.bat`` or ``.cmd`` starts through
    ``cmd.exe`` and its own argument rules, which is not the program the caller asked for, and the current folder is
    never searched, where these systems would look first."""
    for folder in system_path().split(os.pathsep):
        path = Path(folder) / _program_file(name)
        if path.is_file():
            return str(path)
    return None


def runnable(path):
    """Whether Windows would run the file: a file whose name ends in ``.exe``, the ending ``find`` looks for.

    Windows keeps no execute bit: ``os.access`` answers whether a file is there, not whether it is a program."""
    try:
        return str(path).lower().endswith(".exe") and os.path.isfile(path)
    except (OSError, ValueError):
        return False


def _program_file(name) -> str:
    """The file name Windows gives a program of that name."""
    name = str(name)
    return name if name.lower().endswith(".exe") else name + ".exe"


def _absolute(entry) -> bool:
    """Whether an entry names a place of its own: a drive or share, and a root."""
    entry = str(entry)
    return bool(os.path.splitdrive(entry)[0]) and os.path.isabs(entry)


def _system_folder() -> str:
    """``System32``, as Windows names it rather than this process's environment."""
    return _own_folder("GetSystemDirectoryW")


def _windows_folder() -> str:
    """The Windows folder, as Windows names it rather than this process's environment."""
    return _own_folder("GetSystemWindowsDirectoryW")


def _own_folder(call) -> str:
    """One folder Windows reports about itself, in the buffer it asks for."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    function = getattr(kernel32, call)
    function.argtypes = (wintypes.LPWSTR, wintypes.UINT)
    function.restype = wintypes.UINT
    size = function(None, 0)
    if not size:
        raise OSError(ctypes.get_last_error(), "The system cannot name its own program folder")
    buffer = ctypes.create_unicode_buffer(size)
    if not function(buffer, size):
        raise OSError(ctypes.get_last_error(), "The system cannot name its own program folder")
    return buffer.value


def _machine_path() -> str:
    """The machine's own ``Path``: the registry's value, not this process's PATH.

    A machine that records no ``Path``, or no environment key at all, has no machine entries: the two folders above are
    still the system's own, and the caller is told the same thing either way."""
    import winreg
    try:
        value, kind = _registry("Path")
    except FileNotFoundError:
        return ""
    return _expanded(value) if kind == winreg.REG_EXPAND_SZ else value


def _expanded(value: str) -> str:
    """An expandable value, expanded with what the machine records and nothing of this process."""
    windows = _windows_folder()

    def replace(match):
        name = match.group(1)
        if name.lower() in ("systemroot", "windir"):
            return windows
        try:
            found, _kind = _registry(name)
        except OSError:
            return match.group(0)
        return found
    return _VARIABLE.sub(replace, value)


def _registry(name):
    """One value of the machine's environment key: what the machine records, not this process's environment."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _SESSION_MANAGER, 0,
                        winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        value, kind = winreg.QueryValueEx(key, name)
    return str(value), kind
