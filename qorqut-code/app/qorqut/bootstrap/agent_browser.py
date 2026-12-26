import difflib
import json
import re
import subprocess
from pathlib import Path

VERSION = "0.38.1"

ALIASES = {
    "go-back": ["back"], "go-forward": ["forward"],
    "dialog-accept": ["dialog", "accept"], "dialog-dismiss": ["dialog", "dismiss"],
}
DIRECT = {"click", "dblclick", "fill", "hover", "select", "check", "uncheck", "drag", "press",
          "reload", "screenshot", "pdf", "console"}
REF_FIRST = {"click", "dblclick", "fill", "hover", "select", "upload", "check", "uncheck", "frame", "focus"}
# command: (words after `tab`, fewest arguments, most arguments, what the refusal says it takes)
TABS = {"tab-list": (["list"], 0, 0, "no argument"), "tab-new": (["new"], 0, 1, "an optional address"),
        "tab-close": (["close"], 0, 1, "an optional tab id"), "tab-select": ([], 1, 1, "a tab id")}
# command: (tool words, what the refusal says its one argument is)
ONE_ARGUMENT = {
    "goto": (["open"], "one address"),
    "type": (["keyboard", "type"], "one text argument, typed into the focused field. To type into a field send "
                                   "fill <ref> <text>, or focus <ref> and then type <text>"),
    "frame": (["frame"], "one target: frame <selector|ref> to enter an iframe, or frame main to return"),
    "focus": (["focus"], "one ref or selector"),
}
# {option: takes a value}. Unlisted ones are refused anywhere, or they could override the browser or session.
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
GET_USAGE = {"url": "", "title": "", "text": "<selector>", "value": "<selector>", "count": "<selector>",
             "attr": "<selector> <name>"}

READ_BUDGET_DEFAULT, READ_BUDGET_MIN, READ_BUDGET_MAX = 4000, 1000, 24000
_READ_NOTE_ROOM = 200

# Sites reject a window bigger than the screen; WINDOW_FRAME px of its height go to Chrome's own toolbar.
SCREEN_WIDTH, SCREEN_HEIGHT = 1920, 1080
WINDOW_FRAME = 120

# Returns {blocks: [{t: text, h?: heading level, l?: 1 for a list item}]} of the text a person can see.
VISIBLE_TEXT = r"""(() => {
  const blocks = [];
  const words = (list) => new Set(list.split(' '));
  const blockTags = words('ADDRESS ARTICLE ASIDE BLOCKQUOTE DD DETAILS DIALOG DIV DL DT FIELDSET FIGCAPTION FIGURE FOOTER FORM H1 H2 H3 H4 H5 H6 HEADER HGROUP HR LI MAIN NAV OL P PRE SECTION SUMMARY TABLE TBODY TD TFOOT TH THEAD TR UL');
  const skipTags = words('SCRIPT STYLE NOSCRIPT TEMPLATE');
  let current = '';
  const flush = (mark) => {
    const text = current.replace(/\s+/g, ' ').trim();
    if (text) blocks.push({...mark, t: text});
    current = '';
  };
  const shown = (el) => {
    const box = el.parentElement;
    const folded = box && box.tagName === 'DETAILS' && !box.hasAttribute('open') && el.tagName !== 'SUMMARY';
    if (folded || skipTags.has(el.tagName) || el.hasAttribute('hidden')) return false;
    const {display, visibility} = getComputedStyle(el);
    if (display === 'none' || visibility === 'hidden' || visibility === 'collapse') return false;
    if (display === 'contents' || el.tagName === 'BR') return true;
    if (!el.getClientRects().length) return false;
    const {width, height} = el.getBoundingClientRect();
    return width > 0 || height > 0;
  };
  const walk = (node) => {
    if (node.nodeType === 3) current += node.nodeValue;
    if (node.nodeType !== 1 || !shown(node)) return;
    if (node.tagName === 'BR') { current += ' '; return; }
    const heading = /^H([1-6])$/.exec(node.tagName);
    const isBlock = heading || blockTags.has(node.tagName);
    if (isBlock) flush();
    for (const child of node.childNodes) walk(child);
    if (isBlock) flush(heading ? {h: Number(heading[1])} : node.tagName === 'LI' ? {l: 1} : {});
  };
  if (document.body) walk(document.body);
  flush();
  return {blocks};
})()"""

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
    if name in CLOSED:
        return f"'{name}' {CLOSED[name]}"
    close = difflib.get_close_matches(name or "", supported, n=1, cutoff=0.75)
    hint = f" Did you mean '{close[0]}'?" if close else ""
    return (f"{'An empty command' if name is None else repr(name)} is not a supported browser command.{hint} "
            f"Supported: {' '.join(sorted(supported))}. Browser launch, shutdown and global management stay disabled.")


