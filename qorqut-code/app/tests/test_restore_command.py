"""The restore command (``qorqut.storage.restore``) on a real seeded installation with made-up content.

Each case loses the installation, or only its ``operations`` folder, runs the command itself and opens the result as a start
does. No service is started. restic is replaced by a stand-in that keeps plain copies."""
import contextlib
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from qorqut.agentic import copy_identity
from qorqut.agentic.provisioning import apply as provision, plan as provision_plan
from qorqut.bootstrap.initialize import owner_context
from qorqut.extensions import NO_EXTENSIONS
from qorqut.storage import full_recovery, installation_parts, maintenance_gate, restore, safe_start
from qorqut.storage.recovery import BackupStore
from qorqut_operations.contracts import InvocationOptions, new_id

from installed_instance import own_built_ins, quiesced
from test_installation_parts import LocalTransport
from test_restored_identity import longer_bootstrap, update
from test_safe_start import assembled, close

REPOSITORY = Path(__file__).resolve().parents[3]
PRIVACY = b'{"version": 1, "chats": [{"chat_id": "1@synthetic", "aliases": [], "mode": "hidden", "name": "One"}]}'
OTHER = PRIVACY.replace(b"One", b"Two")
DOWNLOAD = "operations/agents/{}/downloads/whatsapp/note.txt"
LINK = "operations/expert-agents/work/class/session/outside"


def write(path, body):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(body)
    path.chmod(0o600)


