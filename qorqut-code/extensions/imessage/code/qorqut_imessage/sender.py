"""Hands one approved message to the Messages app through AppleScript.

The script is fixed. The conversation and the text are arguments of the ``osascript`` program and are never put into the
script, so nothing in a message can be read as a command. ``osascript`` only says that Messages took the message; whether
it went out is read back from the database (``program.py``)."""

from __future__ import annotations

import re
import subprocess

from qorqut_operations.contracts import DomainError
from qorqut_system import platform

from .messages import NOT_MAC

OSASCRIPT = "/usr/bin/osascript"
TIMEOUT = 45           # a little more than the script's own limit
_SCRIPT = """on run {arguments}
	with timeout of 30 seconds
		tell application "Messages" to {command}
	end timeout
end run"""
SEND = _SCRIPT.format(arguments="{chatId, messageText}", command="send messageText to chat id chatId")
# Reads nothing of the owner's; running it makes macOS ask for the permission.
CHECK = _SCRIPT.format(arguments="{}", command="count accounts")
NEEDS_AUTOMATION = ("macOS does not let Qorqbot use the Messages app. On the Mac, open System Settings > Privacy & Security > "
                    "Automation, find Qorqbot (or Terminal, if Qorqbot was started there) and switch on Messages under it.")
NOT_ANSWERED = ("Messages did not answer. If the Mac asks whether Qorqbot may control Messages, allow it; check that Messages "
                "opens and is signed in, and try again.")
# AppleScript's own error numbers that prove the message never reached Messages. Any other failure proves nothing.
REFUSED = {-1743: ("operation_unavailable", NEEDS_AUTOMATION),
           -1728: ("not_found", "Messages no longer has this conversation."),
           -600: ("operation_unavailable", "The Messages app could not be opened.")}


def _run(script, *arguments):
    """The script's error number: 0 when it ran, None when nothing is known."""
    if platform.family() != "mac":
        raise DomainError("operation_unavailable", NOT_MAC)
    try:
        done = subprocess.run([OSASCRIPT, "-e", script, *arguments], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=TIMEOUT)
    except FileNotFoundError:
        raise DomainError("operation_unavailable", "This Mac has no osascript program.") from None
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode == 0:
        return 0
    number = re.search(rb"\((-?\d+)\)\s*$", done.stderr)
    return int(number[1]) if number else None


def check() -> None:
    """Raise the reason why Messages cannot be used, if there is one. The first time, macOS asks the owner."""
    code = _run(CHECK)
    if code != 0:
        raise DomainError(*REFUSED.get(code, ("operation_unavailable", NOT_ANSWERED)))


def send(chat_guid, text) -> bool:
    """Send once. False when the outcome is unknown; a refusal that proves nothing was sent is raised and says so."""
    code = _run(SEND, chat_guid, text)
    if code in REFUSED:
        problem, message = REFUSED[code]
        raise DomainError(problem, message + " Nothing was sent.")
    return code == 0
