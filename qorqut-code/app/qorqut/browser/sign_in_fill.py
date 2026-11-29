"""The ``sign-in-list`` and ``sign-in-fill`` browser commands: an agent signs in with a sign-in the owner saved in Settings
(``qorqut.saved_sign_ins``) without the password ever reaching the agent.

``sign-in-list`` answers the saved sites and usernames, never a password. ``sign-in-fill <ref> username|password
[username]`` puts the saved username or password into the field ``ref`` of the caller's tab:

1. ``focus <ref>`` runs as an ordinary ``agent-browser`` command; it carries no secret.
2. The service connects to that same tab over DevTools (the tab the session is bound to, read where ``captcha`` and
   ``tab-reference`` read it), makes an isolated world in the tab's page (its own JavaScript globals over the same
   document, so nothing the page's scripts changed in its own globals applies), and looks at the page's address and the
   focused field to choose the saved sign-in.
3. One function runs in that world, in one JavaScript task: it checks the address again (https, and the host is the saved
   site or a subdomain of it, the rule of ``saved_sign_ins.matches``) and the focused field (an enabled, writable input; a
   password only into a password field, a username only into a text, email or telephone field), selects the field's text,
   types the value with ``document.execCommand('insertText')``, which reaches the page as typing does, and answers only
   the field's new length or a refusal code. Nothing can navigate between the check and the typing: a navigation that
   came earlier removes the world, and the call then fails without typing anything. The value is one of the call's
   arguments, never part of its source. It travels only on that loopback DevTools socket: never on a command line, in a
   file, on standard output or error, in a log line or in the reply. The reply says which field was filled for which
   site; a refusal says why.

Like ``captcha`` these are commands the server runs itself, so authorization, the handle, the browser's use lock and the
reply are those of ``click``. Each goes in a call of its own (``command``), never in ``commands``.

Reading a filled field back is not possible: ``BrowserAccess.worker`` replaces every saved password in whatever an agent's
browser call returns (``get value``, ``eval``, ``read``, standard error, a batch, an artifact's text) with
``saved_sign_ins.HIDDEN``. What that matching does not catch is a page script that changes the value before returning it
(reverses or encodes it); the instructions tell agents that a password field cannot be read back.
"""

from __future__ import annotations

import fcntl
import json
import logging
import re

from qorqut_operations.contracts import DomainError

from qorqut import saved_sign_ins

LIST, FILL = "sign-in-list", "sign-in-fill"
COMMANDS = (LIST, FILL)
FIELDS = ("username", "password")
_REF = re.compile(r"@?e[0-9]{1,6}")
CALL_LIMIT = 10
USAGE = ("sign-in-fill takes a field ref from observe or snapshot, then username or password, then optionally the saved "
         "username to use when the site has several: sign-in-fill e12 password, or sign-in-fill e12 password ada@example.com.")

NOT_LOCAL = "sign-in-fill works only in a browser on this computer."
NO_TAB = "You have no tab open. Open the site's sign-in page first, then run sign-in-fill again."
NOT_HTTPS = "The page is not https, so no saved sign-in is filled into it. Open the site's https sign-in page."
NONE_SAVED = ("No sign-in is saved for this site. Ask the owner to sign in (Ordubashy: website_sign_in), or to save one in "
              "Settings > Saved sign-ins.")
NOT_THIS_USERNAME = "No sign-in with that username is saved for this site. Run sign-in-list to see the saved usernames."
SEVERAL = "Several sign-ins are saved for this site. Run sign-in-fill again with the username to use as its last word: "
WRONG_FIELD = {
    "password": "The field is not a password field, so the password was not put into it. Observe the page and give the ref "
                "of the password field.",
    "username": "The field is not a username or email field, so the username was not put into it. Observe the page and give "
                "the ref of the username or email field.",
}
IN_FRAME = ("The field is inside a frame. sign-in-fill fills fields of the page itself only; ask the owner to sign in "
            "instead (tab-reference).")
NOT_FOCUSED = "The field could not be focused, so nothing was filled. Observe the page again and use a fresh ref."
DISABLED = "The field is read-only or disabled, so nothing was filled."
NOT_TAKEN = ("The field did not take the whole value (it may limit its length), so it may hold part of it. Clear it, and ask "
             "the owner to sign in instead.")
LOST = "The tab stopped answering while the field was filled. Look at the page before trying again."
MOVED = ("The page changed before the field was filled (another address or another focused field), so nothing was filled. "
         "Observe the page again and run sign-in-fill again with a fresh ref.")
UNREADABLE = "The saved sign-ins cannot be read. Ask the owner to check Settings > Saved sign-ins."

LIST_NEXT = ("To sign in to one of these sites, observe its sign-in page and run sign-in-fill <ref> username, then "
             "sign-in-fill <ref> password (each alone, as command), then click its sign-in button. You never see the password.")
