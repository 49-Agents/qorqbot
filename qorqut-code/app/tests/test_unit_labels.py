"""Every background write unit carries a name, so the storage log says which job held the database.

``Database.transaction`` and ``write_if_needed`` write the unit's ``operation`` into the ``storage_transaction`` line.
A call that passes none is counted as ``unlabelled`` together with every other unnamed unit, so a slow one cannot be
traced to the job that ran it. The calls below run on their own timers rather than inside a request; each file is read
here as source, so a unit left unnamed inside one of these functions fails this test.
"""

import ast
from pathlib import Path
import re
import unittest

CODE = Path(__file__).resolve().parents[2]
NAME = re.compile(r"[a-z_.]{1,100}")
UNIT_CALLS = {"transaction", "write_if_needed"}

# (file under the code directory, function, the unit names its calls must pass)
LABELLED = (
    ("app/qorqut/agents/activity.py", "sample", {"agents_activity.sample"}),
    ("app/qorqut/agents/terminal_control.py", "_tick", {"terminal_control.tick_claim", "terminal_control.tick_settle"}),
    ("qorqut-operations/qorqut_operations/inbox/dispatch.py", "_tick", {"inbox_dispatch.tick"}),
    ("qorqut-operations/qorqut_operations/inbox/dispatch.py", "_deliver",
     {"inbox_dispatch.deliver_record", "inbox_dispatch.deliver_settle"}),
    ("app/qorqut/mail_engine/arrivals.py", "_write", {"mail_arrivals.write"}),
    ("qorqut-context/qorqut_context/integration/usage/collector.py", "_page", {"usage_collector.page"}),
    ("qorqut-context/qorqut_context/integration/usage/collector.py", "_unavailable", {"usage_collector.unavailable"}),
    ("qorqut-operations/qorqut_operations/signoffs/service.py", "_record_failure", {"signoffs_apply.record_failure"}),
    ("qorqut-operations/qorqut_operations/signoffs/service.py", "_run_claimed", {"signoffs_apply.run_claimed"}),
)


def function(tree: ast.AST, name: str):
    """The one function of that name in the parsed file."""
    found = [node for node in ast.walk(tree)
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name]
    if len(found) != 1:
        raise AssertionError(f"{name}: expected one function definition, found {len(found)}")
    return found[0]


def units(node: ast.AST):
    """The ``.transaction(...)`` and ``.write_if_needed(...)`` calls anywhere in the function."""
    return [call for call in ast.walk(node) if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute) and call.func.attr in UNIT_CALLS]


def operation(call: ast.Call):
    """The ``operation=`` value of the call, or ``None`` when it passes none."""
    for keyword in call.keywords:
        if keyword.arg == "operation":
            return keyword.value
    return None


class UnitLabelTest(unittest.TestCase):
    def test_every_background_unit_is_labelled(self):
        for relative, name, expected in LABELLED:
            with self.subTest(file=relative, function=name):
                path = CODE / relative
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                calls = units(function(tree, name))
                self.assertTrue(calls, f"{name} opens no write unit")
                given = set()
                for call in calls:
                    value = operation(call)
                    self.assertIsInstance(value, ast.Constant, f"{name} line {call.lineno}: no operation given")
                    self.assertIsInstance(value.value, str, f"{name} line {call.lineno}: the operation is not a string")
                    self.assertRegex(value.value, NAME)
                    given.add(value.value)
                self.assertEqual(given, expected, f"{name} line {calls[0].lineno}")


if __name__ == "__main__":
    unittest.main()