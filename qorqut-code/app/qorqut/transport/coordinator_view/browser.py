"""Browser answers: the sent command is not repeated, the options of a long menu stand together, and what repeats on a page stands once.

Only the answer to a ``commands`` call in which every command succeeded has these forms: the commands stand in the call, so a
row keeps its place, a short step and the whole output. A page tree (``snapshot``) or an observation (``observe``) in that
output may be shortened too; the text of any other command is never read. Whatever is not exactly the expected shape stays.
"""
from __future__ import annotations

import json
import re
import unicodedata
from itertools import groupby

from ...bootstrap import agent_browser
from ...browser.operations import BROWSER_OPERATION
from .. import mcp_presentation

COLUMNS = "index step exit_code stdout"
MENU_MINIMUM = 6        # a closed menu with fewer options keeps one option to a line
MENU_PER_LINE = 6
REGION_COLUMNS = "role name region fields? | null region repeats above | refs may occur in state strings"

# The commands whose first argument is a ref they act on; elsewhere the same letters may be typed text.
_REF_VERBS = agent_browser.REF_FIRST | {"drag", "download"}
_REF_WORD = re.compile(r"@?(?:f[0-9]+)?e[0-9]+")
_TAB = re.compile(r"t[0-9]+")

_REF = re.compile(r'(?:"ref":"|ref=)((?:f[0-9]+)?e[0-9]+)\b')   # a ref as a page tree or an observation writes it
_TREE_LINE = re.compile(r" *- [A-Za-z][\w-]*(?: .*)?")
_REF_LINE = re.compile(r' *- [a-zA-Z]+(?: "[^"\r\n]*")? \[(?:[^][\r\n]*, )?ref=((?:f[0-9]+)?e[0-9]+)\][^\r\n]*')
_CLOSED_MENU = re.compile(r'( *)- combobox(?: "[^"\\]*")? \[expanded=false, ref=e[1-9][0-9]*\](?:: .*)?')
_OPTION = re.compile(r'( *)- option "([^"\\|]*)" \[(disabled, |selected, )?ref=(e[1-9][0-9]*)\]')
_CHANGE_MARK = re.compile(r"\[(?:cut|truncated|removed|added)\b", re.IGNORECASE)

# What a whole observation says. One that left out critical items, or could not page on, is not listed and stays as it is.
_OBSERVATION = {"status", "mode", "observation", "page", "items", "offset", "omitted", "excluded", "total", "evidence",
                "budget", "next", "omitted_reason", "page_omitted"}
_ITEM = {"ref", "role", "name", "region", "value", "checked", "selected", "disabled", "invalid", "expanded", "pressed",
         "required", "readonly", "critical"}


def _answered(arguments, value):
    """``[(command, row)]`` when every command of a ``commands`` call ran and succeeded and nothing else is said, else None."""
    commands, data = arguments.get("commands"), value.get("data")
    if arguments.get("action") != "command" or set(value) != {"status", "data"} or not isinstance(commands, list):
        return None
    if not isinstance(data, dict) or set(data) - {"results", "exit_code", "action", "artifacts"}:
        return None
    rows, action = data.get("results"), data.get("action")
    if (not isinstance(rows, list) or not 0 < len(rows) == len(commands)
            or type(data.get("exit_code")) is not int or data["exit_code"]):
        return None
    if action is not None and (not isinstance(action, dict) or set(action) != {"action_id", "state"} or action["state"] != "succeeded"):
        return None
    for command, row in zip(commands, rows):
        if not (isinstance(command, list) and command and all(isinstance(word, str) for word in command)
                and isinstance(row, dict) and set(row) == {"command", "exit_code", "stdout"} and row["command"] == command
                and type(row["exit_code"]) is int and not row["exit_code"] and isinstance(row["stdout"], str)):
            return None
    return list(zip(commands, rows))


def _step(command):
    """The command in short: its word, and what tells one such call from another."""
    verb, first = command[0], command[1] if len(command) > 1 else ""
    named = (verb in ("tab-select", "tab-close") and _TAB.fullmatch(first)
             or verb == "frame" and first == "main"
             or verb == "get" and first in agent_browser.GET_USAGE
             or verb in _REF_VERBS and _REF_WORD.fullmatch(first))
    return f"{verb} {first}" if named else verb


def _block_once(text):
    """A tree whose opening lines follow themselves verbatim: those lines once, then how often they came again. Every line has
    one ref, no ref names two controls, and the lines that repeat have a ref each."""
    lines = text.split("\n")
    if lines.pop() or not lines:
        return text
    named, refs = {}, []
    for line in lines:
        match = _REF_LINE.fullmatch(line)
        if not match or line.count("ref=") != 1 or _REF.findall(line) != [match[1]]:
            return text
        if named.setdefault(match[1], line.lstrip(" ")) != line.lstrip(" "):
            return text
        refs.append(match[1])
    block = next((at for at in range(1, len(lines)) if lines[at] == lines[0]), 0)
    if not block or len(set(refs[:block])) != block:
        return text
    copies = 1
    while lines[block * copies:block * (copies + 1)] == lines[:block]:
        copies += 1
    if copies == 1:
        return text
    marker = f"[First {block} lines repeated {copies - 1} more time{'s' if copies > 2 else ''} verbatim: same refs, same controls]"
    return min(text, "\n".join([*lines[:block], marker, *lines[block * copies:]]) + "\n", key=len)


