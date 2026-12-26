"""Pinned agent-browser command translation; Chrome remains externally owned."""
import difflib
import json
import re
import subprocess
from pathlib import Path

VERSION = "0.38.1"

# What each wrapper command becomes in the pinned tool. The commands with rules of their own are in `translate`.
ALIASES = {
    "go-back": ["back"], "go-forward": ["forward"],
    "dialog-accept": ["dialog", "accept"], "dialog-dismiss": ["dialog", "dismiss"],
}
DIRECT = {"click", "dblclick", "fill", "hover", "select", "check", "uncheck", "drag", "press",
          "reload", "screenshot", "pdf", "console"}
# Commands whose first argument may be a snapshot ref (e12), which the tool wants as @e12.
REF_FIRST = {"click", "dblclick", "fill", "hover", "select", "upload", "check", "uncheck", "frame", "focus"}
# The tab commands: what follows `tab`, and how many arguments each takes.
TABS = {"tab-list": (["list"], 0, 0, "no argument"), "tab-new": (["new"], 0, 1, "an optional address"),
        "tab-close": (["close"], 0, 1, "an optional tab id"), "tab-select": ([], 1, 1, "a tab id")}

# The options each command accepts, and whether the option takes a value. Anything else that begins with a dash is
# refused in every position, so a browser, session or config override cannot ride along after the other arguments.
OPTIONS = {
    "snapshot": {"--depth": True, "-d": True, "--interactive": False, "-i": False, "--compact": False,
                 "-c": False, "--selector": True, "--delta": False, "--full": False},
    "screenshot": {"--full": False, "--annotate": False, "--if-changed": False},
    "find": {"--name": True, "--exact": False},
    "scroll": {"--selector": True},
    "wait": {"--text": True, "--url": True, "--load": True, "--fn": True},
    "read": {"--budget": True, "--filter": True, "--outline": False, "--all": False},
}

LOCATORS = ("role", "text", "label", "placeholder", "alt", "title", "testid", "first", "last", "nth")
EXACT_LOCATORS = ("role", "text", "label", "placeholder", "alt", "title")
FIND_ACTIONS = ("click", "fill", "check", "hover", "text")
FIND_USAGE = ("Send find <text> alone to read the matching text, or find <locator> <value> <action>. Locators: "
              "role, text, label, placeholder, alt, title, testid, first <css>, last <css>, nth <n> <css>. Actions: "
              "click, fill <text>, check, hover, text. Options: --name <name> (role only), --exact.")
SCROLL_DIRECTIONS = ("up", "down", "left", "right")
WAIT_LOAD_STATES = ("load", "domcontentloaded", "networkidle")
WAIT_MAX_MS = 30000
_WHOLE_NUMBER = re.compile(r"[0-9]+")
GET_USAGE = {"url": ("", 0), "title": ("", 0), "text": ("<selector>", 1), "value": ("<selector>", 1),
             "count": ("<selector>", 1), "attr": ("<selector> <name>", 2)}

READ_BUDGET_DEFAULT, READ_BUDGET_MIN, READ_BUDGET_MAX = 4000, 1000, 24000
_READ_NOTE_ROOM = 200

# The screen a managed headless Chrome reports, and the room its own window frame takes at the top of it. Sites refuse a
# window larger than the screen, so the browser starts with this screen and a resize keeps the window inside it.
SCREEN_WIDTH, SCREEN_HEIGHT = 1920, 1080
WINDOW_FRAME = 120       # Chrome 153 puts 87 pixels of frame above its page; this leaves room for more.

