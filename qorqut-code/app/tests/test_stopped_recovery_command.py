"""The portable recovery command on a module store that has no Overseer application, and the text of the command a
refused start names. Interrupted publications themselves are in ``test_stopped_publication_recovery.py``."""
from importlib import resources
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_agentic import AgenticLayer, cli

WHO = {"actor_id": "synthetic-agent", "actor_kind": "agent", "reason": "Synthetic", "source_refs": ["test"]}


class Interrupted(BaseException):
    """Ends the work where the hook stands, as a killed process would: nothing is handled or recorded."""


def interrupt(**_):
    raise Interrupted


def preferences():
    """A small change the catalog accepts: the packaged preferences package."""
    seed = resources.files("qorqut_agentic").joinpath("resources/defaults/user-preferences")
    return [{"op": "create", "path": "user-preferences/" + name, "content": seed.joinpath(name).read_text()}
            for name in ("agentic.yaml", "SKILL.md")]


class ModuleStoreWithoutOverseerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.root, self.state = self.folder / "authored", self.folder / "runtime"
        AgenticLayer.initialize(self.root, self.state, git_user={"name": "Test", "email": "test@example.invalid"})

    def command(self, operation, *options):
        done = subprocess.run([sys.executable, "-B", "-m", "qorqut_agentic", "--root", str(self.root), "--state",
                               str(self.state), *options],
                              input=json.dumps({"operation": operation, "arguments": {}}), capture_output=True,
                              text=True, timeout=120)
        return json.loads(done.stdout)

    def cut_off(self):
        layer = AgenticLayer.open(self.root, self.state)
        layer._ctx.hooks["after_journal"] = interrupt
        with self.assertRaises(Interrupted):
            layer.authoring.apply(WHO, preferences())

    def test_an_ordinary_read_without_the_new_options_still_works(self):
        done = subprocess.run([sys.executable, "-B", "-m", "qorqut_agentic", "--root", str(self.root), "--state",
                               str(self.state)], input=json.dumps({"operation": "catalog.list", "arguments": {}}),
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(json.loads(done.stdout)["ok"])

    @unittest.skipIf(os.name != "posix", "takes the lock the way a Unix host does")
    def test_the_lock_is_held_against_the_host_and_free_again_after_a_failed_command(self):
        import fcntl
        self.cut_off()
        lock = self.folder / "host.lock"
        lock.touch(mode=0o600)
        option = ("--instance-lock", str(lock))
        with open(lock, "r+") as host:
            fcntl.flock(host, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.command("lifecycle.recover", *option)["error"]["code"], "instance_in_use")
        (self.root / "user-preferences").mkdir(exist_ok=True)
        (self.root / "user-preferences/SKILL.md").write_text("Someone else's text.\n")
        # In this process, so that only the command's own closing can have freed the lock.
        stdin = SimpleNamespace(buffer=io.BytesIO(b'{"operation":"lifecycle.recover","arguments":{}}'))
        stdout = SimpleNamespace(buffer=io.BytesIO())
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout):
            code = cli.main(["--root", str(self.root), "--state", str(self.state), *option])
        answer = json.loads(stdout.buffer.getvalue())
        self.assertEqual((code, answer["error"]["code"], answer["message"]), (1, "recovery_conflict", cli.UNFINISHED))
        self.assertEqual(set(self.command("lifecycle.recover")), {"ok", "error"})    # without the options as before
        with open(lock, "r+") as host:
            fcntl.flock(host, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_status_and_recover_without_anything_pending_answer_as_before(self):
        self.assertEqual(self.command("lifecycle.recovery_status"),
                         {"ok": True, "result": {"required": False, "resolvable": True, "pending": []}})
        self.assertEqual(self.command("lifecycle.recover"),
                         {"ok": True, "result": {"recovered": False, "changes": [], "removed_temp_files": 0}})

    def test_an_interrupted_change_is_recovered_as_before_without_the_new_options(self):
        self.cut_off()
        status = self.command("lifecycle.recovery_status")["result"]
        self.assertEqual([item["kind"] for item in status["pending"]], ["apply"])
        result = self.command("lifecycle.recover")["result"]
        self.assertEqual(set(result), {"recovered", "changes", "removed_temp_files"})
        self.assertTrue(result["recovered"])
        for change in preferences():
            self.assertEqual((self.root / change["path"]).read_text(), change["content"])

    def test_with_nothing_pending_no_lock_is_taken_and_no_file_is_made(self):
        lock = self.folder / "host.lock"
        result = self.command("lifecycle.recover", "--instance-lock", str(lock))["result"]
        self.assertFalse(result["recovered"])
        self.assertEqual(result["message"], "Nothing needed to be finished; nothing was changed. Start Qorqbot again.")
        self.assertFalse(os.path.lexists(lock))


UNKNOWN = "00000000-0000-4000-8000-000000000000"
ONE_RECORD = "reads one stored record of its own kind, and this store has none"


class EveryCommandRunsTest(unittest.TestCase):
    """Every operation of the command through ``cli.main`` without the options for a publication, so that a name the
    command lacks cannot hide. The operations come from the module: a new one is covered by itself, and fails here until
    it is either refused as an invalid empty request or listed below."""

    # Only read, and answer with a small request.
    READS = {
        "catalog.list": {}, "catalog.validate": {},
        "catalog.read_entry": {"ref": "user-preferences/preferences"},
        "catalog.read_resource": {"package_id": "user-preferences", "path": "SKILL.md"},
        "history.status": {}, "history.diff": {}, "history.log": {},
        "changes.list": {}, "changes.cursor": {"consumer": "test"}, "changes.cursor_head": {},
        "changes.get": {"change_id": None},     # the change the set-up makes
        "workflows.list": {},
        "overseer.proposals.list": {}, "overseer.outside.list": {}, "overseer.deltas.list": {},
        "overseer.applications.list": {},
        "lifecycle.recovery_status": {}, "lifecycle.open": {},
    }
    # Only read, but cannot answer here. An unknown identifier must be looked for and not found.
    NOT_FOUND = {
        "workflows.get": ({"run_id": "no-such-run"}, ONE_RECORD),
        "tools.receipt": ({"invocation_id": "no-such-invocation"}, ONE_RECORD),
        "overseer.proposals.get": ({"id": UNKNOWN}, ONE_RECORD),
        "overseer.outside.get": ({"id": UNKNOWN}, ONE_RECORD),
        "overseer.deltas.get": ({"id": UNKNOWN}, ONE_RECORD),
        "overseer.coverage.get": ({"id": UNKNOWN}, ONE_RECORD),
        "overseer.materials.get": ({"id": UNKNOWN}, ONE_RECORD),
        "overseer.inputs.get": ({"id": UNKNOWN}, ONE_RECORD),
        "overseer.review.get_batch": ({"id": UNKNOWN}, ONE_RECORD),
        "overseer.applications.get": ({"id": UNKNOWN}, ONE_RECORD),
    }
    # Change something, or may, and have a small valid request. Every other operation is sent an empty request.
    WRITES = {"changes.scan": {}, "lifecycle.recover": {}, "lifecycle.initialize": {}}
    # Takes no arguments and a new store has nothing to migrate, so it gets one argument too many.
    REFUSED = {"lifecycle.migrate_state": {"unexpected": True}}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.root, self.state = self.folder / "authored", self.folder / "runtime"
        layer = AgenticLayer.initialize(self.root, self.state,
                                        git_user={"name": "Test", "email": "test@example.invalid"})
        layer.authoring.apply(WHO, preferences())
        layer.history.commit("Synthetic", author={"name": "Test", "email": "test@example.invalid"})
        self.change = layer.changes.list()["changes"][0]["change_id"]

    def run_main(self, operation, arguments):
        root, state = self.root, self.state
        if operation == "lifecycle.initialize":
            root, state = getattr(self, "new", (self.folder / "new-authored", self.folder / "new-runtime"))
        stdin = SimpleNamespace(buffer=io.BytesIO(json.dumps({"operation": operation, "arguments": arguments}).encode()))
        stdout = SimpleNamespace(buffer=io.BytesIO())
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout):
            code = cli.main(["--root", str(root), "--state", str(state)])
        return code, json.loads(stdout.buffer.getvalue())

    def test_every_operation(self):
        operations = set(cli.OPERATIONS) | cli.LIFECYCLE_OPERATIONS
        listed = [*self.READS, *self.NOT_FOUND, *self.WRITES, *self.REFUSED]
        self.assertEqual(len(listed), len(set(listed)), "an operation is listed twice")
        self.assertEqual(set(listed) - operations, set(), "a listed operation no longer exists")
        for operation in sorted(operations):
            with self.subTest(operation=operation):
                if operation in self.NOT_FOUND:
                    arguments, expected = self.NOT_FOUND[operation][0], "not_found"
                elif operation in self.READS or operation in self.WRITES:
                    arguments, expected = {**self.READS, **self.WRITES}[operation], None
                    if operation == "changes.get":
                        arguments = {"change_id": self.change}
                else:
                    arguments, expected = self.REFUSED.get(operation, {}), "invalid_request"
                code, answer = self.run_main(operation, arguments)
                found = None if answer["ok"] else answer["error"]["code"]
                self.assertEqual((code, found), (0 if expected is None else 1, expected), answer)

    def test_initialize_refuses_the_folders_of_an_installation(self):
        for number, sign in enumerate(("config/agentic-layer.json", "operations/.runtime/operations.sqlite3", None)):
            with self.subTest(sign):
                home = self.folder / f"home-{number}"
                (home / "operations/.runtime").mkdir(parents=True)
                (home / "config").mkdir()
                if sign:
                    (home / sign).write_text("{}")
                self.new = home / "operations/agentic", home / "operations/.runtime/agentic"
                code, answer = self.run_main("lifecycle.initialize", {})
                self.assertEqual((code, answer["ok"], self.new[0].exists()), (1, False, False) if sign else (0, True, True))
                if sign:
                    self.assertEqual(answer["error"]["code"], "installation_owned")
                    self.assertIn("./qorqbot restore", answer["error"]["message"])


