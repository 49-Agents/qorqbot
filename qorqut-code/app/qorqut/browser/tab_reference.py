import json
from contextlib import contextmanager

from qorqut.bootstrap import browser
from qorqut.bootstrap.client import path_has_symlink
from qorqut.native_chat import references
from qorqut_operations.contracts import DomainError
from qorqut_system import locks

from . import idle_tabs, live

COMMAND = "tab-reference"
OWN = "configured:"  # and an agent's ID: the ``instance`` of that agent's tabs in the Shared browser
SHOW = ("Ordubashy files a browser-action Signoff with this reference (signoffs_input_create, form kind browser_action, tab set "
        "to its id), so the tab lands on the owner's attention queue; any other agent gives the reference to Ordubashy. "
        "title and url say which page it is: check that they match what you tell the owner.")
SHOW_FIELD = SHOW.replace("this reference", "reference")
NO_TAB = "You have no tab open. Open the page first, then run tab-reference again."
NOT_AN_AGENT_BROWSER = "This browser is not the agents' browser, so its tabs cannot be named. Show the owner a browser reference instead."
NOT_LOCAL = "tab-reference works only in a browser on this computer."


def reference(agent_id, tab_id):
    identity = f"{agent_id}:{tab_id}"
    return {"type": references.TYPE_TAB, "id": identity} if agent_id and references.TAB.fullmatch(identity) else None


def describe(port, tab_id):
    try:
        return next(({"title": tab["title"], "url": tab["url"]} for tab in live.tabs(port) if tab["id"] == tab_id), {})
    except Exception:
        return {}


def browser_agent(instance):
    return instance[len(OWN):] if isinstance(instance, str) and instance.startswith(OWN) else None


def current(port, session):
    # Not asked of agent-browser, which would open a stray tab for a session without one.
    bound = idle_tabs.note_use(session)
    try:
        open_tabs = [tab["id"] for tab in live.tabs(port)]
    except DomainError:
        raise browser.BrowserError("The browser did not answer. Nothing was done.") from None
    return bound if bound in open_tabs else None


def stands_alone(command, name, works):
    if not command or command[0] != name:
        return False
    if len(command) > 1:
        raise DomainError("validation_error", f"{name} takes no arguments; it {works} your current tab")
    return True


def is_command(command):
    return stands_alone(command, COMMAND, "names")


@contextmanager
def command_session(workspace, endpoint, instance):
    """Holds the session's command lock, as ``agent-browser`` commands do; yields its name and work folder."""
    session = browser.session_name(workspace, endpoint, instance)
    directory = workspace / "work/browser" / session
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path_has_symlink(directory):
        raise browser.BrowserError("Browser work directory crosses a symbolic link.")
    with (directory / "command.lock").open("a") as lock:
        try:
            locks.acquire(lock, wait=False)
        except BlockingIOError:
            raise browser.BrowserError("Another browser command is running in this workspace; wait for it to finish.") from None
        try:
            yield session, directory
        finally:
            locks.release(lock)


def runner():
    """Called and answering as ``bootstrap.browser.run``, like the runners of captcha and download."""
    def run(workspace, _command, *, target, instance="", capture=True, pinned=False):
        def refused(reason):
            return 1, json.dumps({"reason": reason}) + "\n", ""

        endpoint, _executable = target
        owner, port = browser_agent(instance), idle_tabs._port(endpoint)
        if owner is None:
            return refused(NOT_AN_AGENT_BROWSER)
        if port is None:
            return refused(NOT_LOCAL)
        found = current(port, browser.session_name(workspace, endpoint, instance))
        named = reference(owner, found) if found else None
        if named is None:
            return refused(NO_TAB)
        return 0, json.dumps({"reference": named, **describe(port, found), "next": SHOW}) + "\n", ""
    return run
