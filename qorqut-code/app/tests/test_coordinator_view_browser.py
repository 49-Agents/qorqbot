"""``coordinator_view.browser``: what Ordubashy in person reads of a ``browser_turn`` answer, the same facts said once."""
import copy
import json
import unittest

from qorqut.transport import coordinator_view
from qorqut.transport.coordinator_view.browser import browser_turn

DONE = "✓ Done\n"


def batch(*pairs):
    """A ``commands`` call and its answer, every command succeeded: ``pairs`` of (command, output)."""
    arguments = {"action": "command", "handle": "b0123456789ab", "commands": [command for command, _ in pairs]}
    rows = [{"command": command, "exit_code": 0, "stdout": stdout} for command, stdout in pairs]
    return arguments, {"status": "ok", "data": {"results": rows, "exit_code": 0,
                                                "action": {"action_id": "a-1", "state": "succeeded"}}}


def shown_output(command, stdout):
    """What stands for ``stdout`` in the answer to ``command``, run before a second command so that rows are listed."""
    shown = browser_turn(*batch((command, stdout), (["wait", "100"], DONE)))
    first = shown["data"]["results"][0]
    return first[3] if isinstance(first, list) else first["stdout"]


def menu(count, *, flagged=None, indent=""):
    lines = [f'{indent}- combobox "Country" [expanded=false, ref=e1]: Item 2']
    lines += [f'{indent}  - option "Item {n}" [{"selected, " if n == flagged else ""}ref=e{n + 10}]' for n in range(1, count + 1)]
    return "\n".join([*lines, f'{indent}- button "Save" [ref=e99]']) + "\n"


class CommandRowsTest(unittest.TestCase):
    def test_a_row_keeps_its_place_a_short_step_and_the_whole_output(self):
        words = [["tab-select", "t8"], ["click", "e12"], ["frame", "f1e3"], ["frame", "main"], ["get", "url"],
                 ["fill", "e3", "Ada"], ["type", "e5"], ["wait", "4000"]]
        arguments, value = batch(*[(command, f"out {index}\n{DONE}") for index, command in enumerate(words)])
        before = copy.deepcopy(value)
        shown = coordinator_view.shape("browser_turn", arguments, value)
        self.assertEqual(value, before)
        self.assertEqual(list(shown["data"]), ["columns", "results", "exit_code", "action"])
        self.assertEqual(shown["data"]["columns"], "index step exit_code stdout")
        # ``type e5`` types those two letters; it is not a ref.
        self.assertEqual([row[1] for row in shown["data"]["results"]],
                         ["tab-select t8", "click e12", "frame f1e3", "frame main", "get url", "fill e3", "type", "wait"])
        self.assertEqual([(row[0], row[2], row[3]) for row in shown["data"]["results"]],
                         [(index, 0, f"out {index}\n{DONE}") for index in range(len(words))])

    def test_an_answer_with_anything_else_to_say_keeps_its_form(self):
        pairs = [(["click", "e1"], DONE), (["click", "e2"], DONE)]
        changes = {
            "another command echoed": lambda a, v: v["data"]["results"][1].update(command=["click", "e3"]),
            "a command without a row": lambda a, v: v["data"]["results"].pop(),
            "a warning from the tool": lambda a, v: v["data"]["results"][0].update(stderr="note"),
            "cut output": lambda a, v: v["data"]["results"][0].update(truncated=True),
            "a failed command": lambda a, v: v["data"]["results"][1].update(exit_code=1),
            "a stopped run": lambda a, v: v["data"].update(stopped={"index": 1, "reason": "time_budget", "not_run": 1}),
            "an uncertain action": lambda a, v: v["data"]["action"].update(state="uncertain"),
            "an outcome in front": lambda a, v: v.update(browser_outcome={"status": "failed"}),
            "warnings": lambda a, v: v.update(warnings=["w"]),
            "an answer cut to size": lambda a, v: v.update(result_cut="cut"),
            "one command": lambda a, v: a.update(commands=None, command=["click", "e1"]),
        }
        for label, change in changes.items():
            with self.subTest(label):
                arguments, value = batch(*pairs)
                change(arguments, value)
                self.assertIs(coordinator_view.shape("browser_turn", arguments, value), value)


class LongMenuTest(unittest.TestCase):
    def test_plain_options_stand_six_to_a_line_and_a_flagged_one_keeps_its_own(self):
        shown = shown_output(["snapshot", "--interactive"], menu(10, flagged=8, indent="  "))
        self.assertEqual(shown.split("\n"), [
            '  - combobox "Country" [expanded=false, ref=e1]: Item 2',
            '    - options e11 "Item 1" | e12 "Item 2" | e13 "Item 3" | e14 "Item 4" | e15 "Item 5" | e16 "Item 6"',
            '    - option "Item 7" [ref=e17]',
            '    - option "Item 8" [selected, ref=e18]',
            '    - options e19 "Item 9" | e20 "Item 10"',
            '  - button "Save" [ref=e99]', ""])

    def test_only_a_page_tree_of_the_plain_shape_is_touched(self):
        tree = menu(8)
        self.assertNotEqual(shown_output(["snapshot"], tree), tree)
        for command in (["read"], ["eval", "1"], ["snapshot", "--delta"], ["snapshot", "-i", "--full"]):
            with self.subTest(command=command):
                self.assertEqual(shown_output(command, tree), tree)
        for label, other in {
            "five options": menu(5),
            "an open menu": tree.replace("expanded=false", "expanded=true"),
            "a ref twice": tree.replace("ref=e99", "ref=e11"),
            "an option with more to it": tree.replace("[ref=e14]", "[ref=e14]: four"),
            "a label that would end its item": tree.replace('"Item 4"', '"Item | 4"'),
            "a line that is no element": tree + "and more\n",
            "a cut tree": tree + "- generic [truncated]\n",
        }.items():
            with self.subTest(label):
                self.assertEqual(shown_output(["snapshot"], other), other)