# What read shows by default: the page text a person can see. A hidden element takes its text with it, whether the page
# hides it with display, visibility, the hidden attribute, a closed details, or a box of no size. The text comes back as
# blocks (a heading has `h`, a list item `l`) so filter and outline can work on it in `reply`.
VISIBLE_TEXT = """(() => {
  const blocks = [];
  const blockTags = new Set('ADDRESS ARTICLE ASIDE BLOCKQUOTE DD DETAILS DIALOG DIV DL DT FIELDSET FIGCAPTION FIGURE FOOTER FORM H1 H2 H3 H4 H5 H6 HEADER HGROUP HR LI MAIN NAV OL P PRE SECTION SUMMARY TABLE TBODY TD TFOOT TH THEAD TR UL'.split(' '));
  const skipTags = new Set('SCRIPT STYLE NOSCRIPT TEMPLATE'.split(' '));
  let current = '';
  const flush = () => {
    const text = current.replace(/\\s+/g, ' ').trim();
    if (text) blocks.push({t: text});
    current = '';
  };
  const inClosedDetails = (el) => {
    for (let node = el; node && node.parentElement; node = node.parentElement) {
      const parent = node.parentElement;
      if (parent.tagName === 'DETAILS' && !parent.hasAttribute('open') && node.tagName !== 'SUMMARY') return true;
    }
    return false;
  };
  const shown = (el) => {
    if (skipTags.has(el.tagName) || el.hasAttribute('hidden') || inClosedDetails(el)) return false;
    const style = getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') return false;
    if (style.display === 'contents' || el.tagName === 'BR') return true;
    if (!el.getClientRects().length) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 || rect.height > 0;
  };
  const walk = (node) => {
    if (node.nodeType === 3) { current += node.nodeValue; return; }
    if (node.nodeType !== 1) return;
    if (!shown(node)) return;
    if (node.tagName === 'BR') { current += ' '; return; }
    const heading = /^H([1-6])$/.exec(node.tagName);
    const isBlock = blockTags.has(node.tagName);
    if (heading || isBlock) flush();
    for (const child of node.childNodes) walk(child);
    const text = current.replace(/\\s+/g, ' ').trim();
    if (heading) {
      if (text) blocks.push({h: Number(heading[1]), t: text});
      current = '';
    } else if (node.tagName === 'LI') {
      if (text) blocks.push({l: 1, t: text});
      current = '';
    } else if (isBlock) flush();
  };
  if (document.body) walk(document.body);
  flush();
  return {blocks};
})()"""

# Commands of the underlying tool that stay closed. The sentence is what the agent is told.
_LIFECYCLE = ("is closed on purpose: Chrome is started, stopped and connected by its owner, not by agent commands. "
              "Send attach to link to this workspace's browser and detach to let it go; both leave Chrome running.")
_SIGN_IN_DATA = "is closed on purpose: cookies and web storage hold sign-in data and are not open to agent commands."
CLOSED = {
    **dict.fromkeys(("launch", "start", "stop", "quit", "exit", "kill", "restart", "install", "connect", "close"),
                    _LIFECYCLE),
    "cookies": _SIGN_IN_DATA,
    "storage": _SIGN_IN_DATA,
    "network": "is closed on purpose: agent commands cannot block, rewrite or read network traffic.",
    "set": "is closed on purpose: it can change headers, credentials, location and offline mode. "
           "To change the window size send resize <width> <height>.",
    "mouse": "is closed on purpose. To act on the page send click, hover, drag or scroll.",
    "clipboard": "is closed on purpose: it would read or write the owner's clipboard.",
}


def refusal(name, supported):
    """The reply to a command word that is not supported: closed on purpose, a likely misspelling, or the list."""
    if name in CLOSED:
        return f"'{name}' {CLOSED[name]}"
    close = difflib.get_close_matches(name or "", supported, n=1, cutoff=0.75)
    hint = f" Did you mean '{close[0]}'?" if close else ""
    return (f"{'An empty command' if name is None else repr(name)} is not a supported browser command.{hint} "
            f"Supported: {' '.join(sorted(supported))}. Browser launch, shutdown and global management stay disabled.")


