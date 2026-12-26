import json, logging, os, re, time
from collections import namedtuple
from contextlib import suppress
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from qorqut.bootstrap import browser
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import private_files

from . import captcha_solver, idle_tabs, tab_reference
from .control import CALL_LIMIT, connect_tab as _connect, request
from .idle_tabs import _port

logger = logging.getLogger(__name__)

COMMAND = "captcha"
DEADLINE = 150  # seconds for the whole command
CLICK_WAIT = 8  # seconds a clicked checkbox gets before the solver is asked
PAGE_WAIT = 25  # seconds Cloudflare's own page gets to let the browser through
POLL = 0.5
WORLD = "qorqutCaptcha"
LOG, LOG_LIMIT = "browser-captcha.jsonl", 1024 * 1024

ASK_OWNER = "Ask the owner."
NOT_FOUND = "No captcha was recognised on your tab. If the page still asks for one, ask the owner."
SOLVED_BY_TOKEN = "Continue now: the answer stops working after about two minutes."
LOOK_AGAIN = "Look at the page, and run captcha again if it still shows one."

Frame = namedtuple("Frame", "id parent url session")
Widget = namedtuple("Widget", "kind sitekey invisible enterprise")
Found = namedtuple("Found", "kind frame sitekey invisible enterprise clickable")


class CdpError(Exception):
    """Chrome refused a DevTools call, or the tab stopped answering."""


def widget(url):
    # Told by path, since sites may proxy the vendors' hosts.
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    query, fragment = ({name: values[0] for name, values in parse_qs(text).items()} for text in (parts.query, parts.fragment))
    anchor = re.search(r"/recaptcha/(api2|enterprise)/anchor$", parts.path)
    if anchor:
        return Widget("recaptcha", query.get("k"), query.get("size") == "invisible", anchor[1] == "enterprise")
    if parts.path.endswith("/hcaptcha.html") and fragment.get("frame") == "checkbox":
        return Widget("hcaptcha", fragment.get("sitekey"), fragment.get("size") == "invisible", False)
    if "/cdn-cgi/challenge-platform/" in parts.path and "/turnstile/" in parts.path:
        sitekey = re.search(r"/([0-3]x[0-9A-Za-z_-]{8,})(?:/|$)", parts.path)
        return Widget("turnstile", sitekey and sitekey[1], False, False)
    return None


def have(reply, *path):
    for name in path:
        reply = reply.get(name) if isinstance(reply, dict) else None
    if reply is None:
        raise CdpError("Chrome's answer lacks " + ".".join(path))
    return reply