class RestoreCommand(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from instance_template import _paths, export_copy, seeded_instance
        own_built_ins(cls.addClassCleanup)
        folder = tempfile.TemporaryDirectory(prefix="restore-", ignore_cleanup_errors=True)
        cls.addClassCleanup(folder.cleanup)
        cls.base, cls.turn = Path(folder.name).resolve(), itertools.count()
        commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"], check=True, capture_output=True,
                                text=True).stdout.strip()
        first = export_copy(REPOSITORY, commit, cls.base / "first")
        cls.releases = [first]
        for number, name in enumerate(("second", "third")):
            shutil.copytree(cls.releases[-1], cls.base / name, symlinks=True)
            longer_bootstrap(cls.base / name, f"\nSynthetic guidance {number}.\n".encode())
            cls.releases.append(cls.base / name)
        cls.home = cls.base / "instance"
        cls.paths, seeded = seeded_instance(cls.home, first, repository=REPOSITORY, commit=commit, source_export=first)
        write(cls.home / "config/extensions.json", b'{"extensions": []}\n')
        write(cls.home / "config/owner-token", b"synthetic-old-token")
        provision(cls.paths)
        if not cls.paths.context.exists():
            from qorqut.bootstrap.context_repository import provision_context_repository
            provision_context_repository(cls.paths)
        runtime = assembled(cls.paths)  # makes the extensions' tables
        with runtime.owned_preparation():
            made = runtime.application.invoke(owner_context(seeded["owner_principal_id"]), "notes_create",
                                              {"title": "A note", "body": "Synthetic.\n"}, InvocationOptions(idempotency_key="note"))
            assert made.status == "ok", made.to_dict()
        close(runtime)
        cls.download = DOWNLOAD.format(seeded["coordinator_id"])
        write(cls.home / cls.download, b"made-up file\n")
        write(cls.home / installation_parts.PRIVACY, PRIVACY)
        write(cls.home / "extensions/demo/closed/file", b"synthetic\n")
        (cls.home / "extensions/demo/closed").chmod(0o500)
        (cls.home / LINK).parent.mkdir(mode=0o700, parents=True)
        (cls.home / LINK).symlink_to("/nowhere/synthetic")
        cls.transport = LocalTransport(cls.base / "held")
        cls.kept = {"new": cls.keep()}
        update(cls.paths, cls.releases[1])
        cls.paths = _paths(cls.home, cls.releases[1])
        cls.kept["updated"] = cls.keep()

    @classmethod
    def keep(cls):
        """A plain copy of the stopped installation, then both backups of it."""
        number = next(cls.turn)
        copy = cls.base / f"copy-{number}"
        shutil.copytree(cls.home, copy / "instance", symlinks=True)
        runtime, backup_id = assembled(cls.paths), new_id()
        try:
            store = BackupStore(runtime.database, cls.paths, cls.base / "backups", extensions=NO_EXTENSIONS)
            quiesced(runtime.database, cls.paths, lambda proof: store.create(backup_id, barrier=proof))
            if number == 0:
                cls.full_backup(runtime.database)
        finally:
            close(runtime)
        return {"copy": copy, "backup": backup_id, "paths": cls.paths}

    @classmethod
    def full_backup(cls, database):
        write(cls.base / "password", b"synthetic\n")
        write(cls.base / "restic", b"#!/bin/false\n")        # never run
        (cls.base / "restic").chmod(0o700)
        digest = hashlib.sha256((cls.base / "restic").read_bytes()).hexdigest()
        config = {"schema_version": 1, "operations_root": str(cls.paths.operations), "socket_path": str(cls.base / "run/socket"),
                  "repository": str(cls.base / "repository"), "password_file": str(cls.base / "password"),
                  "authority_staging": str(cls.base / "staging"), "owner_uid": os.getuid(), "initialize_repository": True,
                  "restic": {"executable": str(cls.base / "restic"), "sha256": digest, "command_timeout_seconds": 60},
                  "retention": {"daily": 7, "weekly": 4}}
        write(cls.base / "recovery.json", json.dumps(config).encode())
        cls.full_id = new_id()
        with cls.stand_in():
            store = restore.configured_store(
                database, restore.RecoveryAdminConfig.load(cls.base / "recovery.json", paths=cls.paths), extensions=NO_EXTENSIONS)
            quiesced(database, cls.paths, lambda proof: store.create(cls.full_id, quiescence=contextlib.nullcontext(proof)))

    @classmethod
    def stand_in(cls):
        return mock.patch.object(full_recovery, "_Restic", lambda *_, **__: cls.transport)

    def lose(self, *, whole=True, kept="updated"):
        """The loss. The lost folders stay beside, so that no new folder gets their file numbers."""
        self.paths = self.kept[kept]["paths"]
        if self.home.exists():
            self.home.rename(self.base / f"lost-{next(self.turn)}")
        if not whole:
            shutil.copytree(self.kept[kept]["copy"] / "instance", self.home, symlinks=True)
            (self.home / "operations").rename(self.base / f"lost-{next(self.turn)}")

    def call(self, *arguments):
        components = [item for name, place in self.paths.components.items() for item in ("--component", f"{name}={place}")]
        output, previous = io.StringIO(), os.umask(0o022)
        try:
            with contextlib.redirect_stdout(output):
                status = restore.main(["--instance-root", str(self.home), *components, *map(str, arguments)])
        finally:
            os.umask(previous)
        answer = json.loads(output.getvalue())
        self.assertEqual(status, 0 if answer["ok"] else 1)
        return answer

    def restored(self, *arguments):
        answer = self.call(*arguments, restore.OPTION)
        self.assertTrue(answer["ok"], answer)
        return answer["result"]

    def refused(self, code, *arguments):
        answer = self.call(*arguments, restore.OPTION)
        self.assertFalse(answer["ok"], answer)
        self.assertEqual(answer["error"]["code"], code, answer)
        return answer["error"]["message"]

    def opens(self):
        """The gate opens with its own command, and the runtime assembles as for a start."""
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            maintenance_gate.main(["--instance-root", str(self.home), "--extensions-config",
                                   str(self.home / "config/extensions.json"), "open"])
        self.assertEqual(json.loads(output.getvalue()).get("result", {}).get("state"), "opened", output.getvalue())
        close(assembled(self.paths))
        self.assertEqual((self.home / self.download).read_bytes(), b"made-up file\n")
        self.assertEqual(os.readlink(self.home / LINK), "/nowhere/synthetic")
        self.assertEqual(list(self.home.glob(".restore-*")) + list(self.paths.runtime.glob("restore-*")), [])

    def receipt(self):
        return self.home / "config" / copy_identity.RECEIPT

    def from_backup(self, kept="updated"):
        return "--from", self.base / "backups", "--backup", self.kept[kept]["backup"]

    def test_nightly_backup_after_the_loss_of_everything(self):
        self.lose(kept="new")
        listed = self.call("--from", self.base / "backups", "--list")["result"]
        self.assertEqual({row["id"] for row in listed["backups"]}, {self.kept["new"]["backup"], self.kept["updated"]["backup"]})
        checked = self.call(*self.from_backup("new"), "--check-only")["result"]
        self.assertEqual((checked["state"], checked["complete"]), ("checked", True))
        asked = self.call(*self.from_backup("new"))["result"]
        self.assertEqual(asked["state"], "not_restored")
        self.assertIn(restore.BOTH, asked["text"])
        self.assertIn(restore.OPTION, asked["text"])
        self.assertFalse(self.home.exists())

        result = self.restored(*self.from_backup("new"))
        self.assertTrue(result["new_owner_token"])
        self.assertEqual((result["replaced"], result["kept_private"]), ([], []))
        self.assertIn("All agents are off. Write to an agent to turn it on again. The Watcher takes no message: press Turn on "
                      "in its view.", result["text"])
        self.assertIn("Check them if you changed them later.", result["text"])
        self.assertIn("- Sign-ins of your connections. Connect each one again.", result["text"])
        self.assertEqual((self.home / "extensions/demo/closed").stat().st_mode & 0o777, 0o500)
        self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
        self.assertFalse(self.receipt().exists())
        # The Overseer works in these; a backup leaves them out, and only a set-up or this command makes them.
        self.assertEqual({item["state"] for item in provision_plan(self.paths)["items"]}, {"ready"})
        self.opens()

    def test_a_backup_that_was_cut_off_is_not_listed(self):
        cut = self.base / "backups" / f"{restore.maintenance_gate.UNFINISHED_COPY}{self.kept['new']['backup']}-1"
        cut.mkdir()
        self.addCleanup(shutil.rmtree, cut)
        # ``generation.json`` is written before the backup is verified and gets its name.
        shutil.copy(self.base / "backups" / self.kept["new"]["backup"] / "generation.json", cut)
        listed = self.call("--from", self.base / "backups", "--list")["result"]["backups"]
        self.assertEqual(sorted(row["id"] for row in listed), sorted(row["backup"] for row in self.kept.values()))

    def test_nightly_backup_after_the_loss_of_operations_and_the_next_update(self):
        self.lose(whole=False)
        write(self.receipt(), b'{"synthetic": "a receipt of other folders"}')
        write(self.home / "config/extension-change.json", b"{}")
        write(self.home / "config/operational-timezone", b"Europe/Berlin\n")      # not in the backup: it stays
        write(self.home / "extensions/demo/closed-later", b"newer\n")
        write(self.home / installation_parts.PRIVACY, OTHER)
        result = self.restored(*self.from_backup())
        self.assertEqual(result["replaced"], ["config/extension-change.json", "config/" + copy_identity.RECEIPT, "extensions/demo"])
        aside = self.home / restore.ASIDE / self.kept["updated"]["backup"]
        self.assertEqual((aside / "extensions/demo/closed-later").read_bytes(), b"newer\n")
        self.assertEqual((self.home / "config/owner-token").read_bytes(), b"synthetic-old-token")
        self.assertEqual((self.home / "config/operational-timezone").read_bytes(), b"Europe/Berlin\n")
        self.assertEqual((self.home / installation_parts.PRIVACY).read_bytes(), OTHER)
        self.assertIn("Your present WhatsApp chat privacy choices were kept.", result["text"])
        self.assertIn('"nodes"', self.receipt().read_text())
        self.opens()
        update(self.paths, self.releases[2])        # a later instruction update finds the rights it needs

    def test_plain_copy(self):
        for kept, has_receipt in (("new", False), ("updated", True)):
            with self.subTest(kept):
                self.lose(kept=kept)
                copy = self.kept[kept]["copy"]
                write(copy / "instance/config" / copy_identity.RECEIPT, b'{"synthetic": "a receipt of other folders"}')
                write(copy / "instance/home/claude/file", b"synthetic\n")
                (copy / "instance/home/claude/link").symlink_to("file")
                self.assertEqual(self.call("--copy", copy)["result"]["state"], "not_restored")
                self.assertFalse(self.home.exists())
                result = self.restored("--copy", copy)
                self.assertEqual(result["replaced"], ["config/" + copy_identity.RECEIPT])
                self.assertEqual(os.readlink(self.home / "home/claude/link"), "file")
                self.assertFalse(result["new_owner_token"])
                self.assertEqual(self.receipt().exists(), has_receipt)
                self.opens()

    def test_a_copy_with_a_document_that_was_changed_outside_qorqbot(self):
        self.lose()
        copy = self.base / f"copy-{next(self.turn)}"
        shutil.copytree(self.kept["updated"]["copy"] / "instance", copy, symlinks=True)
        with contextlib.closing(sqlite3.connect(copy / self.paths.database.relative_to(self.home))) as connection:
            path, = connection.execute("SELECT path FROM documents WHERE json_extract(metadata_json,'$.title')='A note'").fetchone()
        note, = (copy / "operations").glob("**/" + path)
        note.write_bytes(note.read_bytes() + b"Changed in another editor.\n")
        said = 'The document "A note" in the copy differs from the version that Qorqbot saved.'
        for arguments in (("--check-only",), ()):
            self.assertIn(said, self.call("--copy", copy, *arguments)["result"]["text"])
        self.assertFalse(self.home.exists())
        self.assertIn(said, self.restored("--copy", copy)["text"])
        self.assertEqual((self.home / note.relative_to(copy)).read_bytes(), note.read_bytes())
        self.opens()
        self.assertTrue(restore._changed_text(["One", "Two"]).endswith("All of them:\n- One\n- Two"))

    def test_a_copy_of_a_running_qorqbot_or_with_a_link_is_refused(self):
        self.lose()
        copy = self.base / f"copy-{next(self.turn)}"
        shutil.copytree(self.kept["updated"]["copy"] / "instance", copy, symlinks=True)
        write(copy / "config/extension-change.json", b"{}")
        self.assertIn("The copy was made while Qorqbot ran", self.refused("invalid_backup", "--copy", copy))
        (copy / "config/extension-change.json").unlink()
        (copy / "extensions/link").symlink_to("demo")
        self.assertIn("extensions/link", self.refused("invalid_backup", "--copy", copy))
        self.assertFalse((self.home / "operations").exists())

    def test_full_backup(self):
        self.lose(kept="new")
        with self.stand_in():
            listed = self.call("--full", self.base / "recovery.json", "--list")["result"]["backups"]
            self.assertEqual([row["id"] for row in listed], [self.full_id])
            result = self.restored("--full", self.base / "recovery.json", "--backup", self.full_id)
        self.assertIn("Project code", result["back"])
        self.assertEqual((self.home / "extensions/demo/closed").stat().st_mode & 0o777, 0o500)
        self.opens()

    def test_a_stop_is_finished_by_the_same_command(self):
        self.lose()
        with mock.patch.object(safe_start, "settle", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.restored(*self.from_backup())
        self.assertIsNotNone(maintenance_gate.unfinished_restore(self.paths))
        with mock.patch.object(maintenance_gate, "record_finished_restore", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.restored(*self.from_backup())
        self.restored(*self.from_backup())
        self.opens()
        self.refused("restore_not_empty", *self.from_backup())      # a working installation is never replaced

    def test_what_does_not_fit_is_refused_first(self):
        self.lose()
        with mock.patch.object(restore, "app_version", return_value="9.9.9"):
            self.assertIn("9.9.9", self.refused("restore_other_release", *self.from_backup()))
        other = self.base / f"backups-{next(self.turn)}"
        shutil.copytree(self.base / "backups", other)
        record = other / self.kept["updated"]["backup"] / "generation.json"
        saved = json.loads(record.read_text())
        for change, code in (({"source_root": "/elsewhere/instance/operations"}, "restore_other_root"),
                             ({"schema_version": 2}, "restore_not_complete")):
            write(record, json.dumps({**saved, **change}).encode())
            text = self.refused(code, "--from", other, "--backup", saved["generation_id"])
        self.assertIn("Not in it: Agents' instructions, Settings, ", text)
        write(record, json.dumps(saved).encode())
        (record.parent / "state.sqlite3").write_bytes(b"damaged")
        self.refused("invalid_backup", "--from", other, "--backup", saved["generation_id"])
        self.assertFalse((self.home / "operations").exists())


class WhatsAppPrivacy(unittest.TestCase):
    def test_present_choices_always_stay(self):
        for name, present, held, laid, case in (
                ("there", OTHER, OTHER, False, "kept"), ("damaged", b"{", b"{", True, "damaged"),
                ("missing", None, PRIVACY, False, "from_backup")):
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                paths = mock.Mock(instance_root=Path(folder), operations=Path(folder) / "operations")
                write(paths.operations / "installation-parts" / installation_parts.PRIVACY, PRIVACY)
                if present is not None:
                    write(paths.instance_root / installation_parts.PRIVACY, present)
                found, place = restore._Placing(paths, "id", False).place()
                self.assertEqual((found, (paths.instance_root / installation_parts.PRIVACY).read_bytes()), (case, held))
                self.assertEqual(place is not None, laid)
                if laid:
                    self.assertEqual((place.read_bytes(), place.stat().st_mode & 0o777), (PRIVACY, 0o600))
                text = restore._privacy_text(found, place, "backup", "2026-12-01")
                self.assertNotIn("synthetic", text)


if __name__ == "__main__":
    unittest.main()
