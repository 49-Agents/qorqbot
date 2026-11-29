"""The owner takes over the Shared browser: while they do, agents may look at pages but not act on them.

Signing in, paying or fixing something by hand in the live view goes wrong when an agent clicks or navigates in the
same browser at the same moment. So the owner can take the browser over from the live view. While that holds, an agent
command that acts on a page (navigation, clicks, typing, tab changes, script) is refused before it starts, with the error
code ``owner_in_control``; commands that only read (``READ_ONLY``) still run, so an agent can see what the owner is doing.

The state is one small file in the Shared browser's state directory, so a restart of the service does not silently drop
it. It ends when the owner hands the browser back, or by itself ``EXPIRY`` seconds after the owner's last input in the
live view: a forgotten take-over must not stop the agents for good. Input renews it at most every ``RENEW_EVERY``
seconds, so a stream of pointer moves writes the file a few times a minute, not on every move.

Nothing here decides who may take over; the HTTP route admits the installation owner only.
"""

from __future__ import annotations

import json
import time

from qorqut_operations.contracts import DomainError, utc_now

FILE = "owner-control.json"
EXPIRY = 30 * 60
RENEW_EVERY = 30
CODE = "owner_in_control"
MESSAGE = ("The owner has taken over the browser and is using it by hand, so this command was not run. Do not retry it: "
           "wait until the owner hands the browser back, or ask the owner in chat. Commands that only read the page "
           "(tab-list, read, observe, snapshot, get, screenshot, console, find without an action) still work.")
# Commands that only read. ``find`` reads when its action is ``text`` (or it has none); with click, fill, check or hover it acts.
READ_ONLY = frozenset({"tab-list", "read", "observe", "snapshot", "get", "screenshot", "console", "tab-reference"})


def _path(paths):
    from .agent_browsers import SHARED_ID, agent_state
    return agent_state(paths, SHARED_ID) / FILE


def _read(paths):
    try:
        data = json.loads(_path(paths).read_bytes()[:4096])
    except (OSError, ValueError):
        return None
    if (not isinstance(data, dict) or data.get("owner_control") is not True
            or isinstance(data.get("last_input"), bool) or not isinstance(data.get("last_input"), (int, float))):
        return None
    return data


def _write(paths, data):
    from qorqut.bootstrap.client import write_json_private
    write_json_private(_path(paths), data)


def _public(data):
    return {"owner_control": True, "since": data.get("since"), "tab": data.get("tab"),
            "expires_in": max(0, int(data["last_input"] + EXPIRY - time.time()))}


def state(paths, now=None):
    """The take-over as ``{"owner_control": True, "since", "tab", "expires_in"}``, or None when the agents are free. An
    expired one is removed here."""
    data = _read(paths)
    if data is None:
        return None
    if (time.time() if now is None else now) - data["last_input"] >= EXPIRY:
        hand_back(paths)
        return None
    return _public(data)


def take(paths, tab=None, now=None):
    """Take the browser over. Taking it again keeps its start, renews it and names the new tab, if one is given."""
    now = time.time() if now is None else now
    data = _read(paths)
    if data is None or now - data["last_input"] >= EXPIRY:
        data = {"owner_control": True, "since": utc_now()}
    data["last_input"] = now
    if tab is not None:
        data["tab"] = tab
    _write(paths, data)
    return _public(data)


def hand_back(paths):
    """Give the browser back to the agents. Nothing to do when it was not taken over."""
    try:
        _path(paths).unlink()
    except FileNotFoundError:
        pass


def renew(paths, now=None):
    """The owner gave input in the live view: a take-over that holds starts its expiry afresh (written at most every
    ``RENEW_EVERY`` seconds). Without a take-over nothing is written."""
    now = time.time() if now is None else now
    data = _read(paths)
    if data is None or now - data["last_input"] >= EXPIRY or now - data["last_input"] < RENEW_EVERY:
        return
    data["last_input"] = now
    _write(paths, data)


def read_only(command):
    """Whether an agent's browser command (as the agent sends it) only reads. Anything that cannot be read as a command
    counts as acting."""
    from qorqut.bootstrap import agent_browser
    try:
        args = agent_browser.normalize_arguments(list(command))
    except (ValueError, TypeError):
        return False
    if not args:
        return False
    if args[0] in READ_ONLY:
        return True
    if args[0] != "find":
        return False
    try:
        translated = agent_browser._find(args[1:])
    except ValueError:
        return False
    return translated[(4 if translated[1] == "nth" else 3)] == "text"


def refuse_while_held(paths, message):
    """Refuse an agent's action on the Shared browser that is not a page command (``website_sign_in`` opening a tab or
    signing out) while the owner holds it; ``message`` says what was not done."""
    if state(paths) is not None:
        raise DomainError(CODE, message)


def refuse_unless_free(paths, commands):
    """Refuse ``commands`` (each a list of strings) before any runs when the owner holds the browser and one of them acts."""
    if all(read_only(command) for command in commands) or state(paths) is None:
        return
    raise DomainError(CODE, MESSAGE)