class Tab:
    def __init__(self, socket, source, *, clock=time.monotonic):
        self.socket, self.clock, self.calls = socket, clock, 0
        self.run = "function(name, ...rest) { return (" + source + ")[name].apply(this, rest); }"
        self.roots, self.followed = {}, set()  # session of another site's frame -> its ID

    def call(self, method, params=None, session=None):
        self.calls += 1
        deadline = self.clock() + CALL_LIMIT
        try:
            self.socket.send(request(self.calls, method, params, session))
            while True:
                left = deadline - self.clock()
                if left <= 0:
                    raise TimeoutError()
                reply = json.loads(self.socket.recv(timeout=left))
                if reply.get("id") == self.calls:
                    break
                self.event(reply)
        except Exception as error:
            raise CdpError(f"{method}: {type(error).__name__}") from None
        if "error" in reply:
            raise CdpError(f"{method}: {(reply['error'] or {}).get('message')}")
        return reply.get("result") or {}

    def event(self, message):
        params = message.get("params") or {}
        if message.get("method") == "Target.attachedToTarget":
            self.roots[params.get("sessionId")] = (params.get("targetInfo") or {}).get("targetId")
        elif message.get("method") == "Target.detachedFromTarget":
            self.roots.pop(params.get("sessionId"), None)

    def frames(self):
        found, pending, visited = {}, [None], set()
        while pending:
            session = pending.pop()
            visited.add(session)
            try:
                if session not in self.followed:
                    self.call("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True,
                                                       "filter": [{"type": "iframe"}]}, session)
                    self.followed.add(session)
                trees = [self.call("Page.getFrameTree", {}, session).get("frameTree")]
            except CdpError:
                if session is None:
                    raise
                self.roots.pop(session, None)
                continue
            while trees:
                tree = trees.pop() or {}
                frame = tree.get("frame") or {}
                if isinstance(frame.get("id"), str):
                    found[frame["id"]] = Frame(frame["id"], frame.get("parentId"),
                                               str(frame.get("url") or "") + str(frame.get("urlFragment") or ""), session)
                trees.extend(tree.get("childFrames") or [])
            pending.extend(known for known in self.roots if known not in visited and known not in pending)
        return found

    def owner(self, frame, frames):
        if frame.parent not in frames:
            raise CdpError("the frame has no parent")
        session = frames[frame.parent].session
        return have(self.call("DOM.getFrameOwner", {"frameId": frame.id}, session), "backendNodeId"), session

    def box(self, frame, frames):
        """``(x, y, width, height)`` in the tab, or None when the frame is not drawn."""
        node, session = self.owner(frame, frames)
        try:
            quad = have(self.call("DOM.getBoxModel", {"backendNodeId": node}, session), "model", "content")
        except CdpError:
            return None
        root = frames.get(self.roots.get(session)) if session is not None else None
        x, y = (root and self.box(root, frames) or (0, 0))[:2]
        return x + quad[0], y + quad[1], quad[4] - quad[0], quad[5] - quad[1]

    def show(self, frame, frames):
        node, session = self.owner(frame, frames)
        self.call("DOM.scrollIntoViewIfNeeded", {"backendNodeId": node}, session)

    def click(self, x, y):
        for kind, button, held, count in (("mouseMoved", "none", 0, 0), ("mousePressed", "left", 1, 1), ("mouseReleased", "left", 0, 1)):
            self.call("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "buttons": held, "clickCount": count,
                                                   "button": button})

    def evaluate(self, where, session, name, arguments):
        reply = self.call("Runtime.callFunctionOn", {**where, "functionDeclaration": self.run, "returnByValue": True,
                                                     "arguments": [{"value": value} for value in (name, *arguments)]}, session)
        if "exceptionDetails" in reply:
            raise CdpError(f"the page script {name} failed")  # its details can quote a token
        return (reply.get("result") or {}).get("value")

    def on_element(self, node, session, name, arguments):
        element = have(self.call("DOM.resolveNode", {"backendNodeId": node}, session), "object", "objectId")
        return self.evaluate({"objectId": element}, session, name, arguments)

    def world(self, frame):
        return have(self.call("Page.createIsolatedWorld", {"frameId": frame.id, "worldName": WORLD}, frame.session), "executionContextId")

    def inside(self, frame, name, *arguments):
        """Runs a ``captcha.js`` function in the frame's document, in a world of its own."""
        return self.evaluate({"executionContextId": self.world(frame)}, frame.session, name, arguments)

    def host(self, frame, frames, name, *arguments):
        return self.on_element(*self.owner(frame, frames), name, arguments)

    def page(self, frame, name, *arguments):
        root = have(self.call("Runtime.evaluate", {"expression": "document.documentElement", "contextId": self.world(frame)},
                               frame.session), "result", "objectId")
        node = have(self.call("DOM.describeNode", {"objectId": root}, frame.session), "node", "backendNodeId")
        return self.on_element(node, frame.session, name, arguments)


def outcome(captcha, **fields):
    return {"captcha": captcha, **{name: value for name, value in fields.items() if value is not None}}


def failed(code, reason, *, next=ASK_OWNER, **fields):
    return outcome("failed", code=code, reason=reason, next=next, **fields)


def top_frame(frames):
    return next((frame for frame in frames.values() if frame.parent is None and frame.session is None), None)


def address(url):
    # The solver gets no query or fragment: they can name a person or a session.
    return re.split("[?#]", url, maxsplit=1)[0]


def widgets(tab, frames):
    found = []
    for frame in frames.values():
        described = widget(frame.url)
        if described is None or frame.parent not in frames:
            continue
        try:
            box = tab.box(frame, frames)
        except CdpError:
            box = None
        found.append(Found(described.kind, frame, *described[1:],
                           clickable=not described.invisible and box is not None and min(box[2:]) >= 40))
    return sorted(found, key=lambda item: not item.clickable)


def pick(tab, frames, v3):
    # reCAPTCHA v3 last: many sites load it on every page and use it on few.
    for found in widgets(tab, frames):
        if not (found.kind == "recaptcha" and found.invisible and found.sitekey in v3):  # else it is v3's own frame
            return found
    return next((Found("recaptcha_v3", frame, sitekey, True, enterprise, False) for sitekey, (frame, enterprise) in v3.items()), None)


def _current(tab, found):
    """``(found, frames)`` as they are now, since pages draw a widget again in a new frame; None when it is gone."""
    frames = tab.frames()
    same = [frame for frame in frames.values() if frame.parent in frames and getattr(widget(frame.url), "kind", None) == found.kind]
    if not same:
        return None
    return found._replace(frame=next((frame for frame in same if frame.id == found.frame.id), same[0])), frames