def normalize_arguments(args):
    """Accept the spellings agents send for the commands the wrapper names differently.

    The tool's own words (open, back, forward, tab list, keyboard type, snapshot -s) and the dialog syntax advertised
    by its blocking errors become the wrapper's command names, which are the ones `translate` knows."""
    if not args:
        return args
    word, *rest = args
    if word == "dialog":
        if not rest or rest[0] not in {"accept", "dismiss"}:
            raise ValueError("Use dialog accept [text] or dialog dismiss.")
        return ["dialog-" + rest[0], *rest[1:]]
    if word == "open":
        return ["goto", *rest]
    if word in {"back", "forward"}:
        return ["go-" + word, *rest]
    if word == "keyboard":
        if rest[:1] != ["type"]:
            raise ValueError("keyboard is open only as keyboard type <text>. Send type <text> to type into the focused "
                             "field, or press <key> for a key.")
        return ["type", *rest[1:]]
    if word == "tab":
        if not rest:
            return ["tab-list"]
        if rest[0] in {"list", "new", "close"}:
            return ["tab-" + rest[0], *rest[1:]]
        return ["tab-select", *rest]
    if word in {"snapshot", "scroll"}:
        # -s is the tool's short form of --selector here; anywhere else it is --session and stays refused.
        return [word, *("--selector" if value == "-s" else value for value in rest)]
    return args


def _options(command, values, accepted, advice=""):
    """Split the arguments of one command into (positional values, options found, all arguments in order).

    `accepted` maps each option the command takes to whether it takes a value. The tool ignores the --name=value form
    of most options, so it is sent as two arguments. `advice` is added to the refusal of an option that is not accepted."""
    positional, found, tokens = [], {}, []
    index = 0
    while index < len(values):
        value = values[index]
        index += 1
        if not value.startswith("-"):
            positional.append(value)
            tokens.append(value)
            continue
        name, equals, inline = value.partition("=")
        if name not in accepted:
            takes = ", ".join(accepted) if accepted else "no options"
            raise ValueError(f"{command} does not take {value!r}; it takes {takes}. An argument that begins with '-' is "
                             "read as an option, so text like that cannot be sent here, and browser, session and "
                             f"config overrides are never accepted.{advice}")
        if not accepted[name]:
            if equals:
                raise ValueError(f"{name} takes no value.")
            found[name] = True
            tokens.append(name)
            continue
        if not equals:
            inline = values[index] if index < len(values) else ""
            index += 1
        if not inline:
            raise ValueError(f"{name} needs a value.")
        if inline.startswith("-"):
            raise ValueError(f"{name} needs a value that does not begin with '-', which would be read as an option.")
        found[name] = inline
        tokens += [name, inline]
    return positional, found, tokens


def _positional(command, values, count, what):
    """The arguments of a command that takes no options, exactly `count` of them."""
    positional = _options(command, values, {})[0]
    if len(positional) != count:
        raise ValueError(f"{command} takes {what}.")
    return positional


def _ref(value):
    return "@" + value if re.fullmatch(r"e\d+", value) else value


def _css(command, value):
    """A selector for a command that the tool reads as CSS only; a snapshot ref would match nothing, or be waited for."""
    if re.fullmatch(r"@?e\d+", value):
        raise ValueError(f"{command} takes a CSS selector, not the snapshot ref {value!r}. Use a selector such as "
                         "'#id' or 'button.save', or a command that takes a ref (click, fill, focus, get text).")
    return value


