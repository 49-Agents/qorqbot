from __future__ import annotations

import re
import subprocess

from qorqut_operations.contracts import DomainError
from qorqut_system import platform

from .messages import NOT_MAC

# Chat and text are osascript arguments, never part of the script.
OSASCRIPT = "/usr/bin/osascript"
TIMEOUT = 45  # seconds, a little over the script's own limit


def _script(arguments, command):
    return (f"on run {arguments}\n\twith timeout of 30 seconds\n\t\ttell application \"Messages\" to {command}\n"
            "\tend timeout\nend run")


SEND = _script("{chatId, messageText}", "send messageText to chat id chatId")
CHECK = _script("{}", "count accounts")  # reads nothing of the owner's; makes macOS ask for the permission
NEEDS_AUTOMATION = ("macOS does not let Qorqbot use the Messages app. On the Mac, open System Settings > Privacy & Security > "
                    "Automation, find Qorqbot (or Terminal, if Qorqbot was started there) and switch on Messages under it.")
NOT_ANSWERED = ("Messages did not answer. If the Mac asks whether Qorqbot may control Messages, allow it; check that Messages "
                "opens and is signed in, and try again.")
# AppleScript error numbers that prove the message never reached Messages.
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
    code = _run(CHECK)
    if code != 0:
        raise DomainError(*REFUSED.get(code, ("operation_unavailable", NOT_ANSWERED)))


def send(chat_guid, text) -> bool:
    """False when the outcome is unknown."""
    code = _run(SEND, chat_guid, text)
    if code in REFUSED:
        problem, message = REFUSED[code]
        raise DomainError(problem, message + " Nothing was sent.")
    return code == 0