def read_state(tab, found, frames, *, aim=False):
    """The page's ``state``; with ``aim`` it scrolls to the widget and adds the ``point`` to click."""
    state = tab.host(found.frame, frames, "state", found.kind) or {}
    try:
        control = tab.inside(found.frame, "control") or {}
    except CdpError:
        control = {}
    if control.get("checked"):
        state["answered"] = True
    if aim:
        tab.show(found.frame, frames)
        box = tab.box(found.frame, frames)
        if box is not None:
            x, y, width, height = box
            state["point"] = ((x + control["x"], y + control["y"]) if control.get("drawn")
                              else (x + min(30, width / 2), y + height / 2))
    return state


def cloudflare(tab, clock, sleep):
    clicked, until = None, clock() + PAGE_WAIT
    while True:
        with suppress(CdpError):
            frames = tab.frames()
            top = top_frame(frames)
            if top is not None and not (tab.inside(top, "scan") or {}).get("challenge"):
                return outcome("solved", type="cloudflare", method=clicked or "waited")
            turnstile = next((found for found in widgets(tab, frames) if found.kind == "turnstile" and found.clickable), None)
            if turnstile is not None and not clicked:
                point = read_state(tab, turnstile, frames, aim=True).get("point")
                if point:
                    tab.click(*point)
                    clicked = "click"
        if clock() >= until:
            return failed("cloudflare_refused", "Cloudflare did not let this browser through.", type="cloudflare", method=clicked)
        sleep(POLL)


def answer_v3(tab, found, solve):
    # Only the page's own request names the action, and only its next one can take the answer.
    memo = tab.page(found.frame, "v3", None, None)
    if memo is None:
        return failed("captcha_not_loaded", "reCAPTCHA has not finished loading on this page.",
                       next="Wait a moment, then run captcha again.")
    if not memo.get("seen"):
        return outcome("again", next="This site checks invisibly when its form is sent. Send the form once more, then run captcha again.")
    token, cost = solve(found.frame.url, found.sitekey, action=memo.get("action") or None)
    tab.page(found.frame, "v3", token, memo.get("action") or "")
    return outcome("solved", method="solver", cost=cost,
                    next="Send the form again now: the answer stops working after about two minutes.")


def attempt(tab, *, key, provider=None, clock=time.monotonic, sleep=time.sleep, solver=captcha_solver.solve):
    """``captcha`` of the outcome is solved, not_found, again or failed. Raises CdpError when the tab stops answering."""
    deadline = clock() + DEADLINE
    tab.call("Page.bringToFront")  # some widgets wait until their page is the one shown
    frames = tab.frames()
    top = top_frame(frames)
    if top is None:
        raise CdpError("the tab has no page")
    scans = {}
    for frame in list(frames.values())[:40]:
        with suppress(CdpError):
            scans[frame.id] = tab.inside(frame, "scan") or {}
    try:
        about = {"host": urlsplit(top.url).hostname or ""}
    except ValueError:
        about = {"host": ""}
    if scans.get(top.id, {}).get("challenge"):
        return {**cloudflare(tab, clock, sleep), **about}
    v3 = {sitekey: (frames[frame], bool(enterprise)) for frame, scan in scans.items() for sitekey, enterprise in scan.get("v3") or []}
    found = pick(tab, frames, v3)
    if found is None:
        return outcome("not_found", **about, next=NOT_FOUND)
    about["type"] = found.kind

    def solve(url, sitekey, **details):
        left = deadline - clock()
        if left <= 0:
            raise captcha_solver.failure("timeout")
        return solver(captcha_solver.task(found.kind, address(url), sitekey, invisible=found.invisible,
                                          enterprise=found.enterprise, **details),
                      key=key, provider=provider, wait=min(captcha_solver.SOLVE_LIMIT, left), clock=clock, sleep=sleep)

    clicked = None
    try:
        if found.kind == "recaptcha_v3":
            if not key:
                raise captcha_solver.failure("no_key")
            return {**answer_v3(tab, found, solve), **about}
        state = read_state(tab, found, frames, aim=found.clickable)
        if state.get("answered"):
            return outcome("solved", method="already", **about)
        if state.get("point"):
            tab.click(*state["point"])
            clicked, until = "click", min(deadline, clock() + CLICK_WAIT)
            while clock() < until:
                sleep(POLL)
                with suppress(CdpError):
                    current = _current(tab, found)
                    if current is None or read_state(tab, *current).get("answered"):
                        return outcome("solved", method=clicked, **about)
        sitekey = found.sitekey or state.get("sitekey")
        if not sitekey:
            raise DomainError("captcha_unreadable", "The captcha's site key could not be read from the page.")
        token, cost = solve(frames[found.frame.parent].url, sitekey, action=state.get("action"), cdata=state.get("cdata"))
    except DomainError as error:
        reason = ("Clicking the checkbox did not pass it. " if clicked else "") + error.message
        return failed(error.code, reason, method=clicked, **about)
    about.update(method="solver", cost=cost)
    current = _current(tab, found)
    if current is None:
        return failed("captcha_page_changed", "The page changed while the captcha was being solved.", next=LOOK_AGAIN, **about)
    placed = tab.host(current[0].frame, current[1], "deliver", found.kind, token, sitekey) or {}
    if not any(placed.get(name) for name in ("fields", "called", "patched")):
        return failed("captcha_not_accepted", "The page offered no place to put the captcha's answer.", **about)
    return outcome("solved", next=SOLVED_BY_TOKEN, **about)