def _find(values):
    positional, found, _ = _options("find", values, OPTIONS["find"])
    if len(positional) == 1 and not found:
        # Read matching text without clicking a guessed target.
        return ["find", "text", positional[0], "text"]
    if not positional:
        raise ValueError(f"find needs something to find. {FIND_USAGE}")
    locator = positional[0]
    if locator not in LOCATORS:
        raise ValueError(f"find needs a locator first, not {locator!r}. {FIND_USAGE}")
    # nth takes an index and then a selector, first and last a selector, the others the value to look for.
    size = 3 if locator == "nth" else 2
    head, rest = positional[:size], positional[size:]
    if len(head) < size:
        raise ValueError(f"find {locator} is missing its value. {FIND_USAGE}")
    if locator == "nth" and not _WHOLE_NUMBER.fullmatch(head[1]):
        raise ValueError(f"find nth takes a number first, not {head[1]!r}. {FIND_USAGE}")
    if locator in {"first", "last", "nth"}:
        _css("find " + locator, head[-1])
    if not rest:
        # The tool would click. A click the agent did not ask for is the costlier mistake, so it has to be asked for.
        raise ValueError(f"find {locator} {head[-1]} needs an action: click, fill <text>, check, hover or text "
                         "(text reads the element). Send the action to click.")
    action, text = rest[0], rest[1:]
    if action not in FIND_ACTIONS:
        raise ValueError(f"find action {action!r} is not offered. {FIND_USAGE}")
    if len(text) != (1 if action == "fill" else 0):
        raise ValueError("find ... fill takes the text to fill and no more; the other actions take no text.")
    if "--name" in found and locator != "role":
        raise ValueError("--name goes with find role only.")
    if "--exact" in found and locator not in EXACT_LOCATORS:
        raise ValueError("--exact goes with find role, text, label, placeholder, alt or title.")
    options = [token for name, value in found.items() for token in ([name] if value is True else [name, value])]
    return ["find", *head, action, *text, *options]


def _eval(values):
    if len(values) != 1:
        raise ValueError("eval takes one argument: JavaScript, as an expression, statements or a function.")
    script = values[0]
    if script.lstrip().startswith("-"):
        raise ValueError("eval does not take a script that begins with '-', which would be read as an option. "
                         "Wrap it in parentheses, for example eval '(-1 + 2)'.")
    stripped = script.strip()
    # A function is called, as eval <function> always did. Anything else runs as written, so an expression
    # (document.title) or several statements work too, and the value of the last one is printed.
    # Leading comments are skipped, and a parameter list may hold one level of brackets, as in (x = f()) => x.
    stripped = re.sub(r"^(?:\s*(?://[^\n]*(?:\n|$)|/\*.*?\*/))*\s*", "", stripped, flags=re.S)
    function = re.match(r"(?:async\s+)?(?:function\b|(?:\((?:[^()]|\([^()]*\))*\)|[A-Za-z_$][\w$]*)\s*=>)", stripped)
    if function and (not re.match(r"(?:async\s+)?function\b", stripped) or stripped.endswith("}")):
        return ["eval", "(" + script + ")()"]
    return ["eval", script]


def _wait(values):
    if any(value.partition("=")[0] == "--download" for value in values):
        raise ValueError("wait --download is closed on purpose: downloads are not offered to agent commands.")
    away = " To wait for something to go away send wait --fn \"!document.querySelector('#spinner')\"."
    positional, found, _ = _options("wait", values, OPTIONS["wait"], away)
    if len(positional) + len(found) != 1:
        raise ValueError("wait takes one thing to wait for: <ms>, <css selector>, --text <text>, --url <pattern>, "
                         "--load <load|domcontentloaded|networkidle> or --fn <expression>." + away)
    if positional:
        target = positional[0]
        if not re.match(r"\+?\.?[0-9]", target):
            return ["wait", _css("wait", target)]
        # The tool also reads +500 and 0500 as a time, and a selector never starts with a digit, so anything that starts
        # like a number is held to the plain form and the limit.
        if not _WHOLE_NUMBER.fullmatch(target) or len(target.lstrip("0")) > 5 or int(target.lstrip("0") or "0") > WAIT_MAX_MS:
            raise ValueError(f"wait takes a time in whole milliseconds, at most {WAIT_MAX_MS}, so that it ends inside "
                             "the command's time limit. Send a shorter wait, or wait for something: wait --text, "
                             "--url, --load or --fn.")
        return ["wait", target]
    mode, value = next(iter(found.items()))
    if mode == "--load" and value not in WAIT_LOAD_STATES:
        raise ValueError("wait --load takes load, domcontentloaded or networkidle.")
    return ["wait", mode, value]