FILL_NEXT = {
    "username": "Continue the sign-in: fill the password with sign-in-fill <ref> password when the page asks for it.",
    "password": "Click the page's sign-in button, then check that the account is signed in. The password field cannot be "
                "read back: anything you read shows " + saved_sign_ins.HIDDEN + " in place of the password.",
}

# The isolated world both functions run in, named so it can be told apart in DevTools.
WORLD = "qorqbot-sign-in"
# What the page is asked about its focused field, to choose the saved sign-in. It reads nothing typed into the field.
_FOCUSED = """function () {
  const field = document.activeElement;
  const kind = field && field.tagName === 'INPUT' ? (field.getAttribute('type') || 'text').toLowerCase() : '';
  return {url: location.href, tag: field ? field.tagName : '', kind,
          blocked: !!(field && (field.disabled || field.readOnly))};
}"""
# The check and the typing in one task. ``site`` is the saved site, ``field`` username or password, ``value`` the secret;
# all three are arguments of the call. It answers {ok, length} or {refused: address|focus|frame|field|blocked}, never the
# value. The address rule is ``saved_sign_ins.matches``: https, and the host (lowercase, without a trailing dot) is the
# site or ends with "." and the site.
_FILL = """function (site, field, value) {
  const host = location.hostname.toLowerCase().replace(/\\.+$/, '');
  if (location.protocol !== 'https:' || !host || !(host === site || host.endsWith('.' + site))) return {refused: 'address'};
  const element = document.activeElement;
  if (!element || element === document.body) return {refused: 'focus'};
  if (element.tagName === 'IFRAME') return {refused: 'frame'};
  if (element.tagName !== 'INPUT') return {refused: 'field'};
  const kind = (element.getAttribute('type') || 'text').toLowerCase();
  const kinds = field === 'password' ? ['password'] : ['text', 'email', 'tel'];
  if (!kinds.includes(kind)) return {refused: 'field'};
  if (element.disabled || element.readOnly) return {refused: 'blocked'};
  if (typeof element.select === 'function') element.select();
  document.execCommand('insertText', false, value);
  return {ok: true, length: typeof element.value === 'string' ? element.value.length : -1};
}"""
_KINDS = {"password": {"password"}, "username": {"text", "email", "tel"}}

# The DevTools socket's own logger stays silent: at debug level a socket library logs every frame it sends.
_quiet = logging.getLogger(__name__ + ".socket")
_quiet.propagate = False
_quiet.disabled = True


def is_command(command):
    """Whether a ``browser_turn`` command is one of these; a malformed one is refused here, before anything runs."""
    if not command or command[0] not in COMMANDS:
        return False
    if command[0] == LIST:
        if len(command) > 1:
            raise DomainError("validation_error", "sign-in-list takes no arguments.")
        return True
    if not 3 <= len(command) <= 4 or not _REF.fullmatch(command[1]) or command[2] not in FIELDS:
        raise DomainError("validation_error", USAGE)
    if len(command) == 4 and not 0 < len(command[3].strip()) <= saved_sign_ins.USERNAME_LIMIT:
        raise DomainError("validation_error", USAGE)
    return True


def _reply(code, **fields):
    return code, json.dumps(fields) + "\n", ""


def _refused(reason, **fields):
    return _reply(1, reason=reason, **fields)


class _Tab:
    """One DevTools connection to a tab. An error names the method only, never what was sent."""

    def __init__(self, socket):
        self._socket, self._calls = socket, 0

    def call(self, method, params=None):
        self._calls += 1
        number = self._calls
        try:
            self._socket.send(json.dumps({"id": number, "method": method, "params": params or {}}))
            while True:
                reply = json.loads(self._socket.recv(timeout=CALL_LIMIT))
                if reply.get("id") == number:
                    break
        except Exception:
            raise ConnectionError(method) from None
        if "error" in reply:
            raise ConnectionError(method)
        return reply.get("result") or {}

    def world(self):
        """A new isolated world in the tab's main frame: its execution context id."""
        frame = ((self.call("Page.getFrameTree").get("frameTree") or {}).get("frame") or {}).get("id")
        if not isinstance(frame, str):
            raise ConnectionError("Page.getFrameTree")
        context = self.call("Page.createIsolatedWorld", {"frameId": frame, "worldName": WORLD}).get("executionContextId")
        if not isinstance(context, int):
            raise ConnectionError("Page.createIsolatedWorld")
        return context

    def call_function(self, context, declaration, *arguments):
        """Run ``declaration`` in the world ``context`` with ``arguments`` passed as values, never written into its source.
        A world whose document has gone (the page navigated) fails here, before the function runs."""
        result = self.call("Runtime.callFunctionOn", {"functionDeclaration": declaration, "executionContextId": context,
                                                      "arguments": [{"value": item} for item in arguments],
                                                      "returnByValue": True})
        if result.get("exceptionDetails"):
            raise ConnectionError("Runtime.callFunctionOn")
        return (result.get("result") or {}).get("value")