def script():
    return Path(__file__).with_name("captcha.js").read_text(encoding="utf-8")


def on_tab(endpoint, session, pinned, *, key, provider=None, connect=_connect, **options):
    port = _port(endpoint)
    if port is None:
        return failed("captcha_browser_unsupported", "The captcha tool works only in a browser on this computer.")
    idle_tabs.before_command(endpoint, session, pinned)
    bound = idle_tabs.note_use(session)
    try:
        open_tabs = [page.get("id") for page in idle_tabs.pages(port)]
    except (OSError, ValueError):
        raise browser.BrowserError("The browser did not answer. Nothing was done.") from None
    if bound not in open_tabs:
        return outcome("not_found", next="You have no tab open. Open the page first, then run captcha again.")
    try:
        socket = connect(port, bound)
    except Exception:
        raise browser.BrowserError("The tab could not be reached. Nothing was done.") from None
    try:
        return {**attempt(Tab(socket, script()), key=key, provider=provider, **options), "tab": bound}
    except CdpError as error:
        logger.warning("Captcha: the tab stopped answering (%s)", error)
        return failed("captcha_tab_lost", "The tab stopped answering while its captcha was handled.", next=LOOK_AGAIN)
    finally:
        with suppress(Exception):
            socket.close()


def settings(runtime):
    from qorqut.service.local import LocalFiles
    local, values = LocalFiles(runtime), {}
    for read in (lambda: {pair["key"]: pair["value"] for pair in local.environment_pairs()},
                 lambda: local.private_environment(owner=True)):
        with suppress(DomainError, OSError):
            values.update(read())
    return values.get(captcha_solver.KEY) or None, values.get(captcha_solver.PROVIDER) or None


def record(directory, entry):
    path = Path(directory) / LOG
    with suppress(OSError):
        if path.stat().st_size >= LOG_LIMIT:
            os.replace(path, path.with_suffix(".1.jsonl"))
    try:
        private_files.append_entry(directory, LOG, (json.dumps(entry, sort_keys=True) + "\n").encode(), mode=0o600)
    except OSError:
        logger.warning("Captcha: the attempt could not be written to %s", path)


def is_command(command):
    return tab_reference.stands_alone(command, COMMAND, "works on")


def runner(runtime, agent_id):
    def run(workspace, _command, *, target, instance="", capture=True, pinned=False):
        endpoint, _executable = target
        with tab_reference.command_session(workspace, endpoint, instance) as (session, _directory):
            started = time.monotonic()
            key, provider = settings(runtime)
            outcome = on_tab(endpoint, session, bool(pinned), key=key, provider=provider)
            seconds = round(time.monotonic() - started, 1)
        entry = {"at": utc_now(), "agent": agent_id, "seconds": seconds,
                 **{name: outcome[name] for name in ("captcha", "host", "type", "method", "code", "cost")
                    if outcome.get(name) is not None}}
        record(runtime.paths.runtime, entry)
        logger.info("Captcha %s", json.dumps(entry, sort_keys=True))
        reply = {name: outcome[name] for name in ("captcha", "type", "method", "reason", "next") if name in outcome}
        if outcome.get("next") in (ASK_OWNER, NOT_FOUND) and outcome.get("tab"):
            named = tab_reference.reference(tab_reference.browser_agent(instance), outcome["tab"])
            if named is not None:
                reply.update(next=f"{reply['next']} {tab_reference.SHOW_FIELD}", reference=named)
                port = _port(endpoint)
                reply.update(tab_reference.describe(port, outcome["tab"]) if port else {})
        return (0 if outcome["captcha"] == "solved" else 1), json.dumps(reply) + "\n", ""
    return run