# A ref of the latest snapshot or observe, as ``click`` takes it: the tool's own e12 (sent bare or with the "@" ``_ref``
# adds) and the observation refs of bootstrap.browser._OBSERVATION_REF, such as e2 or f1e3.
DOWNLOAD_REF = re.compile(r"@?[A-Za-z][0-9]+(?:e[0-9]+)?")
DOWNLOAD_USAGE = ("download takes no argument, or one ref of your latest snapshot or observe: download saves the file open "
                  "in your tab, and download e12 clicks that element and saves what it downloads.")


def download_ref(values):
    """The ref ``download <ref>`` names, or None for ``download`` with no argument.

    The command is the server's own, so nothing else is a form of it: an address, a path or an option is a mistake about
    which of the two was meant, and is refused before anything runs."""
    positional = _options("download", values, {})[0]
    if not positional:
        return None
    if len(positional) > 1:
        raise ValueError(DOWNLOAD_USAGE)
    if not DOWNLOAD_REF.fullmatch(positional[0]):
        raise ValueError(f"download takes a snapshot or observe ref like e12 or f1e3, not {positional[0]!r}. {DOWNLOAD_USAGE}")
    return positional[0]


def _get(values):
    positional = _options("get", values, {})[0]
    what, rest = (positional[0] if positional else ""), positional[1:]
    if what == "cdp-url":
        raise ValueError("get cdp-url is closed on purpose: it would hand out the browser's connection address.")
    if what in {"html", "box", "styles"}:
        raise ValueError(f"get {what} is not offered. Send eval for it, for example "
                         "eval \"document.querySelector('#id').outerHTML\".")
    if what not in GET_USAGE:
        raise ValueError(f"get {what!r} is not offered. Send get url, get title, get text <selector>, "
                         "get value <selector>, get attr <selector> <name> or get count <selector>.")
    usage, count = GET_USAGE[what]
    if len(rest) != count:
        raise ValueError(f"get {what} {usage}".rstrip() + " is the form to send.")
    if what == "count":
        rest = [_css("get count", rest[0])]
    elif rest:
        rest[0] = _ref(rest[0])
    return ["get", what, *rest]


def _scroll(values):
    positional, found, _ = _options("scroll", values, OPTIONS["scroll"])
    if positional and _WHOLE_NUMBER.fullmatch(positional[0]):
        positional.insert(0, "down")          # scroll 500 means scroll down 500
    if (len(positional) > 2 or (positional and positional[0] not in SCROLL_DIRECTIONS)
            or (len(positional) == 2 and not _WHOLE_NUMBER.fullmatch(positional[1]))):
        raise ValueError("scroll takes [up|down|left|right] [pixels] and --selector <selector> for a scrollable "
                         "container, for example scroll down 500.")
    return ["scroll", *positional, *(["--selector", _ref(found["--selector"])] if "--selector" in found else [])]


def _resize_size(values):
    """The width, the height and any scale after them that resize asks for."""
    positional, _, _ = _options("resize", values, {})
    if len(positional) not in (2, 3) or not all(_WHOLE_NUMBER.fullmatch(value) for value in positional[:2]):
        raise ValueError("resize takes <width> <height> and an optional scale, in whole pixels, for example "
                         "resize 1440 900.")
    return int(positional[0]), int(positional[1]), positional[2:]


def _resize(values):
    """The tool's arguments for resize, kept so the window does not grow past the screen the browser reports.

    Chrome puts its own window frame above the page, so the page cannot take the whole screen height; ``WINDOW_FRAME``
    leaves room for it. A site's bot check refuses a window larger than the screen."""
    width, height, scale = _resize_size(values)
    return ["set", "viewport", str(min(width, SCREEN_WIDTH)), str(min(height, SCREEN_HEIGHT - WINDOW_FRAME)), *scale]


def _resize_note(values):
    """One short line for the reply when resize asked for a window the screen has no room for."""
    width, height, _ = _resize_size(values)
    fitted = (min(width, SCREEN_WIDTH), min(height, SCREEN_HEIGHT - WINDOW_FRAME))
    if fitted == (width, height):
        return ""
    return (f"Window {fitted[0]}x{fitted[1]} (asked {width}x{height}): kept inside the "
            f"{SCREEN_WIDTH}x{SCREEN_HEIGHT} screen.")