def normalize_arguments(args):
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
        # elsewhere -s is --session, so it is rewritten for these two only
        return [word, *("--selector" if value == "-s" else value for value in rest)]
    return args


def _options(command, values, accepted, advice=""):
    """(positional values, {option: value or True}, all arguments with --name=value split in two)."""
    positional, found, tokens = [], {}, []
    rest = iter(values)
    for value in rest:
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
        if accepted[name]:
            if not equals:
                inline = next(rest, "")
            if not inline:
                raise ValueError(f"{name} needs a value.")
            if inline.startswith("-"):
                raise ValueError(f"{name} needs a value that does not begin with '-', which would be read as an option.")
            found[name] = inline
            tokens += [name, inline]
        elif equals:
            raise ValueError(f"{name} takes no value.")
        else:
            found[name] = True
            tokens.append(name)
    return positional, found, tokens


def _positional(command, values, count, what):
    positional = _options(command, values, {})[0]
    if len(positional) != count:
        raise ValueError(f"{command} takes {what}.")
    return positional


def _ref(value):
    return "@" + value if re.fullmatch(r"e\d+", value) else value


def _css(command, value):
    if re.fullmatch(r"@?e\d+", value):
        raise ValueError(f"{command} takes a CSS selector, not the snapshot ref {value!r}. Use a selector such as "
                         "'#id' or 'button.save', or a command that takes a ref (click, fill, focus, get text).")
    return value


def _find(values):
    positional, found, _ = _options("find", values, OPTIONS["find"])
    if len(positional) == 1 and not found:
        return ["find", "text", positional[0], "text"]
    if not positional:
        raise ValueError(f"find needs something to find. {FIND_USAGE}")
    locator = positional[0]
    if locator not in LOCATORS:
        raise ValueError(f"find needs a locator first, not {locator!r}. {FIND_USAGE}")
    size = 3 if locator == "nth" else 2
    head, rest = positional[:size], positional[size:]
    if len(head) < size:
        raise ValueError(f"find {locator} is missing its value. {FIND_USAGE}")
    if locator == "nth" and not _WHOLE_NUMBER.fullmatch(head[1]):
        raise ValueError(f"find nth takes a number first, not {head[1]!r}. {FIND_USAGE}")
    if locator in {"first", "last", "nth"}:
        _css("find " + locator, head[-1])
    if not rest:
        # the tool's default action is a click, so clicking has to be explicit
        raise ValueError(f"find {locator} {head[-1]} needs an action: click, fill <text>, check, hover or text "
                         "(text reads the element). Send the action to click.")
    action, *text = rest
    if action not in FIND_ACTIONS:
        raise ValueError(f"find action {action!r} is not offered. {FIND_USAGE}")
    if len(text) != (action == "fill"):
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
    # Only a function gets wrapped in a call; the patterns allow leading comments and nested () in parameters once.
    code = re.sub(r"^(?:\s*(?://[^\n]*(?:\n|$)|/\*.*?\*/))*\s*", "", script.strip(), flags=re.S)
    function = re.match(r"(?:async\s+)?(?:(function\b)|(?:\((?:[^()]|\([^()]*\))*\)|[A-Za-z_$][\w$]*)\s*=>)", code)
    if function and (not function[1] or code.endswith("}")):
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
        # number-like targets are times to the tool (+500 too), so only the plain form gets through
        if not re.match(r"\+?\.?[0-9]", target):
            return ["wait", _css("wait", target)]
        digits = target.lstrip("0")
        if not _WHOLE_NUMBER.fullmatch(target) or len(digits) > 5 or int(digits or "0") > WAIT_MAX_MS:
            raise ValueError(f"wait takes a time in whole milliseconds, at most {WAIT_MAX_MS}, so that it ends inside "
                             "the command's time limit. Send a shorter wait, or wait for something: wait --text, "
                             "--url, --load or --fn.")
        return ["wait", target]
    mode, value = next(iter(found.items()))
    if mode == "--load" and value not in WAIT_LOAD_STATES:
        raise ValueError("wait --load takes load, domcontentloaded or networkidle.")
    return ["wait", mode, value]


# e12, @e12, or an observation ref like f1e3
DOWNLOAD_REF = re.compile(r"@?[A-Za-z][0-9]+(?:e[0-9]+)?")
DOWNLOAD_USAGE = ("download takes no argument, or one ref of your latest snapshot or observe: download saves the file open "
                  "in your tab, and download e12 clicks that element and saves what it downloads.")


