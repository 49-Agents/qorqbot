"""Every background write unit carries a name, so the storage log says which job held the database.

``Database.transaction`` and ``write_if_needed`` write the unit's ``operation`` into the ``storage_transaction`` line,
and a read inside ``Database.observe`` writes that name; a call that passes neither is counted as ``unlabelled``
together with every other unnamed unit, so a slow one cannot be traced to the job that ran it. The calls below run on
their own timers rather than inside a request; each file is read here as source, so a unit left unnamed inside one of
these functions fails this test, and one slow unit each way proves the name reaches the log line. Request paths keep
their unnamed units on purpose: their own request id already says which request a slow line came from.
"""

import ast
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest

from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut_operations.storage import database as storage
from qorqut_operations.storage.database import Database

CODE = Path(__file__).resolve().parents[2]
NAME = re.compile(r"[a-z_.]{1,100}")
UNIT_CALLS = {"transaction", "write_if_needed"}

# (file under the code directory, function, the unit names its calls must pass)
LABELLED = (
    ("app/qorqut/agents/activity.py", "sample", {"agents_activity.sample"}),
    ("qorqut-operations/qorqut_operations/inbox/dispatch.py", "tick", {"inbox_dispatch.deliver_record"}),
    ("app/qorqut/mail_engine/arrivals.py", "_write", {"mail_arrivals.write"}),
    ("qorqut-context/qorqut_context/integration/usage/collector.py", "_page", {"usage_collector.page"}),
    ("qorqut-context/qorqut_context/integration/usage/collector.py", "_save_unavailable", {"usage_collector.unavailable"}),
    ("qorqut-operations/qorqut_operations/signoffs/applying.py", "_record_failure", {"signoffs_apply.record_failure"}),
    ("qorqut-operations/qorqut_operations/signoffs/applying.py", "_run_claimed", {"signoffs_apply.run_claimed"}),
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


def database_attribute(call: ast.Call, attribute: str) -> bool:
    """Whether the call is ``<something>.database.<attribute>(...)``."""
    return (isinstance(call.func, ast.Attribute) and call.func.attr == attribute
            and isinstance(call.func.value, ast.Attribute) and call.func.value.attr.endswith("database"))


# Helpers that open one unit under the name they are given last.
NAMING_HELPERS = {"reads", "writes", "writing", "_reads", "_reading"}


def helper_unit(call: ast.Call) -> bool:
    """Whether the call opens a unit through one of those helpers."""
    return (call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", None)) in NAMING_HELPERS


def unnamed(call: ast.Call) -> bool:
    """Whether this is a unit call the log would put in the ``unlabelled`` bucket."""
    if database_attribute(call, "read"):
        return True                      # a read is named only by an enclosing ``observe``
    return database_attribute(call, "transaction") or database_attribute(call, "write_if_needed")


# The host's timed work: every unit these functions open must carry a name, so the storage log says which background
# pass held the database. Functions rather than whole files, because the same files also serve request paths.
BACKGROUND = {
    "app/qorqut/native_chat/service.py": {"run_once", "undeliver_ineligible", "observe", "_apply_blocked", "finish_ended"},
    "app/qorqut/native_chat/nudges.py": {"run_once", "reconcile_reservations", "step", "_carries_message",
                                         "recovery_notice", "status"},
    "app/qorqut/native_chat/compaction.py": {"replaces_client", "_step", "_resume_opening", "_watch", "_asked",
                                             "_replace", "_opening", "_left_alone"},
    "app/qorqut/native_chat/fresh_runs.py": {"_step", "_began", "_start", "_close", "_end"},
    "app/qorqut/agents/attention_delivery.py": {"send_due"},
    "app/qorqut/agents/activity.py": {"sample"},
    "app/qorqut/extension_hooks.py": {"send_due"},
    "app/qorqut/overseer/retention_drain.py": {"step", "_event", "_native", "_signoff", "_task"},
    "app/qorqut/background/learnings.py": {"snapshots", "run"},
    "app/qorqut/background/repository.py": {"repository_status"},
    "app/qorqut/experience/runs.py": {"kickoff"},
    "app/qorqut/workflow_runs/runs.py": {"_start_engine_runs", "_settle_engine_runs"},
    "app/qorqut/trace/indexer.py": {"_captures", "_directory", "_native_path", "execute"},
}
# The history snapshot reads every exported row on its own observer thread.
HISTORY_READ = "qorqut-operations/qorqut_operations/history_exports/_service.py"


def read_names(node: ast.AST) -> set:
    """The names a label in this ``with`` gives the reads beside it: ``observe(name)`` or ``labelled(db, name)``."""
    names = set()
    if isinstance(node, ast.With):
        for item in node.items:
            call = item.context_expr
            if not isinstance(call, ast.Call):
                continue
            if database_attribute(call, "observe"):
                value = call.args[0] if call.args else None
            elif isinstance(call.func, ast.Name) and call.func.id == "labelled" and len(call.args) > 1:
                value = call.args[1]
            else:
                continue
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                names.add(value.value)
    return names


class BackgroundUnitLabelTest(unittest.TestCase):
    """No unit of the host's timed work reaches the log unnamed."""

    def test_every_background_unit_is_named(self):
        covered, unlabelled, missing = 0, [], []
        for relative, functions in BACKGROUND.items():
            path = CODE / relative
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            found = set()
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name not in functions:
                    continue
                found.add(node.name)
                for inner in ast.walk(node):
                    if isinstance(inner, ast.With):
                        reads = [item.context_expr for item in inner.items
                                 if isinstance(item.context_expr, ast.Call)
                                 and database_attribute(item.context_expr, "read")]
                        if not reads:
                            continue
                        covered += len(reads)
                        if not read_names(inner):
                            unlabelled.append(f"{relative}:{inner.lineno} read without observe")
                    elif isinstance(inner, ast.Call) and (database_attribute(inner, "transaction")
                                                          or database_attribute(inner, "write_if_needed")):
                        covered += 1
                        if operation(inner) is None:
                            unlabelled.append(f"{relative}:{inner.lineno} {inner.func.attr} without operation")
                    elif isinstance(inner, ast.Call) and helper_unit(inner):
                        covered += 1
                        name = inner.args[-1] if inner.args else None
                        if not (isinstance(name, ast.JoinedStr) or isinstance(name, ast.Constant) and isinstance(name.value, str)):
                            unlabelled.append(f"{relative}:{inner.lineno} {ast.unparse(inner.func)} without a name")
            # A renamed function would otherwise drop out of this test without a word.
            missing.extend(f"{relative}:{name}" for name in sorted(functions - found))
        self.assertEqual(missing, [], "these functions are no longer there to be read")
        self.assertGreaterEqual(covered, 50, "the walk lost the units it is meant to read")
        self.assertEqual(unlabelled, [])

    def test_the_history_snapshot_read_is_named(self):
        path = CODE / HISTORY_READ
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        names = set()
        for node in ast.walk(tree):
            names |= read_names(node)
        self.assertIn("history.snapshot_read", names)


class SlowUnitLogTest(unittest.TestCase):
    """A slow unit's log line carries the name the unit was given, for a read and for a write."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "operations.sqlite3"
        self.db = Database(self.path, assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        storage._SLOW_UNIT_LAST_WARNED_AT.clear()
        self.addCleanup(storage._SLOW_UNIT_LAST_WARNED_AT.clear)

    def slow_read(self, uow):
        time.sleep(0.3)

    def test_a_slow_read_reports_the_observed_name(self):
        with self.assertLogs(storage.LOGGER, level="WARNING") as logs:
            with self.db.observe("host.units.slow_read"):
                with self.db.read() as uow:
                    self.slow_read(uow)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("operation=host.units.slow_read", logs.output[0])

    def test_a_slow_write_reports_its_operation(self):
        with self.assertLogs(storage.LOGGER, level="WARNING") as logs:
            with self.db.transaction(operation="host.units.slow_write") as uow:
                time.sleep(0.3)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("operation=host.units.slow_write", logs.output[0])

    def test_an_unnamed_unit_still_reads_as_unlabelled(self):
        with self.assertLogs(storage.LOGGER, level="WARNING") as logs:
            with self.db.read() as uow:
                self.slow_read(uow)
        self.assertIn("operation=unlabelled", logs.output[0])

    def test_a_unit_that_waited_a_second_names_the_holder(self):
        entered = threading.Event()

        def hold():
            with self.db.transaction(operation="host.units.holder") as uow:
                entered.set()
                time.sleep(1.05)

        holder = threading.Thread(target=hold)
        holder.start()
        self.addCleanup(holder.join, 5)
        self.assertTrue(entered.wait(5), "the holder never opened its unit")
        with self.assertLogs(storage.LOGGER, level="WARNING") as logs:
            with self.db.transaction(operation="host.units.waiter") as uow:
                uow.connection.execute("SELECT 1")
        holder.join(5)
        waited = [line for line in logs.output if "operation=host.units.waiter" in line]
        self.assertEqual(len(waited), 1, logs.output)
        self.assertIn("holder=host.units.holder", waited[0])

    def test_a_short_wait_names_no_holder(self):
        with self.assertLogs(storage.LOGGER, level="WARNING") as logs:
            with self.db.transaction(operation="host.units.quick") as uow:
                time.sleep(0.3)
        self.assertNotIn("holder=", logs.output[0])

    def test_a_unit_that_waited_a_second_names_an_optimistic_holder(self):
        # ``write_if_needed`` opens without the writer and takes it at its first write, so it names itself from that
        # moment: the line after the write lets the connection see it, then the unit keeps the writer for a second.
        with self.db.transaction() as uow:
            uow.connection.execute("CREATE TABLE holder_probe(value TEXT)")
        entered = threading.Event()

        def body(uow):
            uow.connection.execute("INSERT INTO holder_probe(value) VALUES('x')")
            uow.connection.execute("SELECT 1")
            entered.set()
            time.sleep(1.05)

        def write():
            self.db.write_if_needed(body, operation="host.units.optimistic")

        writer = threading.Thread(target=write)
        writer.start()
        self.addCleanup(writer.join, 5)
        self.assertTrue(entered.wait(5), "the optimistic unit never wrote")
        with self.assertLogs(storage.LOGGER, level="WARNING") as logs:
            with self.db.transaction(operation="host.units.behind") as uow:
                uow.connection.execute("SELECT 1")
        writer.join(5)
        waited = [line for line in logs.output if "operation=host.units.behind" in line]
        self.assertEqual(len(waited), 1, logs.output)
        self.assertIn("holder=host.units.optimistic", waited[0])

    def test_a_labelled_unit_inside_an_observation_keeps_the_outer_name_and_ids(self):
        request_id = "9b2f1c40-4c1e-4d0e-9a4e-3f7d2c5b1a11"
        with self.assertLogs(storage.LOGGER, level="WARNING") as logs:
            with self.db.observe("outer.op", request_id=request_id):
                with storage.labelled(self.db, "host.units.inner_label"), self.db.read() as uow:
                    self.slow_read(uow)
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("operation=outer.op", logs.output[0])
        self.assertIn("request_id=" + request_id, logs.output[0])

    def test_a_labelled_unit_outside_an_observation_carries_its_own_name(self):
        with self.assertLogs(storage.LOGGER, level="WARNING") as logs:
            with storage.labelled(self.db, "host.units.own_label"), self.db.read() as uow:
                self.slow_read(uow)
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("operation=host.units.own_label", logs.output[0])
        self.assertIn("request_id=None", logs.output[0])


if __name__ == "__main__":
    unittest.main()