def _read_request(values):
    """What read was asked for (its options) and the budget in characters."""
    positional, found, _ = _options("read", values, OPTIONS["read"])
    if positional:
        raise ValueError("read takes no address: it reads the page the tab already shows. Send goto <url> first, then "
                         "read; a read by address would be fetched outside the browser's own session. Options: "
                         "--filter <text> (one argument), --outline, --all, --budget=<characters>.")
    budget = READ_BUDGET_DEFAULT
    if "--budget" in found:
        budget = int(found["--budget"]) if re.fullmatch(r"[0-9]{1,9}", found["--budget"]) else 0
        if not READ_BUDGET_MIN <= budget <= READ_BUDGET_MAX:
            raise ValueError(f"read --budget takes a number of characters from {READ_BUDGET_MIN} to {READ_BUDGET_MAX}.")
    return found, budget


def _read_options(values):
    """The options the tool is given for read, and the budget in characters."""
    found, budget = _read_request(values)
    options = [*(["--filter", found["--filter"]] if "--filter" in found else []),
               *(["--outline"] if "--outline" in found else [])]
    return options, budget


def translate(args, endpoint=""):
    """The pinned tool's arguments for one command; a ValueError says what to send instead.

    Nothing runs and no file is written, so a command can be checked before anything is started. `endpoint` is only
    needed for attach. read is answered by a batch of the tool's commands; see `standard_input` and `reply`."""
    if not args:
        raise ValueError("An empty command is not a supported browser command.")
    action, *values = normalize_arguments(args)
    if action in {"attach", "detach"}:
        _positional(action, values, 0, "no arguments; the workspace selects the target")
        translated = ["connect", endpoint] if action == "attach" else ["close"]
    elif action == "goto":
        translated = ["open", *_positional(action, values, 1, "one address")]
    elif action == "upload":
        positional = _options(action, values, {})[0]
        if len(positional) < 2:
            raise ValueError("upload takes the file field and then the path of each file: upload <ref> <absolute-path>.")
        translated = ["upload", *positional]
    elif action == "resize":
        translated = _resize(values)
    elif action in ALIASES or action in DIRECT:
        # Only observation/screenshot options are accepted; lifecycle/config flags
        # are never accepted from model input, even following positional arguments.
        translated = [*ALIASES.get(action, [action]), *_options(action, values, OPTIONS.get(action, {}))[2]]
    elif action == "type":
        translated = ["keyboard", "type", *_positional(action, values, 1, "one text argument, typed into the focused "
                      "field. To type into a field send fill <ref> <text>, or focus <ref> and then type <text>")]
    elif action == "snapshot":
        _, found, tokens = _options(action, values, OPTIONS[action])
        if "--selector" in found:
            _css("snapshot --selector", found["--selector"])
        translated = ["snapshot", "-c", *tokens]
    elif action in TABS:
        subcommand, least, most, what = TABS[action]
        positional = _options(action, values, {})[0]
        if not least <= len(positional) <= most:
            raise ValueError(f"{action} takes {what}.")
        if action == "tab-select" and positional[0] in {"list", "new", "close"}:
            raise ValueError(f"{positional[0]!r} is a tab command, not a tab id. Send tab-{positional[0]}.")
        translated = ["tab", *subcommand, *positional]
    elif action == "find":
        translated = _find(values)
    elif action == "frame":
        # Switch into an iframe (selector or ref) or back with "frame main".
        translated = ["frame", *_positional(action, values, 1, "one target: frame <selector|ref> to enter an iframe, "
                                            "or frame main to return")]
    elif action == "focus":
        translated = ["focus", *_positional(action, values, 1, "one ref or selector")]
    elif action == "eval":
        translated = _eval(values)
    elif action == "read":
        _read_options(values)
        translated = ["batch", "--json", "--bail"]
    elif action == "wait":
        translated = _wait(values)
    elif action == "get":
        translated = _get(values)
    elif action == "scroll":
        translated = _scroll(values)
    elif action == "download":
        raise ValueError("download is run by the server over your tab, never by the agent-browser tool. " + DOWNLOAD_USAGE)
    else:
        raise ValueError(f"{action} is not supported by this backend; use page controls or eval <function>.")
    if action in REF_FIRST and len(translated) > 1:
        translated[1] = _ref(translated[1])
    return translated