def download_ref(values):
    positional = _options("download", values, {})[0]
    if not positional:
        return None
    if len(positional) > 1:
        raise ValueError(DOWNLOAD_USAGE)
    if not DOWNLOAD_REF.fullmatch(positional[0]):
        raise ValueError(f"download takes a snapshot or observe ref like e12 or f1e3, not {positional[0]!r}. {DOWNLOAD_USAGE}")
    return positional[0]


def _get(values):
    what, *rest = _options("get", values, {})[0] or [""]
    if what == "cdp-url":
        raise ValueError("get cdp-url is closed on purpose: it would hand out the browser's connection address.")
    if what in {"html", "box", "styles"}:
        raise ValueError(f"get {what} is not offered. Send eval for it, for example "
                         "eval \"document.querySelector('#id').outerHTML\".")
    if what not in GET_USAGE:
        raise ValueError(f"get {what!r} is not offered. Send get url, get title, get text <selector>, "
                         "get value <selector>, get attr <selector> <name> or get count <selector>.")
    usage = GET_USAGE[what]
    if len(rest) != len(usage.split()):
        raise ValueError(f"get {what} {usage}".rstrip() + " is the form to send.")
    if what == "count":
        rest = [_css("get count", rest[0])]
    elif rest:
        rest[0] = _ref(rest[0])
    return ["get", what, *rest]


def _scroll(values):
    positional, found, _ = _options("scroll", values, OPTIONS["scroll"])
    if positional and _WHOLE_NUMBER.fullmatch(positional[0]):
        positional.insert(0, "down")
    if (len(positional) > 2 or (positional and positional[0] not in SCROLL_DIRECTIONS)
            or (len(positional) == 2 and not _WHOLE_NUMBER.fullmatch(positional[1]))):
        raise ValueError("scroll takes [up|down|left|right] [pixels] and --selector <selector> for a scrollable "
                         "container, for example scroll down 500.")
    return ["scroll", *positional, *(["--selector", _ref(found["--selector"])] if "--selector" in found else [])]


def _resize_request(values):
    """((width, height) asked, (width, height) fitted to the screen, the scale if given)."""
    positional = _options("resize", values, {})[0]
    if len(positional) not in (2, 3) or not all(_WHOLE_NUMBER.fullmatch(value) for value in positional[:2]):
        raise ValueError("resize takes <width> <height> and an optional scale, in whole pixels, for example "
                         "resize 1440 900.")
    width, height = int(positional[0]), int(positional[1])
    return (width, height), (min(width, SCREEN_WIDTH), min(height, SCREEN_HEIGHT - WINDOW_FRAME)), positional[2:]


def _resize(values):
    _, (width, height), scale = _resize_request(values)
    return ["set", "viewport", str(width), str(height), *scale]


def _read_request(values):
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


def _upload(values):
    positional = _options("upload", values, {})[0]
    if len(positional) < 2:
        raise ValueError("upload takes the file field and then the path of each file: upload <ref> <absolute-path>.")
    return ["upload", *positional]


_WITH_RULES = {"upload": _upload, "resize": _resize, "find": _find, "eval": _eval, "wait": _wait, "get": _get,
               "scroll": _scroll}


def translate(args, endpoint=""):
    """A ValueError says what to send instead; ``endpoint`` is needed for attach only."""
    if not args:
        raise ValueError("An empty command is not a supported browser command.")
    action, *values = normalize_arguments(args)
    if action in {"attach", "detach"}:
        _positional(action, values, 0, "no arguments; the workspace selects the target")
        translated = ["connect", endpoint] if action == "attach" else ["close"]
    elif action in ONE_ARGUMENT:
        words, what = ONE_ARGUMENT[action]
        translated = [*words, *_positional(action, values, 1, what)]
    elif action in _WITH_RULES:
        translated = _WITH_RULES[action](values)
    elif action in ALIASES or action in DIRECT:
        translated = [*ALIASES.get(action, [action]), *_options(action, values, OPTIONS.get(action, {}))[2]]
    elif action == "snapshot":
        _, found, tokens = _options(action, values, OPTIONS[action])
        if "--selector" in found:
            _css("snapshot --selector", found["--selector"])
        translated = ["snapshot", "-c", *tokens]
    elif action in TABS:
        words, least, most, what = TABS[action]
        positional = _options(action, values, {})[0]
        if not least <= len(positional) <= most:
            raise ValueError(f"{action} takes {what}.")
        if action == "tab-select" and positional[0] in {"list", "new", "close"}:
            raise ValueError(f"{positional[0]!r} is a tab command, not a tab id. Send tab-{positional[0]}.")
        translated = ["tab", *words, *positional]
    elif action == "read":
        _read_request(values)
        translated = ["batch", "--json", "--bail"]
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
    """Writes an empty config file into ``directory``."""
    translated = translate(args, endpoint)
    config = Path(directory) / "agent-browser.json"
    config.write_text("{}\n")
    return [str(executable), "--config", str(config), "--session", session,
            *(["--pin-tab"] if pinned else []), "--idle-timeout", HELPER_IDLE_LIMIT, "--cdp", endpoint, *translated]