def _plain(label):
    return bool(label) and not any(unicodedata.category(char) in ("Cc", "Cf", "Zp", "Zl", "Cs") for char in label)


def _options_together(text):
    """A tree with the options of each long closed menu several to a line, each ref before its label; a selected or disabled
    option keeps its own line. A tree with a ref twice, a mark of a change or a cut, or a menu of another shape stays."""
    lines, refs = text.split("\n"), _REF.findall(text)
    if (lines.pop() or len(refs) != len(set(refs)) or _CHANGE_MARK.search(text)
            or not all(_TREE_LINE.fullmatch(line) and not line.lstrip(" ").startswith("- options ") for line in lines)):
        return text
    shown, at = [], 0
    while at < len(lines):
        shown.append(lines[at])
        menu, at = _CLOSED_MENU.fullmatch(lines[at]), at + 1
        if not menu:
            continue
        depth, end = len(menu[1]), at
        while end < len(lines) and len(lines[end]) - len(lines[end].lstrip(" ")) > depth:
            end += 1
        options = [_OPTION.fullmatch(line) for line in lines[at:end]]
        if not all(option and len(option[1]) == depth + 2 and _plain(option[2]) for option in options):
            return text
        if len(options) < MENU_MINIMUM:
            continue
        for flagged, members in groupby(options, key=lambda option: bool(option[3])):
            members = list(members)
            if flagged:
                shown.extend(option[0] for option in members)
                continue
            for start in range(0, len(members), MENU_PER_LINE):
                some = members[start:start + MENU_PER_LINE]
                shown.append(some[0][0] if len(some) == 1 else
                             some[0][1] + "- options " + " | ".join(f'{option[4]} "{option[2]}"' for option in some))
        at = end
    return "\n".join(shown) + "\n"


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))      # as an observation is written


def _regions_once(text):
    """An observation with its ordinary items as rows ``[role, name, region, fields?]``, the region null where it is the one
    directly above. A critical item stays whole, and the row after it names its region again."""
    try:
        observation = json.loads(text)
    except (ValueError, RecursionError):
        return text
    if (not isinstance(observation, dict) or observation.get("status") != "ok" or set(observation) - _OBSERVATION
            or _compact(observation) != text):
        return text
    budget, items = observation.get("budget"), observation.get("items")
    if not isinstance(budget, dict) or budget.get("chars") != len(text) or not isinstance(items, list):
        return text
    rows, above = [], None
    for item in items:
        if not (isinstance(item, dict) and not set(item) - _ITEM
                and all(isinstance(item.get(key), str) for key in ("role", "name", "region"))):
            return text
        if item.get("critical"):
            rows.append(item)
            above = None
            continue
        region = item["region"]
        fields = {key: field for key, field in item.items() if key not in ("role", "name", "region")}
        rows.append([item["role"], item["name"], None if region and region == above else region, *([fields] if fields else [])])
        above = region
    if all(isinstance(row, dict) for row in rows):
        return text
    del observation["items"]
    shorter = _compact({**observation, "budgetFor": "original", "arrayColumns": REGION_COLUMNS, "items": rows})
    return min(text, shorter, key=len)


def _page(command, text):
    """One command's output, shortened when it is a page tree or an observation that has a shorter form."""
    verb, words = command[0], {word.partition("=")[0] for word in command[1:]}
    if verb == "observe":
        return _regions_once(text)
    # A later changes-only answer names lines of the last --delta tree by number, so a --delta call keeps its lines. An
    # ordinary snapshot is never that base (tried with agent-browser 0.38.1), so its lines may be shown together.
    if verb != "snapshot" or words & {"--delta", "--full"}:
        return text
    once = _block_once(text) if words & {"--interactive", "-i"} and words & {"--selector", "-s"} else text
    return once if once != text else _options_together(text)


def browser_turn(arguments, value):
    answered = _answered(arguments, value)
    if answered is None:
        return None
    data = value["data"]
    pages = [(command, row, _page(command, row["stdout"])) for command, row in answered]
    kept = [{**row, "stdout": page} for _, row, page in pages]
    listed = [[index, _step(command), row["exit_code"], page] for index, (command, row, page) in enumerate(pages)]
    return min(({**value, "data": {"columns": COLUMNS, **data, "results": listed}},
                {**value, "data": {**data, "results": kept}}),          # a single short row is shorter as it was
               key=lambda answer: len(mcp_presentation.serialize(answer)))


FORMS = {BROWSER_OPERATION: browser_turn}