class RepeatedBlockTest(unittest.TestCase):
    COMMAND = ["snapshot", "--interactive", "--selector", "main"]
    BLOCK = ('- button "Choose a file from this computer" [ref=e1]\n'
             '  - checkbox "Accept the terms of use" [checked=false, ref=e2]\n')
    REST = '- link "Help" [ref=e3]\n- button "Choose a file from this computer" [ref=e1]\n'

    def test_an_opening_block_that_follows_itself_is_said_once(self):
        self.assertEqual(shown_output(self.COMMAND, self.BLOCK * 3 + self.REST),
                         self.BLOCK + "[First 2 lines repeated 2 more times verbatim: same refs, same controls]\n" + self.REST)
        self.assertEqual(shown_output(["snapshot", "-i", "-s", "main"], self.BLOCK * 2),
                         self.BLOCK + "[First 2 lines repeated 1 more time verbatim: same refs, same controls]\n")

    def test_only_exact_copies_of_distinct_controls_in_an_interactive_selector_snapshot(self):
        for label, command, tree in (
            ("another indentation", self.COMMAND, self.BLOCK + self.BLOCK.replace("  - checkbox", "- checkbox")),
            ("a changed state", self.COMMAND, self.BLOCK + self.BLOCK.replace("false", "true")),
            ("a ref twice in the block", self.COMMAND, (self.BLOCK + '- link "Help" [ref=e2]\n') * 2),
            ("a line without a ref", self.COMMAND, self.BLOCK * 2 + "- generic\n"),
            ("no selector", ["snapshot", "--interactive"], self.BLOCK * 2),
            ("changes only asked for", [*self.COMMAND, "--delta"], self.BLOCK * 2),
        ):
            with self.subTest(label):
                self.assertEqual(shown_output(command, tree), tree)


def observation(items, **more):
    """An observation as ``observe`` writes it, with its own length in the budget."""
    value = {"status": "ok", "mode": "overview", "observation": "observation-1.yml", "page": {"url": "", "title": ""},
             "items": items, "offset": 0, "omitted": 0, "excluded": 0, "total": len(items), "evidence": "observation-1.yml",
             "budget": {"maxChars": 6000, "chars": 0, "estimatedTokens": 0, "estimator": "ceil(chars/4)"}, **more}
    for _ in range(4):
        value["budget"]["chars"] = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def button(number, region, **state):
    return {"ref": f"e{number}", "role": "button", "name": f"Control {number}", "region": region, **state}


class ObservationTest(unittest.TestCase):
    ALERT = {"role": "alert", "name": "Not saved", "region": "main", "critical": True}

    def test_ordinary_items_are_rows_and_a_region_is_named_once_while_it_repeats(self):
        items = [button(1, "main / form", expanded="false, ref=e1"), button(2, "main / form"), self.ALERT,
                 button(3, "main / form", value=""), button(4, "", disabled=False), button(5, ""),
                 {"role": "statictext", "name": "Ünïcode", "region": ""}]
        shown = json.loads(shown_output(["observe", "overview"], observation(items)))
        self.assertEqual(shown["budgetFor"], "original")
        self.assertEqual(shown["arrayColumns"], "role name region fields? | null region repeats above | refs may occur in state strings")
        self.assertEqual(shown["items"], [
            ["button", "Control 1", "main / form", {"ref": "e1", "expanded": "false, ref=e1"}],
            ["button", "Control 2", None, {"ref": "e2"}],
            self.ALERT,
            ["button", "Control 3", "main / form", {"ref": "e3", "value": ""}],
            ["button", "Control 4", "", {"ref": "e4", "disabled": False}],
            ["button", "Control 5", "", {"ref": "e5"}],
            ["statictext", "Ünïcode", ""]])

    def test_an_observation_that_left_critical_items_out_or_is_not_as_written_stays(self):
        items = [button(number, "main / form") for number in range(1, 9)]
        whole = observation(items)
        self.assertNotEqual(shown_output(["observe", "overview"], whole), whole)
        for label, text in (("critical items left out", observation(items, next=8, critical_omitted=2)),
                            ("a field nobody knows", observation([*items, {**button(9, ""), "level": 1}])),
                            ("rewritten", whole.replace('"offset":0', '"offset": 0')),
                            ("not an observation", "Observation failed")):
            with self.subTest(label):
                self.assertEqual(shown_output(["observe", "overview"], text), text)
        self.assertEqual(shown_output(["eval", "page"], whole), whole)


if __name__ == "__main__":
    unittest.main()