TAB_GONE_ADVICE = "Open a new tab with tab-new <url> and continue there."


def explain(output, pinned):
    # The tool's own advice would have the agent pick a tab of a shared Chrome, which is another agent's.
    if not pinned or "tab_gone" not in output:
        return output
    return output.split(" Run `agent-browser", 1)[0].rstrip() + " " + TAB_GONE_ADVICE + "\n"


SHOW_FRAMES = "document.querySelectorAll('iframe[role=presentation]').forEach(f => f.removeAttribute('role'))"
FRAME_ADVICE = ("frame takes a ref, or a CSS selector for a frame of the same site only. Fields inside a frame are in snapshot "
                "with refs of their own: fill them directly. A payment frame (Stripe) hides itself from snapshot; show it "
                f'with ["eval", "{SHOW_FRAMES}"] and snapshot again.')


def frame_advice(args, output):
    if not args or args[0] != "frame" or "Frame not found" not in output:
        return output
    return output.rstrip() + ". " + FRAME_ADVICE + "\n"


def standard_input(args):
    if not args or args[0] != "read":
        return None
    found, _ = _read_request(args[1:])
    if found.get("--all"):
        text = ["read", *(["--filter", found["--filter"]] if "--filter" in found else []),
                *(["--outline"] if "--outline" in found else [])]
    else:
        text = ["eval", VISIBLE_TEXT]
    return json.dumps([["get", "url"], ["get", "title"], text])


def reply(args, completed):
    def finished(code, stdout, stderr):
        return subprocess.CompletedProcess(completed.args, code, stdout, stderr)

    if args and args[0] == "resize" and completed.returncode == 0:
        try:
            asked, fitted, _ = _resize_request(args[1:])
        except ValueError:
            return completed
        if fitted != asked:
            note = (f"Window {fitted[0]}x{fitted[1]} (asked {asked[0]}x{asked[1]}): kept inside the "
                    f"{SCREEN_WIDTH}x{SCREEN_HEIGHT} screen.")
            return finished(completed.returncode, completed.stdout + note + "\n", completed.stderr)
    if not args or args[0] != "read":
        return completed
    found, budget = _read_request(args[1:])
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
        if text.rfind("\n") > len(text) * 0.8:
            text = text[:text.rfind("\n")]
        text += (f"\n[Cut after {len(text)} of {total} characters. Narrow it with --filter <text> or --outline, "
                 f"or send --budget=<characters> up to {READ_BUDGET_MAX}; read --all includes the text a page hides.]")
    return finished(0, head + text + "\n", completed.stderr)


def _block_line(block):
    heading = block.get("h")
    if isinstance(heading, int):
        return "#" * min(max(heading, 1), 6) + " " + block["t"]
    return ("- " if block.get("l") else "") + block["t"]


def _visible_text(answer, address, found):
    if isinstance(answer, str):
        answer = json.loads(answer)
    blocks = answer.get("blocks") if isinstance(answer, dict) else None
    if not isinstance(blocks, list) or not all(isinstance(block, dict) and isinstance(block.get("t"), str)
                                               for block in blocks):
        raise ValueError("visible page text")
    wanted = found.get("--filter")
    if "--outline" in found:
        headings = [block for block in blocks if isinstance(block.get("h"), int)
                    and (wanted is None or wanted.lower() in block["t"].lower())]
        if not headings:
            return "No matching headings" if wanted is not None else "No headings found"
        return (f"# Outline\n\nSource: {address}\n\n"
                + "\n".join("  " * (block["h"] - 1) + "- " + block["t"] for block in headings))
    if wanted is None:
        return "\n\n".join(map(_block_line, blocks))
    sections = []  # a heading and what follows it, as the tool's own filter has it
    for block in blocks:
        if isinstance(block.get("h"), int) or not sections:
            sections.append([])
        sections[-1].append(_block_line(block))
    matching = ["\n\n".join(section) for section in sections if wanted.lower() in "\n".join(section).lower()]
    return "\n\n".join(matching) if matching else "No matching page sections"


def _short(value, limit):
    value = str(value)
    return value if len(value) <= limit else value[:limit] + "..."


def environment(environ):
    return {key: value for key, value in environ.items()
            if not key.startswith(("PLAYWRIGHT_", "AGENT_BROWSER_", "AI_GATEWAY_"))}