class RecoveryCommandTextTest(unittest.TestCase):
    """What the command says for a package, a checkout and Windows. Running it is in the publication tests."""

    def command(self, sources, **options):
        from qorqut.agentic import recovery_command
        operations = Path("/srv/O'Brien's Qorqbot ü/operations")
        paths = SimpleNamespace(operations=operations, runtime=operations / ".runtime",
                                agentic_root=operations / "agentic", agentic_runtime=operations / ".runtime/agentic")
        with mock.patch.object(recovery_command, "_outside_installation", lambda: sources):
            return operations, recovery_command.recovery_command(paths, **options)

    def test_a_package_runs_isolated_with_every_path_quoted(self):
        operations, text = self.command([], windows=False)
        request, run = text.split(" | ")
        self.assertEqual(shlex.split(request),
                         ["printf", "%s\\n", '{"operation":"lifecycle.recover","arguments":{}}'])
        words = shlex.split(run)
        self.assertEqual(words[:5], [sys.executable, "-I", "-B", "-m", "qorqut_agentic"])
        options = dict(zip(words[5::2], words[6::2]))
        self.assertEqual(options["--root"], str(operations / "agentic"))
        self.assertEqual(options["--state"], str(operations / ".runtime/agentic"))
        self.assertEqual(options["--instance-lock"], str(operations / ".runtime/instance-lifetime.lock"))
        self.assertEqual(options["--overseer-worktrees"], str(operations / ".agentic-worktrees"))
        self.assertEqual(options["--overseer-states"], str(operations / ".runtime/agentic-worktrees"))
        # A full stop copied with the line must not turn the lock into another name.
        self.assertEqual(words[-2], "--overseer-states")
        self.assertNotIn("\n", text)

    def test_a_checkout_names_its_sources_and_keeps_the_current_folder_off_the_path(self):
        _, text = self.command(["/src one", "/src/two"], windows=False)
        words = shlex.split(text.split(" | ")[1])
        self.assertEqual(words[:4], ["env", "PYTHONPATH=/src one:/src/two", sys.executable, "-P"])

    def test_windows_text_is_powershell(self):
        operations, text = self.command(["C:\\src"], windows=True)
        self.assertTrue(text.startswith("$env:PYTHONPATH='C:\\src'; '{\"operation\":\"lifecycle.recover\","
                                        "\"arguments\":{}}' | & '"), text)
        quoted = str(operations / "agentic").replace("'", "''")
        self.assertIn(f"'--root' '{quoted}'", text)
        self.assertNotIn("\n", text)


if __name__ == "__main__":
    unittest.main()
