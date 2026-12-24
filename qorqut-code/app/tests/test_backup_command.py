"""The backup command (``qorqut.storage.backup``) and the place of the nightly backups (``config/backup.json``), on a real
installation with made-up content. The service is the real composition of ``test_backup_open_sessions``."""
import contextlib
import io
import json
import os
import sqlite3
import stat
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.bootstrap.initialize import owner_context
from qorqut.storage import backup, backup_notices, backup_place, installation_parts, maintenance_gate, recovery, recovery_admin
from qorqut.storage.maintenance_capture import _Run
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id

from installed_instance import own_built_ins
from test_backup_open_sessions import BackupCase


class Backups(BackupCase):
    # A built-in extension that once had instructions in the Agentic layer. A new installation has none of them, and the running
    # service has the extension loaded: a backup must not ask for them.
    KEEP = ("telegram",)

    def setUp(self):
        own_built_ins(self.addCleanup)
        super().setUp()
        self.export_stand_in()
        self.home = self.paths.instance_root
        self.disk = self.home.parent / "disk"
        self.disk.mkdir()
        self.configure('{"extensions": []}', "config/extensions.json")      # as a set-up leaves it

    def command(self, folder):
        """``(exit code, text)`` of the command in a shell with an open umask."""
        components = [item for name, place in self.paths.components.items() for item in ("--component", f"{name}={place}")]
        output, previous = io.StringIO(), os.umask(0o022)
        try:
            with contextlib.redirect_stdout(output):
                code = backup.main(["--instance-root", str(self.home), *components, "--to", str(folder)])
        finally:
            os.umask(previous)
        answer = json.loads(output.getvalue())
        return code, answer["result"]["text"] if answer["ok"] else answer["error"]["message"]

    def configure(self, text, name=backup_place.FILE):
        file = self.home / name
        file.parent.mkdir(mode=0o700, exist_ok=True)
        file.write_text(text)
        file.chmod(0o600)

    def place_told(self):
        return maintenance_gate.describe(self.paths).get("backup_place")

    def nightly(self, runtime):
        self.now += 60                                      # the card shows the newest failure
        generation = self.request(runtime, self.routine(runtime, "Nightly " + new_id()[:8]))
        state = self.try_once(runtime, generation)["state"]
        runtime.maintenance_capture.poll_once(_Run())       # the next look writes a refusal down for the card
        return generation, state

    def test_a_stopped_installation(self):
        runtime, folder = self.serve(), self.disk / "backups"
        self.assertIn("telegram", runtime.selection.ids)
        self.assertEqual(self.command(folder), (1, "Qorqbot is running. Stop it first, then make the backup."))
        made = runtime.application.invoke(owner_context(self.created["owner_principal_id"]), "notes_create",
                                          {"title": "A note", "body": "Made-up.\n"}, InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(made.status, "ok", made.error)
        self.assertTrue((self.paths.runtime / "context-search.sqlite3").is_file())
        self.assertTrue(runtime.stop().clean)
        (self.disk / "link").symlink_to(self.home / "logs")
        mixed = self.disk / "documents"
        mixed.mkdir()
        mixed.chmod(0o755)
        (mixed / "letter.txt").write_text("made-up")
        for chosen, text in (
                (self.home / "logs/backups", backup_place.INSIDE), (self.disk / "link/backups", backup_place.INSIDE),
                (self.disk / "not there/backups", f"The folder above {self.disk / 'not there/backups'} is not there. "
                                                  "Is the disk connected?"),
                (mixed, backup_place.ONLY_BACKUPS), (mixed / "letter.txt", backup_place.ONLY_BACKUPS)):
            with self.subTest(folder=chosen):
                self.assertEqual(self.command(chosen), (1, text))
        self.assertEqual(stat.S_IMODE(mixed.stat().st_mode), 0o755)
        self.assertEqual(sorted(path.name for path in self.disk.iterdir()), ["documents", "link"])

        reason = "There was not enough space."
        full = DomainError("backup_incomplete", "synthetic", details={"owner_message": reason})
        with mock.patch.object(recovery, "check_start", side_effect=full), \
                mock.patch.object(recovery.BackupStore, "_remember", side_effect=sqlite3.OperationalError("disk is full")):
            self.assertEqual(self.command(folder), (1, "The backup did not finish. " + reason))
        self.assertEqual(maintenance_gate.describe(self.paths)["state"], "open")

        (folder / ".incomplete-left").mkdir()
        code, text = self.command(folder)
        self.assertEqual(code, 0, text)
        made, = (path for path in folder.iterdir() if not path.name.startswith("."))
        self.assertTrue(text.startswith(f"The backup is made and checked: {made}\n{backup.SECRETS}\nNot in the backup, "), text)
        self.assertIn("\n- Sign-ins of your connections. ", text)
        self.assertNotIn("does not know", text)         # the service has run: its own files are all known
        self.assertTrue(text.endswith("\n" + backup_place.KEPT_INSIDE), text)
        saved = json.loads((made / "generation.json").read_text())
        self.assertEqual((saved["state"], saved["not_recognised"]), ("complete", []))
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(maintenance_gate.describe(self.paths)["state"], "open")

    def test_the_place_of_the_nightly_backups(self):
        self.configure('{"folder": "backups"}')
        runtime = self.serve()
        generation, state = self.nightly(runtime)
        self.assertEqual(state, "failed")
        self.assertIn(backup_place.WRONG, backup_notices.view(runtime)["notices"][0]["text"])
        self.assertFalse((self.paths.runtime / "backups" / generation).exists())
        self.assertEqual(self.place_told(), backup_place.WRONG)
        self.assertTrue(runtime.stop().clean)

        folder = self.disk / "nightly"
        self.configure(json.dumps({"folder": str(folder)}))
        self.assertEqual(self.place_told(), backup_place.NOT_THERE)
        runtime = self.serve()
        self.assertEqual(self.nightly(runtime)[1], "failed")
        self.assertIn(backup_place.NOT_THERE, backup_notices.view(runtime)["notices"][0]["text"])
        self.assertFalse(folder.exists())
        folder.mkdir()
        folder.chmod(0o755)
        (folder / "letter.txt").write_text("made-up")
        self.assertEqual(self.nightly(runtime)[1], "failed")
        self.assertIn(backup_place.ONLY_BACKUPS, backup_notices.view(runtime)["notices"][0]["text"])
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o755)
        (folder / "letter.txt").unlink()
        generation, state = self.nightly(runtime)
        self.assertEqual(state, "complete")
        self.assertEqual([path.name for path in folder.iterdir()], [generation])
        self.assertIsNone(self.place_told())

        (self.disk / "link").symlink_to(self.paths.runtime)
        for inside in (self.paths.runtime / "backups", self.disk / "link/backups", self.home / "backups"):
            self.configure(json.dumps({"folder": str(inside)}))
            self.assertEqual(self.place_told(), backup_place.KEPT_INSIDE)


class Words(unittest.TestCase):
    def test_every_part_has_a_name_the_owner_knows(self):
        self.assertEqual([part.name for part in (*installation_parts.SAVED, *installation_parts.LEFT_OUT) if not part.owner], [])

    def test_the_full_backup_answers_with_its_exit_code(self):
        config = SimpleNamespace(command_timeout_seconds=100)
        for action, ok, timeout in ((["create", new_id()], False, 1200.0), (["verify", new_id()], True, 1200.0), (["list"], True, 30.0)):
            with self.subTest(action=action[0]), contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.object(recovery_admin.RecoveryAdminConfig, "load", return_value=config), \
                    mock.patch.object(recovery_admin, "client_request", return_value={"ok": ok}) as asked:
                self.assertEqual(recovery_admin.main(["--instance-root", "/made-up", "--config", "/c", *action]), 0 if ok else 1)
                self.assertEqual(asked.call_args.kwargs, {"timeout": timeout})


if __name__ == "__main__":
    unittest.main()