def _connect(port, tab):
    from websockets.sync.client import connect
    return connect(f"ws://127.0.0.1:{port}/devtools/page/{tab}", proxy=None, max_size=None, open_timeout=5,
                   close_timeout=2, logger=_quiet)


def fill_tab(tab, store, field, username):
    """Fill ``field`` of the focused element of ``tab`` (a ``_Tab``) from ``store``; ``(exit code, reply fields)``."""
    context = tab.world()
    focused = tab.call_function(context, _FOCUSED)
    if not isinstance(focused, dict) or not isinstance(focused.get("url"), str):
        return 1, {"reason": NOT_FOCUSED}
    if saved_sign_ins._host_of(focused["url"]) is None:
        return 1, {"reason": NOT_HTTPS}
    try:
        entry, candidates = store.for_page(focused["url"], username)
    except DomainError:
        return 1, {"reason": UNREADABLE}
    if entry is None:
        if not candidates:
            return 1, {"reason": NONE_SAVED}
        if username is not None and not any(item["username"].casefold() == username.strip().casefold() for item in candidates):
            return 1, {"reason": NOT_THIS_USERNAME}
        return 1, {"reason": SEVERAL + ", ".join(sorted({item["username"] for item in candidates})) + "."}
    if focused.get("tag") == "IFRAME":
        return 1, {"reason": IN_FRAME}
    if focused.get("tag") != "INPUT" or focused.get("kind") not in _KINDS[field]:
        return 1, {"reason": WRONG_FIELD[field]}
    if focused.get("blocked"):
        return 1, {"reason": DISABLED}
    value = entry[field]
    outcome = tab.call_function(context, _FILL, entry["site"], field, value)
    if not isinstance(outcome, dict):
        return 1, {"reason": LOST}
    refused = outcome.get("refused")
    if refused is not None:
        return 1, {"reason": {"address": MOVED, "focus": MOVED, "field": MOVED, "frame": IN_FRAME,
                              "blocked": DISABLED}.get(refused, MOVED)}
    # The page counts UTF-16 units (an emoji is two), Python code points.
    if outcome.get("ok") is not True or outcome.get("length") != len(value.encode("utf-16-le")) // 2:
        return 1, {"reason": NOT_TAKEN, "site": entry["site"]}
    return 0, {"filled": field, "site": entry["site"], "username": entry["username"], "next": FILL_NEXT[field]}


def _list(runtime):
    try:
        entries, _unreadable = saved_sign_ins.Store(runtime.paths.instance_root).entries()
    except DomainError:
        return _refused(UNREADABLE)
    return _reply(0, sign_ins=[{"site": entry["site"], "username": entry["username"]} for entry in entries],
                  next=LIST_NEXT if entries else NONE_SAVED)


def runner(runtime, *, connect=None):
    """What runs the commands in place of ``bootstrap.browser.run``: the same arguments in, the same
    ``(exit code, stdout, stderr)`` out."""
    def run(workspace, command, *, target, instance="", capture=True, pinned=False):
        if command[0] == LIST:
            return _list(runtime)
        from qorqut.bootstrap import browser
        from qorqut.bootstrap.client import path_has_symlink
        from . import idle_tabs
        endpoint, _executable = target
        port = idle_tabs._port(endpoint)
        if port is None:
            return _refused(NOT_LOCAL)
        ref, field = command[1], command[2]
        username = command[3] if len(command) == 4 else None
        code, _stdout, errors = browser.run(workspace, ["focus", ref], target=target, instance=instance, capture=True,
                                            pinned=pinned)
        if code:
            return 1, json.dumps({"reason": NOT_FOCUSED}) + "\n", errors
        session = browser.session_name(workspace, endpoint, instance)
        directory = workspace / "work/browser" / session
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path_has_symlink(directory):
            raise browser.BrowserError("Browser work directory crosses a symbolic link.")
        with (directory / "command.lock").open("a") as lock:
            try:
                # The session's own command lock, as captcha takes it: no click or navigation of the same session runs
                # between the look at the field and the typing.
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise browser.BrowserError("Another browser command is running in this workspace; wait for it to finish.") from None
            bound = idle_tabs.note_use(session)
            if bound is None:
                return _refused(NO_TAB)
            try:
                socket = (connect or _connect)(port, bound)
            except Exception:
                raise browser.BrowserError("The tab could not be reached. Nothing was filled.") from None
            try:
                code, fields = fill_tab(_Tab(socket), saved_sign_ins.Store(runtime.paths.instance_root), field, username)
            except ConnectionError:
                code, fields = 1, {"reason": LOST}
            finally:
                try:
                    socket.close()
                except Exception:
                    pass
        return _reply(code, **fields)
    return run