# Each session has a background helper of its own. The tool's default idle limit skips a helper that is attached to a Chrome
# the tool did not start, which is every helper here, so without a limit of our own they stay until the host restarts. As long
# as ``idle_tabs.IDLE_LIMIT``: refs do not outlive the helper, nor the tab's page being unloaded.
HELPER_IDLE_LIMIT = "30m"


def command(executable, session, endpoint, directory, args, *, pinned=False):
    """Translate the prepared launcher surface without exposing lifecycle overrides.

    ``pinned`` is for a Chrome that several agents share: the session keeps to the tab it is bound to. A new session
    opens a tab of its own instead of adopting one that is open, a tab another session opens does not become this
    session's tab, and a command whose tab is closed fails with ``tab_gone`` instead of moving to another tab."""
    translated = translate(args, endpoint)
    config = Path(directory) / "agent-browser.json"
    config.write_text("{}\n")
    return [str(executable), "--config", str(config), "--session", session,
            *(["--pin-tab"] if pinned else []), "--idle-timeout", HELPER_IDLE_LIMIT, "--cdp", endpoint, *translated]


TAB_GONE_ADVICE = "Open a new tab with tab-new <url> and continue there."


def explain(output, pinned):
    """What a pinned session is told when its tab is gone (closed, or the shared Chrome was restarted).

    agent-browser's own advice names commands an agent does not have (``agent-browser tab new``) and offers to pick an open
    tab, which in a shared Chrome is another agent's. The report of the gone tab stays; the advice becomes the agent's own
    command."""
    if not pinned or "tab_gone" not in output:
        return output
    return output.split(" Run `agent-browser", 1)[0].rstrip() + " " + TAB_GONE_ADVICE + "\n"


SHOW_FRAMES = "document.querySelectorAll('iframe[role=presentation]').forEach(f => f.removeAttribute('role'))"
FRAME_ADVICE = ("frame takes a ref, or a CSS selector for a frame of the same site only. Fields inside a frame are in snapshot "
                "with refs of their own: fill them directly. A payment frame (Stripe) hides itself from snapshot; show it "
                f'with ["eval", "{SHOW_FRAMES}"] and snapshot again.')


def frame_advice(args, output):
    """What to do when frame finds no frame. The tool cannot enter a frame of another site by selector, and a snapshot leaves
    out a frame marked as presentation, which is how Stripe marks its card form; with the mark removed the snapshot shows the
    frame's fields with refs that fill and click reach directly."""
    if not args or args[0] != "frame" or "Frame not found" not in output:
        return output
    return output.rstrip() + ". " + FRAME_ADVICE + "\n"


def standard_input(args):
    """What read sends the tool on standard input; every other command sends nothing.

    read asks for the address, the title and the text as one batch, so they describe the same moment, and a filter text
    travels as JSON instead of as an argument that could be mistaken for an option. Unless read --all was asked for, the
    text comes from a page eval that keeps only what the page shows; that eval travels the same way."""
    if not args or args[0] != "read":
        return None
    found, _ = _read_request(args[1:])
    text = ["read", *_read_options(args[1:])[0]] if found.get("--all") else ["eval", VISIBLE_TEXT]
    return json.dumps([["get", "url"], ["get", "title"], text])


def reply(args, completed):
    """The finished process of a read as a short text: address, title, then the page text cut to the budget.

    The tool answers a batch with one result per command; a failure in any of them is returned as the error. The
    finished process of any other command is returned as it is, except that a clamped resize says so in one line."""
    if args and args[0] == "resize" and completed.returncode == 0:
        try:
            note = _resize_note(args[1:])
        except ValueError:
            note = ""
        if note:
            return subprocess.CompletedProcess(completed.args, completed.returncode, completed.stdout + note + "\n",
                                               completed.stderr)
    if not args or args[0] != "read":
        return completed
    found, budget = _read_request(args[1:])

    def finished(code, stdout, stderr):
        return subprocess.CompletedProcess(completed.args, code, stdout, stderr)

    try:
        results = json.loads(completed.stdout)
        results = [results] if isinstance(results, dict) else results
        failure = next((item["error"] for item in results if not item["success"]), None)
    except (ValueError, TypeError, KeyError):
        results, failure = None, None
    if results is None or failure is not None or completed.returncode:
        message = failure or completed.stderr or completed.stdout or "read failed."
        return finished(completed.returncode or 1, "", str(message).rstrip() + "\n")
    try:
        address, title = results[0]["result"]["url"], results[1]["result"]["title"]
        text = (results[2]["result"]["content"] if found.get("--all")
                else _visible_text(results[2]["result"]["result"], address, found))
    except (KeyError, IndexError, TypeError, ValueError):
        return finished(1, "", "The browser's answer to read could not be understood.\n")
    head = f"Address: {_short(address, 500)}\nTitle: {_short(title, 200)}\n\n"
    text = text.strip() or "(no readable text on this page)"
    if len(head) + len(text) > budget:
        total, text = len(text), text[:max(budget - len(head) - _READ_NOTE_ROOM, 0)]
        if text.rfind("\n") > len(text) * 0.8:       # end on a line, not in the middle of a word
            text = text[:text.rfind("\n")]
        text += (f"\n[Cut after {len(text)} of {total} characters. Narrow it with --filter <text> or --outline, "
                 f"or send --budget=<characters> up to {READ_BUDGET_MAX}; read --all includes the text a page hides.]")
    return finished(0, head + text + "\n", completed.stderr)


def _visible_blocks(answer):
    """The blocks of visible page text in a read eval's answer; ValueError when that is not what came back."""
    if isinstance(answer, str):
        answer = json.loads(answer)
    blocks = answer.get("blocks") if isinstance(answer, dict) else None
    if not isinstance(blocks, list) or not all(isinstance(block, dict) and isinstance(block.get("t"), str)
                                               for block in blocks):
        raise ValueError("visible page text")
    return blocks


def _block_line(block):
    """One block of visible page text as the tool's own read shows it: a heading, a list item or a paragraph."""
    heading = block.get("h")
    if isinstance(heading, int):
        return "#" * min(max(heading, 1), 6) + " " + block["t"]
    return ("- " if block.get("l") else "") + block["t"]


def _visible_text(answer, address, found):
    """The visible page text read answers with: an outline of its headings, one filtered section, or all of it."""
    blocks = _visible_blocks(answer)
    wanted = found.get("--filter")
    if "--outline" in found:
        headings = [block for block in blocks if isinstance(block.get("h"), int)]
        if wanted is not None:
            headings = [block for block in headings if wanted.lower() in block["t"].lower()]
        if not headings:
            return "No matching headings" if wanted is not None else "No headings found"
        return (f"# Outline\n\nSource: {address}\n\n"
                + "\n".join("  " * (block["h"] - 1) + "- " + block["t"] for block in headings))
    if wanted is not None:
        sections, matching = [], []
        for block in blocks:        # a heading and what follows it form one section, as the tool filters them
            if isinstance(block.get("h"), int) or not sections:
                sections.append([])
            sections[-1].append(block)
        for section in sections:
            if wanted.lower() in "\n".join(_block_line(block) for block in section).lower():
                matching.append("\n\n".join(_block_line(block) for block in section))
        return "\n\n".join(matching) if matching else "No matching page sections"
    return "\n\n".join(_block_line(block) for block in blocks)


def _short(value, limit):
    value = str(value)
    return value if len(value) <= limit else value[:limit] + "..."


def environment(environ):
    return {key: value for key, value in environ.items()
            if not key.startswith(("PLAYWRIGHT_", "AGENT_BROWSER_", "AI_GATEWAY_"))}
