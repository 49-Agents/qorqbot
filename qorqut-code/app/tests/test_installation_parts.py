"""The rest of an installation in a backup: the parts, their checks, format 3 and retention for each version."""
import isolated_cli_environment  # before any Qorqbot import: tests never touch the real user's CLI files

from contextlib import closing, contextmanager, nullcontext
import errno
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import UUID

from qorqut.bootstrap.context_repository import provision_context_repository
from qorqut.bootstrap.extension_tables import make_one
from qorqut.composition.assembly import host_assembly
from qorqut.composition.extension_tables import recorded
from qorqut.expert_agents import credentials, prepare
from qorqut.expert_agents import runtime as runtime_module
from qorqut.expert_agents.store import SESSION_FILE, SessionStore
from qorqut.extensions import NO_EXTENSIONS
from qorqut.instance_paths import COMPONENTS, InstancePaths
from qorqut.managed_runtime import launcher as host_launcher
from qorqut.managed_runtime.client import HostClient, HostUnavailable
from qorqut.service.changes import ChangeFeed
from qorqut.storage import full_recovery, installation_parts, recovery, start_check
from qorqut.storage.full_recovery import FullRecoveryStore, ResticBinary
from qorqut.storage.installation_parts import omissions_message
from qorqut.storage.recovery_admin import stored_generations
from qorqut.storage.versioning import NightlyMaintenance
from qorqut.transport.auth import Authentication
from qorqut.transport.expert_mcp import ExpertSessionCaller
from qorqut.transport.routine_views import run_view
from qorqut_operations.contracts import DomainError, canonical_bytes
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.storage.safe_io import TEMPORARY_PREFIXES
from qorqut_system import private_files

from installed_instance import add_installation, quiesced
import whatsapp_runtime

from qorqut_whatsapp import privacy  # noqa: E402
from test_extension_tables import ROW

SESSION = "operations/expert-agents/work/researcher/s1/"
HOST = "operations/.runtime/expert-agents/00000000-0000-0000-0000-000000000009/"
SAVED_NAMES = [part.name for part in installation_parts.SAVED]
INDEX = "operations/.runtime/overseer/archive/capture-index.sqlite3"
STORE_PARTS = {"agentic_state", "context_questions", "overseer_archive"}
OTHER = "operations/expert-agents/work/researcher/s2/"  # a second session, made by the tests that need one
# Root reads what nobody may, and only Linux makes a socket or a pipe by name without rights.
OWNER_ONLY = unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs a file that its owner cannot read")
LINUX = unittest.skipUnless(sys.platform == "linux", "makes links, sockets and names as Linux does")

# Every saved part has at least one of these, beside what a new installation has already.
FILES = {
    "config/extensions.json": b'{"extensions": []}\n',
    "config/operational-timezone": b"UTC\n",
    "extensions/demo/extension.yaml": b"id: demo\n",
    "operations/extensions/demo/guidance.md": b"Ask before sending.\n",
    "operations/expert-agents/index.json": b'{"schema_version": 1, "sessions": []}\n',
    SESSION + "SESSION.md": b"# Research\n",
    SESSION + "yarn.lock": b"# the session's own lock file\n",
    SESSION + "repo/yarn.lock": b"# nested\n",
    SESSION + "repo/.mcp.json": b'{"mcpServers": {}}\n',
    SESSION + "repo/.codex/config.toml": b"model = 'x'\n",
    "operations/.runtime/overseer/archive/" + "a" * 64 + ".json": b"{}\n",
    "operations/.runtime/context-filing.json": b"{}\n",
    "operations/.qorqut/legacy/old-board.md": b"retired\n",
    "operations/projects/alpha/.qorqut/legacy/old-notes.md": b"retired in the project\n",
    "private/extensions/whatsapp/privacy.json": json.dumps({"version": 1, "chats": [
        {"chat_id": "CHAT-ID@g.us", "aliases": [], "mode": "hidden", "name": "CHAT-NAME"}]}).encode(),
}
# Present, and never copied. The text of each must not appear anywhere in a backup.
NEVER = {
    SESSION + ".expert/credential": b"SESSION-KEY-ONE",
    SESSION + ".mcp.json": b"SESSION-KEY-TWO",
    SESSION + ".codex/config.toml": b"SESSION-KEY-THREE",
    HOST + "token": b"SESSION-KEY-FOUR",
    HOST + "events.jsonl": b'{"event": "WHAT-THE-HOST-SAW"}\n',
    HOST + "launch.json": b"SESSION-KEY-FIVE",
    HOST + "host.json": b"HOST-PROCESS",
    HOST + "host.log": b"HOST-LOG",
    HOST + "host.lock": b"HOST-LOCK",
    "operations/expert-agents/index.lock": b"INDEX-LOCK",
    "operations/.git/index.lock": b"GIT-LOCK",
    "extensions/telegram/spool/one.secret": b"SPOOLED-MESSAGE",
    "config/owner-token": b"OWNER-TOKEN",
    "config/calendar.json": b"CALENDAR-SECRET",
    "private/extensions/slack/setup.json": b"SLACK-SECRET",
    "private/mail-engine/endpoint.json": b"MAIL-SECRET",
    "operations/.runtime/account.json": b"ACCOUNT-SECRET",
    "home/claude/credentials": b"CLIENT-SIGN-IN",
}


def uid(number):
    return str(UUID(int=number))


def write(root, name, body):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_bytes(body)
    return path


def rows(store):
    with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as connection:
        names = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: sorted(map(repr, connection.execute(f'SELECT * FROM "{name}"'))) for name in names}


def restored(destination, path):
    """Where a rehearsal puts the file that is at ``path`` below the installation folder."""
    parts = Path(path).parts
    if parts[0] == "operations":
        return destination.joinpath(*parts[1:])
    return destination.joinpath("installation-parts", *parts)


def build(home, *, tables=()):
    paths = InstancePaths(home / "instance", {})
    paths.runtime.mkdir(mode=0o700, parents=True)
    paths.files.mkdir()
    (paths.files / "notes.txt").write_bytes(b"saved")
    provision_context_repository(paths)
    with closing(Database(paths.database, assembly=host_assembly(ChangeFeed())).initialize_target()) as db:
        with db.transaction() as unit:
            unit.repository("principals").insert(dict(id=uid(1), kind="human", display_name="Fixture", active=1))
            unit.repository("projects").insert(dict(id=uid(2), name="Alpha", slug="alpha", workspace="alpha"))
        (paths.operations / "projects/alpha").mkdir(parents=True)
        add_installation(paths, db)
        subprocess.run(["git", "-C", str(paths.operations), "init", "-q"], check=True)
        for name, body in (*FILES.items(), *NEVER.items()):
            write(paths.instance_root, name, body)
        # Both files are always written at 0600, whatever the umask: WhatsApp's privacy choices (a backup refuses
        # them in any other mode) and the expert sessions' index (a restore writes it again, at 0600).
        for name in (installation_parts.PRIVACY, "operations/expert-agents/index.json"):
            (paths.instance_root / name).chmod(0o600)
        with closing(sqlite3.connect(paths.context_questions)) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("CREATE TABLE questions (id INTEGER PRIMARY KEY, text TEXT)")
            connection.execute("INSERT INTO questions VALUES (1, 'Which Acme?')")
            connection.commit()
        with closing(sqlite3.connect(paths.instance_root / INDEX)) as connection:
            connection.execute("CREATE TABLE captures (identity TEXT PRIMARY KEY)")
            connection.execute("INSERT INTO captures VALUES ('one captured source')")
            connection.commit()
    for row in tables:
        make_one(paths, NO_EXTENSIONS, row["id"], row)
    return paths


def path_of_length(folder, length):
    """A path below ``folder`` whose length in bytes is ``length``."""
    while length - len(os.fsencode(folder)) > 201:
        folder = folder / ("d" * 100)
    return folder / ("f" * (length - len(os.fsencode(folder)) - 1))


def remove(path):
    """Remove a tree a test made, however deep and whatever its modes."""
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
        return
    os.chmod(path, 0o700)
    for parent, folders, _ in os.walk(path):
        for name in folders:
            if not os.path.islink(os.path.join(parent, name)):
                os.chmod(os.path.join(parent, name), 0o700)
    installation_parts.empty_tree(path)
    path.rmdir()


def members_of(folder):
    with tarfile.open(folder / "installation/files.tar", "r:") as source:
        return [(member, source.extractfile(member).read() if member.isfile() else None) for member in source]


def write_members(folder, members):
    with tarfile.open(folder / "installation/files.tar", "w:", format=tarfile.PAX_FORMAT) as target:
        for member, body in members:
            target.addfile(member, None if body is None else io.BytesIO(body))


def member(name, body=b"", kind=tarfile.REGTYPE, target=""):
    info = tarfile.TarInfo(name)
    info.type, info.linkname, info.size = kind, target, len(body)
    return info, body if kind == tarfile.REGTYPE else None


def entry(path, reason, kind="file"):
    return {"path": path, "reason": reason, "kind": kind}


def sqlite_full():
    error = sqlite3.OperationalError("database or disk is full")
    error.sqlite_errorcode = sqlite3.SQLITE_FULL
    return error


def unwritable_rows(blocked):
    """``BackupStore._remember`` whose write of a failed backup's row finds no space while ``blocked()``."""
    remember = recovery.BackupStore._remember

    def written(store, generation, state, **options):
        if state == "failed" and blocked():
            with mock.patch.object(store.database, "transaction", side_effect=sqlite_full()):
                return remember(store, generation, state, **options)
        return remember(store, generation, state, **options)

    return written


def open_database(paths):
    return Database(paths.database, assembly=host_assembly(ChangeFeed(), tables=recorded(paths.database))).open_existing()


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sandbox = tempfile.TemporaryDirectory()
        cls.addClassCleanup(sandbox.cleanup)
        cls.home = Path(sandbox.name).resolve()
        cls.paths = build(cls.home)
        cls.db = open_database(cls.paths)
        cls.addClassCleanup(cls.db.close)
        cls.store = recovery.BackupStore(cls.db, cls.paths, extensions=NO_EXTENSIONS)
        cls.metadata = quiesced(cls.db, cls.paths, lambda proof: cls.store.create(uid(10), barrier=proof))
        cls.sealed = cls.store.destination / uid(10)

    def setUp(self):
        self.box = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.home)))

    def manifest(self, folder=None):
        return json.loads(((folder or self.sealed) / "installation/manifest.json").read_bytes())

    def copy(self, number=10):
        """A private copy of the sealed generation, and a store that reads it."""
        destination = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.box)))
        shutil.copytree(self.sealed, destination / uid(10))
        return recovery.BackupStore(self.db, self.paths, destination, extensions=NO_EXTENSIONS), destination / uid(10)

    def create(self, number, **options):
        destination = self.box / "backups"
        store = recovery.BackupStore(self.db, self.paths, destination, extensions=NO_EXTENSIONS)
        return quiesced(self.db, self.paths, lambda proof: store.create(uid(number), barrier=proof, **options))

    def refused(self, call, code, part):
        with self.assertRaises(DomainError) as raised:
            call()
        self.assertEqual((raised.exception.code, (raised.exception.details or {}).get("part")), (code, part),
                         raised.exception.message)
        return raised.exception


class Content(Case):
    def test_every_saved_part_is_in_the_backup_and_comes_back_equal(self):
        self.assertEqual(self.metadata["schema_version"], 3)
        self.assertIs(self.metadata["complete"], True)
        contents = self.metadata["contents"]
        self.assertEqual(sorted(contents), sorted(SAVED_NAMES))
        self.assertEqual({name: entry["state"] for name, entry in contents.items()}, dict.fromkeys(SAVED_NAMES, "saved"))
        self.assertEqual(self.store.verify(uid(10)), self.metadata)

        destination = self.box / "rehearsal"
        result = self.store.restore(uid(10), destination)

        self.assertEqual(result["contents"], contents)
        manifest = self.manifest()
        self.assertEqual({item["part"] for item in manifest["files"]}, set(SAVED_NAMES))
        for item in manifest["files"]:
            source, target = self.paths.instance_root / item["path"], restored(destination, item["path"])
            with self.subTest(item["path"]):
                if item.get("store"):
                    self.assertEqual(rows(target), rows(source))
                else:
                    self.assertEqual(target.read_bytes(), source.read_bytes())
                    self.assertEqual(stat.S_IMODE(target.stat().st_mode), stat.S_IMODE(source.stat().st_mode))
        for name in FILES:
            self.assertTrue(restored(destination, name).is_file(), name)
        self.assertEqual((destination / ".runtime/agentic/authoring.lock").read_bytes(), b"")
        for name in ("agentic", ".git", ".runtime/history.git"):
            git = ["git", "--git-dir", str(destination / name / ".git" if name == "agentic" else destination / name)]
            subprocess.run([*git, "count-objects"], check=True, capture_output=True)

    def test_keys_secrets_locks_and_messages_are_in_no_backup_and_named(self):
        held = b"".join(path.read_bytes() for path in self.sealed.rglob("*") if path.is_file())
        for name, body in NEVER.items():
            self.assertNotIn(body, held, name)
        left = {row["part"]: row for row in self.metadata["left_out"]}
        self.assertEqual(sorted(left), sorted(part.name for part in installation_parts.LEFT_OUT))
        self.assertEqual(left["session_keys"]["reason"], "The access keys of expert agents are not saved.")
        self.assertEqual(left["owner_token"]["reason"], "The owner token is not saved.")

    def test_an_unknown_entry_is_named_and_not_read(self):
        unknown = ["config/my-notes.txt", "mystery", "operations/.qorqut/other", "operations/.runtime/other.bin",
                   "operations/.runtime/overseer/other", "operations/scratch", "private/notes"]
        for name in unknown:
            folder = name in ("mystery", "operations/scratch", "operations/.runtime/overseer/other")
            write(self.paths.instance_root, name + ("/inside" if folder else ""), b"UNKNOWN-CONTENT")
        self.addCleanup(lambda: [shutil.rmtree(path) if path.is_dir() else path.unlink()
                                 for path in (self.paths.instance_root / name for name in unknown)])
        metadata = self.create(11)
        self.assertEqual(metadata["not_recognised"], unknown)
        held = b"".join(path.read_bytes() for path in (self.box / "backups").rglob("*") if path.is_file())
        self.assertNotIn(b"UNKNOWN-CONTENT", held)

    def test_a_retired_setting_is_not_saved_and_an_older_backup_that_holds_it_is_restored(self):
        for name in installation_parts._RETIRED_SETTINGS:
            self.addCleanup(write(self.paths.instance_root, name, b"global-agent\n").unlink)
        self.assertEqual(installation_parts.survey(self.paths), [])
        older = tuple(part._replace(places=(*part.places, *installation_parts._RETIRED_SETTINGS))
                      if part.name == "settings" else part for part in installation_parts.SAVED)
        with mock.patch.object(installation_parts, "SAVED", older):
            self.create(11)
        self.create(12)
        store = recovery.BackupStore(self.db, self.paths, self.box / "backups", extensions=NO_EXTENSIONS)
        for number, held in ((11, True), (12, False)):
            destination = self.box / f"rehearsal-{number}"
            store.restore(uid(number), destination)
            for name in installation_parts._RETIRED_SETTINGS:
                self.assertIs(restored(destination, name).is_file(), held, (number, name))

    def test_the_table_knows_every_place_of_the_path_contract(self):
        paths = self.paths
        found = [getattr(paths, name) for name, value in vars(InstancePaths).items()
                   if isinstance(value, property) and name not in ("components", "instance_root")]
        found += [paths.extension_home("demo"), paths.project_root("alpha"), paths.project_code("alpha"),
                    paths.agent_workspace(uid(3)), paths.agent_files(uid(3)), paths.agent_transcripts(uid(3))]
        self.assertEqual(COMPONENTS[0], "app")  # components are code, not places of an installation
        for place in found:
            relative = place.relative_to(paths.instance_root).as_posix()
            parts = relative.split("/")
            placed = any(installation_parts.matches("/".join(parts[:end]), installation_parts._PLACES)
                         for end in range(1, len(parts) + 1))
            self.assertTrue(placed or installation_parts._leads_to_a_place(relative), relative)
        self.assertEqual(installation_parts.survey(paths), [])
        self.assertEqual(self.metadata["not_recognised"], [])


    def test_the_side_files_of_an_open_store_are_neither_unknown_nor_lost(self):
        with closing(sqlite3.connect(self.paths.context_questions)) as connection:
            connection.execute("PRAGMA wal_autocheckpoint = 0")
            connection.execute("INSERT INTO questions VALUES (2, 'Only in the write-ahead file')")
            connection.commit()
            self.assertTrue(Path(f"{self.paths.context_questions}-wal").stat().st_size)
            self.assertTrue(Path(f"{self.paths.context_questions}-shm").exists())
            metadata = self.create(16)
        self.assertEqual(metadata["not_recognised"], [])
        copy = self.box / "backups" / uid(16) / "installation/stores/context_questions.sqlite3"
        self.assertEqual(len(rows(copy)["questions"]), 2)

    def test_the_nightly_job_names_what_it_does_not_know(self):
        names = ["config/a\nb", *(f"config/note-{number:02}" for number in range(6))]
        for name in names:
            path = write(self.paths.instance_root, name, b"x")
            self.addCleanup(path.unlink)
        os.mkfifo(self.paths.instance_root / SESSION / "pipe")
        self.addCleanup((self.paths.instance_root / SESSION / "pipe").unlink)
        job = uid(17)
        nightly = NightlyMaintenance(self.db, self.paths, locks=LockPaths.under(self.paths.locks),
                                     extensions=NO_EXTENSIONS, backup_destination=self.box / "nightly")
        # Stand-ins: the job's control, and the authority that names the installation.
        control = SimpleNamespace(
            project_id=None, check=lambda: None, remaining_seconds=lambda: 600,
            job={"id": job, "kind": "maintenance.nightly", "definition_ref_json": {"digest": "0" * 64},
                 "principal_id": uid(1)},
            service=SimpleNamespace(database=self.db,
                                    authority=SimpleNamespace(installation=lambda unit: "synthetic")))
        nightly.run(control, {})
        quiesced(self.db, self.paths, lambda proof: nightly.backups.create(job, barrier=proof))
        result = nightly.run(control, {})
        with self.db.transaction() as unit:
            row = unit.repository("backup_runs").get(job)
        # A card for the owner reads these names from the row.
        self.assertEqual((row["state"], row["manifest_json"]["complete"]), ("complete", True))
        for key in ("not_recognised", "not_saved"):
            self.assertEqual(row["manifest_json"][key], result.data[key])
        view = run_view({"id": job, "namespace": "global", "routine_id": "nightly", "state": "succeeded",
                         "trigger": "manual", "project_id": None, "started_at": "2026-11-01T00:00:00Z",
                         "finished_at": None, "result_json": result.to_dict()})
        shown = ", ".join(["config/a\\nb", *(f"config/note-{number:02}" for number in range(4))])
        self.assertEqual(view["runs"][0]["stdout_tail"],
                         "The backup is saved, but these entries are not in it, because Qorqbot does not know them: "
                         f"{shown} and 2 more. Keep your own copy of them. Also, 1 special file, such as a socket, is not "
                         "in it; no backup can hold it. The job's result lists it.")
        self.assertEqual(result.data["not_saved"], [entry(SESSION + "pipe", "a pipe", "special")])
        self.assertEqual(len(result.data["not_recognised"]), 7)


class ChatPrivacy(Case):
    def test_the_choices_are_saved_restored_privately_and_a_damaged_file_keeps_whatsapp_closed(self):
        source = privacy.path(self.paths.instance_root)
        original = source.read_bytes()
        self.addCleanup(source.write_bytes, original)
        why = "The sign-ins of your connections are not saved."
        reason = lambda metadata: {row["part"]: row for row in metadata["left_out"]}["connections"]["reason"]

        destination = self.box / "rehearsal"
        result = self.store.restore(uid(10), destination)
        self.assertEqual(self.metadata["contents"]["whatsapp_privacy"]["state"], "saved")
        self.assertEqual(reason(self.metadata), why + " Your WhatsApp chat privacy choices are saved.")
        restored_file = privacy.path(destination / "installation-parts")
        self.assertEqual(restored_file.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(restored_file.stat().st_mode), 0o600)
        self.assertIsNone(result["whatsapp_closed"])
        said = json.dumps([result, self.metadata, self.manifest()])
        self.assertNotIn("CHAT-", said)

        source.write_bytes(b'{"version": 1, "chats": [{"name": "CHAT-NAME"')
        metadata = self.create(170)
        self.assertEqual(metadata["not_saved"], [entry(installation_parts.PRIVACY,
                                                       "It is damaged, so it could not be saved.")])
        self.assertEqual(metadata["contents"]["whatsapp_privacy"],
                         {"state": "not_saved", "name": "WhatsApp chat privacy choices"})
        self.assertEqual(omissions_message([], metadata["not_saved"], "Here"),
                         "The backup is saved, but your WhatsApp chat privacy choices are not in it. Their file is "
                         "damaged, so it could not be saved. Here lists it.")
        self.assertEqual(reason(metadata), why)
        store = recovery.BackupStore(self.db, self.paths, self.box / "backups", extensions=NO_EXTENSIONS)
        destination = self.box / "closed"
        result = store.restore(uid(170), destination)
        closed = privacy.path(destination / "installation-parts")
        self.assertEqual(stat.S_IMODE(closed.stat().st_mode), 0o600)
        with self.assertRaises(DomainError) as raised:
            privacy.read(destination / "installation-parts")
        self.assertEqual(raised.exception.code, "invalid_configuration")
        self.assertEqual(
            result["whatsapp_closed"],
            "Your WhatsApp chat privacy choices were damaged when the backup was made. WhatsApp stays off until you "
            f"move the file {closed} away. After that every chat is visible to the agent until you hide it again.")
        self.assertNotIn("CHAT-", json.dumps([result, metadata]))

        source.write_bytes(b'{"version": 1, "chats": []}')
        self.assertEqual(self.create(171)["contents"]["whatsapp_privacy"],
                         {"state": "none", "note": "No WhatsApp chat is hidden.",
                          "name": "WhatsApp chat privacy choices"})


class Capture(Case):
    def moved_away(self, name):
        source = self.paths.instance_root / name
        aside = self.box / "aside"
        source.rename(aside)
        self.addCleanup(aside.rename, source)

    def test_a_needed_part_that_is_missing_is_refused_and_named(self):
        for name, part in (("operations/agentic", "agentic"), ("operations/.runtime/agentic", "agentic_state"),
                           ("config/agentic-layer.json", "settings"), ("operations/.runtime/history.git", "history")):
            with self.subTest(name):
                source, aside = self.paths.instance_root / name, self.box / "aside"
                source.rename(aside)
                try:
                    self.refused(lambda: self.create(12), "backup_incomplete", part)
                finally:
                    aside.rename(source)
                self.assertEqual(list((self.box / "backups").glob("*")), [])

    def test_an_installation_with_a_receipt_needs_its_extension_selection(self):
        receipt = write(self.paths.instance_root, "config/initialization-receipt.json", b"{}\n")
        self.addCleanup(receipt.unlink)
        self.moved_away("config/extensions.json")
        self.refused(lambda: self.create(12), "backup_incomplete", "settings")

    def test_a_part_that_was_never_used_is_not_used(self):
        self.moved_away("extensions/demo")
        metadata = self.create(13)
        self.assertEqual(metadata["contents"]["extension_folders"], {"state": "not_used", "name": "Extensions"})
        self.assertIs(metadata["complete"], True)

    def test_a_start_that_would_fail_is_not_saved(self):
        path = self.paths.instance_root / "config/agentic-layer.json"
        body = path.read_bytes()
        path.write_bytes(b"{}")
        try:
            self.refused(lambda: self.create(14), "backup_incomplete", "agentic")
        finally:
            path.write_bytes(body)
        change = write(self.paths.instance_root, "config/extension-change.json", b"{}")
        self.addCleanup(change.unlink)
        with self.assertRaises(DomainError) as raised:
            self.create(14)
        self.assertEqual((raised.exception.code, raised.exception.details),
                         ("backup_incomplete", {"owner_message": installation_parts.FINISH_EXTENSION}))

    def test_a_link_or_special_file_is_refused_and_named(self):
        folder = self.paths.instance_root / "extensions/demo"
        link = folder / "link"

        def refused_and_named():
            error = self.refused(lambda: self.create(15), "backup_incomplete", "extension_folders")
            self.assertEqual(error.details["path"], "extensions/demo/link")
            self.assertIn("holds a link or special file: extensions/demo/link", error.message)

        link.symlink_to(self.paths.files)
        try:
            refused_and_named()
        finally:
            link.unlink()
        os.mkfifo(link)
        try:
            refused_and_named()
        finally:
            link.unlink()
        if sys.platform == "linux":
            os.mknod(link, stat.S_IFSOCK | 0o600)
            self.addCleanup(link.unlink)
            refused_and_named()

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs a file that its owner cannot read")
    def test_a_file_that_cannot_be_read_is_refused_and_named(self):
        for name, part in (("extensions/demo/extension.yaml", "extension_folders"),
                           ("operations/.runtime/context-questions.sqlite3", "context_questions")):
            with self.subTest(name):
                path = self.paths.instance_root / name
                mode = stat.S_IMODE(path.stat().st_mode)
                path.chmod(0)
                try:
                    error = self.refused(lambda: self.create(18), "backup_incomplete", part)
                    self.assertEqual(error.details["path"], name)
                    self.assertIn(name, error.message)
                finally:
                    path.chmod(mode)

    @OWNER_ONLY
    def test_a_project_folder_that_cannot_be_read_is_refused(self):
        write(self.paths.operations, "projects/alpha/reports/closed/plan.txt", b"made-up plan\n")
        closed = self.paths.operations / "projects/alpha/reports/closed"
        self.addCleanup(shutil.rmtree, closed.parent)
        self.addCleanup(closed.chmod, 0o700)
        for number, mode in ((19, 0), (20, 0o300)):
            with self.subTest(oct(mode)):
                closed.chmod(mode)
                with self.assertRaises(DomainError) as raised:
                    self.create(number)
                self.assertEqual(raised.exception.code, "backup_incomplete")
                self.assertEqual(raised.exception.details["parts"], (installation_parts.owner_name("documents"),))
                self.assertEqual(raised.exception.details["path"], "projects/alpha/reports/closed")
                self.assertFalse((self.box / "backups" / uid(number)).exists())

    def test_every_saved_part_that_changes_between_the_two_looks_is_refused_and_named(self):
        def append(name):
            path = self.paths.instance_root / name
            body = path.read_bytes()
            return lambda: path.write_bytes(body + b" "), lambda: path.write_bytes(body)

        def new_file(name):
            path = self.paths.instance_root / name
            return lambda: path.write_bytes(b"new"), lambda: path.unlink()

        def commit(name):
            path = self.paths.instance_root / name

            def change():
                with closing(sqlite3.connect(path)) as connection:
                    connection.execute("CREATE TABLE IF NOT EXISTS probe (value TEXT)")
                    connection.execute("INSERT INTO probe VALUES ('x')")
                    connection.commit()
            return change, lambda: None

        changes = {
            "agentic": new_file("operations/agentic/new.md"),
            "agentic_state": new_file("operations/.runtime/agentic/new.json"),
            "settings": append("config/operational-timezone"),
            "history": append("operations/.runtime/history-status.json"),
            "operations_git": new_file("operations/.git/new"),
            "extension_folders": append("extensions/demo/extension.yaml"),
            "extension_guidance": append("operations/extensions/demo/guidance.md"),
            "expert_agents": new_file("operations/expert-agents/notes.md"),
            "context_questions": commit("operations/.runtime/context-questions.sqlite3"),
            "overseer_archive": new_file("operations/.runtime/overseer/archive/" + "b" * 64 + ".json"),
            "preferences": append("operations/.runtime/context-filing.json"),
            "retired_archives": new_file("operations/.qorqut/legacy/new.md"),
            "whatsapp_privacy": append("private/extensions/whatsapp/privacy.json"),
        }
        self.assertEqual(sorted(changes), sorted(SAVED_NAMES))
        cases = [*changes.items(), ("overseer_archive", commit(INDEX))]
        for number, (part, (change, undo)) in enumerate(cases, 20):
            with self.subTest(part, number=number):
                done = []

                def check():
                    # ``create`` calls this before each file it copies.
                    if not done and list((self.box / "backups").glob(".incomplete-*/installation/files.tar")):
                        done.append(True)
                        change()
                try:
                    error = self.refused(lambda: self.create(number, check=check), "backup_incomplete", part)
                    self.assertTrue(error.retryable)
                    self.assertEqual(error.details["owner_message"], installation_parts.SOMETHING_CHANGED)
                    self.assertNotIn("parts", error.details)
                    self.assertTrue(done)
                finally:
                    if done:
                        undo()


class Work(Case):
    """What an agent can do in its session's work folder must not stop every backup, and nothing is lost unnamed."""

    def session(self, root=OTHER):
        folder = self.paths.instance_root / root
        folder.mkdir(mode=0o700, parents=True)
        self.addCleanup(remove, folder)
        return folder

    def rehearse(self, number):
        destination = self.box / "rehearsal"
        self.addCleanup(remove, destination)
        store = recovery.BackupStore(self.db, self.paths, self.box / "backups", extensions=NO_EXTENSIONS)
        return store, destination, store.restore(uid(number), destination)

    def held(self):
        return b"".join(path.read_bytes() for path in (self.box / "backups").rglob("*") if path.is_file())

    @LINUX
    def test_links_special_files_names_and_hard_links_come_back_as_described(self):
        folder, outside = self.session(), self.box / "outside"
        marker = write(outside, "marker", b"MARKER-OUTSIDE-THE-SESSION")
        marker.chmod(0o640)
        before = marker.stat()
        links = {"in": "notes.md", "self": ".", "dangling": "missing", "up": "../s1/SESSION.md",
                 "away": "../" * 12 + "nowhere", "abs": str(outside), "abs-file": str(marker)}
        write(folder, "notes.md", b"notes\n")
        for name, target in links.items():
            (folder / name).symlink_to(target)
        os.mknod(folder / "socket", stat.S_IFSOCK | 0o600)
        os.mkfifo(folder / "pipe")
        write(folder, "one", b"two names\n")
        os.link(folder / "one", folder / "other")
        long = write(folder, "n" * 255, b"long name")
        temporary = write(folder, TEMPORARY_PREFIXES[0] + "draft", b"an agent's file")
        dropped = write(self.paths.instance_root, "extensions/demo/" + TEMPORARY_PREFIXES[0] + "x", b"HALF-WRITTEN")
        self.addCleanup(dropped.unlink)
        write(folder, os.fsdecode(b"bad\xff"), b"NOT-SAVED-ONE")
        write(folder, os.fsdecode(b"folder\xfe/inside"), b"NOT-SAVED-TWO")
        write(folder, "back\\slash", b"NOT-SAVED-THREE")
        (folder / "to-bad").symlink_to(os.fsdecode(b"bad\xff"))

        metadata = self.create(80)

        self.assertIs(metadata["complete"], True)
        self.assertEqual(metadata["not_saved"], [
            entry(OTHER + "back\\slash", "a name with a backslash"),
            entry(OTHER + "bad\\xff", "a name that is not valid UTF-8"),
            entry(OTHER + "folder\\xfe", "a name that is not valid UTF-8"),
            entry(OTHER + "pipe", "a pipe", "special"),
            entry(OTHER + "socket", "a socket", "special"),
            entry(OTHER + "to-bad", "a link to a name that is not valid UTF-8")])
        self.assertEqual(metadata["contents"]["expert_agents"]["links_outside"], 4)  # up, away, abs, abs-file
        held = self.held()
        for body in (b"MARKER-OUTSIDE-THE-SESSION", b"NOT-SAVED", b"HALF-WRITTEN"):
            self.assertNotIn(body, held)
        store, destination, result = self.rehearse(80)
        self.assertEqual(store.verify(uid(80))["not_saved"], metadata["not_saved"])
        self.assertEqual((result["not_saved"], result["contents"]), (metadata["not_saved"], metadata["contents"]))
        back = restored(destination, OTHER.rstrip("/"))
        self.assertEqual({name: os.readlink(back / name) for name in links}, links)
        self.assertEqual(sorted(os.listdir(back)),
                         sorted([*links, "notes.md", "one", "other", long.name, temporary.name]))
        for name in ("one", "other"):
            self.assertEqual((back / name).read_bytes(), b"two names\n")
        self.assertNotEqual((back / "one").stat().st_ino, (back / "other").stat().st_ino)
        self.assertEqual((back / long.name).read_bytes(), b"long name")
        self.assertEqual((back / temporary.name).read_bytes(), b"an agent's file")
        after = marker.stat()
        self.assertEqual((marker.read_bytes(), after.st_mode, after.st_mtime_ns),
                         (b"MARKER-OUTSIDE-THE-SESSION", before.st_mode, before.st_mtime_ns))

    @LINUX
    def test_what_an_agent_does_beside_or_above_its_folder_stops_nothing_either(self):
        work = "operations/expert-agents/work/"
        beside = self.session(work + "writer")
        (beside / "s9").symlink_to("../researcher/s1")  # in the place of a session folder
        (self.paths.instance_root / work / "shortcut").symlink_to("researcher")
        self.addCleanup((self.paths.instance_root / work / "shortcut").unlink)
        os.mkfifo(beside / "pipe")
        write(beside, "note", b"beside the sessions")
        write(beside, TEMPORARY_PREFIXES[0] + "note", b"also an agent's")
        write(beside, os.fsdecode(b"bad\xff"), b"NOT-SAVED")

        metadata = self.create(89)

        self.assertEqual(metadata["not_saved"], [
            entry(work + "writer/bad\\xff", "a name that is not valid UTF-8"),
            entry(work + "writer/pipe", "a pipe", "special")])
        self.assertEqual(metadata["contents"]["expert_agents"]["links_outside"], 2)
        _, destination, _ = self.rehearse(89)
        back = restored(destination, work.rstrip("/"))
        self.assertEqual((os.readlink(back / "writer/s9"), os.readlink(back / "shortcut")),
                         ("../researcher/s1", "researcher"))
        self.assertEqual((back / "writer" / (TEMPORARY_PREFIXES[0] + "note")).read_bytes(), b"also an agent's")

    @LINUX
    def test_the_work_folder_itself_must_be_a_real_folder(self):
        work, aside = self.paths.instance_root / "operations/expert-agents/work", self.box / "work"
        work.rename(aside)
        try:
            work.symlink_to(aside)
            error = self.refused(lambda: self.create(90), "backup_incomplete", "expert_agents")
            work.unlink()
        finally:
            aside.rename(work)
        self.assertEqual(error.details["path"], "operations/expert-agents/work")

    @OWNER_ONLY
    def test_what_may_not_be_read_is_named_once(self):
        folder = self.session()
        third = self.session("operations/expert-agents/work/researcher/s3/")
        write(folder, "secret", b"NOT-SAVED-FILE").chmod(0)
        for name, mode in (("closed", 0), ("listed", 0o600)):
            write(folder, name + "/a", b"NOT-SAVED-IN-" + name.encode())
            write(folder, name + "/b", b"NOT-SAVED-IN-" + name.encode())
            (folder / name).chmod(mode)
        third.chmod(0)

        metadata = self.create(81)

        self.assertEqual(metadata["not_saved"], [
            entry(OTHER + "closed", "no permission to read the folder"),
            entry(OTHER + "listed", "no permission to read the folder"),
            entry(OTHER + "secret", "no permission to read the file"),
            entry("operations/expert-agents/work/researcher/s3", "no permission to read the folder")])
        self.assertNotIn(b"NOT-SAVED", self.held())

    def test_a_fault_of_the_disk_in_a_session_still_stops_the_backup(self):
        digest, failed = installation_parts._work_digest, str(self.paths.instance_root / SESSION) + "/SESSION.md"

        for number in (errno.EIO, 9999):
            def faulty(path, *held):
                if str(path) == failed:
                    raise OSError(number, "a fault of the system", failed)
                return digest(path, *held)

            # Stand-in: a damaged disk, or a fault nobody knows, at one read of one file of a session.
            with self.subTest(number), mock.patch.object(installation_parts, "_work_digest", faulty):
                error = self.refused(lambda: self.create(82), "backup_incomplete", "expert_agents")
                self.assertEqual(error.details["path"], SESSION + "SESSION.md")

    @LINUX
    def test_a_path_up_to_the_limit_comes_back_and_a_longer_one_is_named(self):
        folder = self.session()
        longest = os.pathconf(self.paths.instance_root, "PC_PATH_MAX") - 512
        kept = path_of_length(folder / "kept", longest)
        over = path_of_length(folder / "over", longest + 1)
        beyond = path_of_length(folder / "beyond", longest + 1)
        for path, body in ((kept, b"just below"), (over, b"NOT-SAVED-LONG"), (beyond / "inside", b"NOT-SAVED-BELOW")):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)

        metadata = self.create(83)

        self.assertEqual(metadata["not_saved"], [
            entry(path.relative_to(self.paths.instance_root).as_posix()[:200], "a path that is too long")
            for path in (beyond, over)])
        self.assertNotIn(b"NOT-SAVED", self.held())
        _, destination, _ = self.rehearse(83)
        self.assertEqual(restored(destination, kept.relative_to(self.paths.instance_root)).read_bytes(), b"just below")

    @LINUX
    def test_a_tree_of_1500_levels_is_saved_restored_and_cleaned_up(self):
        folder = self.session()
        for _ in range(1500):
            folder /= "a"
            folder.mkdir()
        (folder / "bottom").write_bytes(b"at the bottom")
        relative = (folder / "bottom").relative_to(self.paths.instance_root)

        self.create(84)
        store, destination, _ = self.rehearse(84)

        self.assertEqual(restored(destination, relative).read_bytes(), b"at the bottom")
        # Stand-in: a fault after every file is placed, so that the staged tree has to be removed again.
        with mock.patch.object(store.context, "mark_incomplete", side_effect=DomainError("invalid_restore", "fault")):
            with self.assertRaises(DomainError):
                store.restore(uid(84), self.box / "failed")
        self.assertEqual([name for name in os.listdir(self.box) if name.startswith(".restore-")], [])
        self.assertFalse((self.box / "failed").exists())

    def test_a_pipe_that_appears_between_the_two_looks_is_named(self):
        folder, done = self.session(), []

        def check():
            if not done and list((self.box / "backups").glob(".incomplete-*/installation/files.tar")):
                done.append(os.mkfifo(folder / "late"))

        metadata = self.create(85, check=check)
        self.assertEqual(metadata["not_saved"], [entry(OTHER + "late", "a pipe", "special")])
        self.assertTrue(done)

    def with_links(self):
        folder = self.session()
        write(folder, "notes.md", b"notes\n")
        (folder / "first").symlink_to("notes.md")
        self.create(86)
        return self.box / "backups" / uid(86)

    def copy_of(self, sealed):
        destination = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.box)))
        shutil.copytree(sealed, destination / uid(86))
        return recovery.BackupStore(self.db, self.paths, destination, extensions=NO_EXTENSIONS), destination / uid(86)

    @LINUX
    def test_a_changed_missing_or_added_link_is_named_by_its_path(self):
        sealed, name = self.with_links(), OTHER + "first"
        changes = {
            "changed": (name, lambda members: [member(name, kind=tarfile.SYMTYPE, target="/elsewhere")
                                               if item.name == name else (item, body) for item, body in members]),
            "missing": (name, lambda members: [pair for pair in members if pair[0].name != name]),
            "added": (OTHER + "second",
                      lambda members: [*members, member(OTHER + "second", kind=tarfile.SYMTYPE, target="x")]),
        }
        for kind, (path, change) in changes.items():
            with self.subTest(kind):
                store, folder = self.copy_of(sealed)
                write_members(folder, change(members_of(folder)))
                with self.assertRaises(DomainError) as raised:
                    store.verify(uid(86))
                self.assertEqual((raised.exception.code, raised.exception.details["path"]), ("invalid_backup", path))

    @LINUX
    def test_a_prepared_backup_that_would_write_elsewhere_is_refused_before_anything_is_placed(self):
        sealed, outside = self.with_links(), self.box / "outside"
        outside.mkdir()
        content, at = b"PREPARED", OTHER + "trick"

        def entry(path, part="expert_agents", body=content):
            return {"part": part, "path": path, "size": len(body), "mode": 0o600,
                    "sha256": hashlib.sha256(body).hexdigest()}

        def added(path, part="expert_agents"):
            return lambda manifest, members: (manifest["files"].append(entry(path, part)),
                                              members.append(member(path, content)))

        def folder_entry(path, part="expert_agents"):
            return lambda manifest, members: manifest["folders"].append({"part": part, "path": path})

        def link_entry(path, target, part="expert_agents"):
            def change(manifest, members):
                manifest["links"].append({"part": part, "path": path, "target": target})
                members.append(member(path, kind=tarfile.SYMTYPE, target=target))
            return change

        def both(*changes):
            return lambda manifest, members: [change(manifest, members) for change in changes]

        def other_kind(kind):
            def change(manifest, members):
                manifest["files"].append(entry(at, body=b""))
                members.append(member(at, kind=kind, target=OTHER + "notes.md"))
            return change

        tricks = {
            "absolute": added("/" + OTHER + "trick"),
            "up": added(OTHER + "../../../../../../outside/trick"),
            "empty name": added(OTHER + "a//trick"),
            "dot": added(OTHER + "./trick"),
            "twice": both(added(at), added(at)),
            "file and link": both(added(at), link_entry(at, "notes.md")),
            "file and folder": both(added(at), folder_entry(at)),
            "below a link": both(link_entry(at, str(outside)), added(at + "/written")),
            "below a file": both(added(at), added(at + "/below")),
            "link in another part": link_entry("extensions/demo/trick", str(outside), "extension_folders"),
            "link as the work folder": link_entry("operations/expert-agents/work", str(outside)),
            "link of another part": link_entry(at, "x", "extension_folders"),
            "no saved part": added("operations/.runtime/account.json"),
            "no such part": added(at, "nothing"),
            "not named": lambda manifest, members: members.append(member(at, content)),
            "a hard link": other_kind(tarfile.LNKTYPE),
            "a pipe": other_kind(tarfile.FIFOTYPE),
        }
        for name, change in tricks.items():
            with self.subTest(name):
                store, folder = self.copy_of(sealed)
                manifest, members = self.manifest(folder), members_of(folder)
                change(manifest, members)
                write_members(folder, members)
                manifest["archive_sha256"] = hashlib.sha256((folder / "installation/files.tar").read_bytes()).hexdigest()
                body = canonical_bytes(manifest) + b"\n"
                (folder / "installation/manifest.json").write_bytes(body)
                generation = json.loads((folder / "generation.json").read_bytes())
                generation["installation"] = hashlib.sha256(body).hexdigest()
                (folder / "generation.json").write_bytes(canonical_bytes(generation) + b"\n")
                destination = self.box / "rehearsal"
                for call in (lambda: store.verify(uid(86)), lambda: store.restore(uid(86), destination)):
                    with self.assertRaises(DomainError) as raised:
                        call()
                    self.assertEqual(raised.exception.code, "invalid_backup", raised.exception.message)
                self.assertFalse(destination.exists())
                self.assertEqual(os.listdir(outside), [])

    @LINUX
    def test_a_name_that_is_not_utf8_outside_the_sessions_never_stops_the_backup_unreadably(self):
        unknown = write(self.paths.instance_root, os.fsdecode(b"config/b\xff"), b"x")
        metadata = self.create(87)
        self.assertEqual(metadata["not_recognised"], ["config/b\\xff"])
        unknown.unlink()
        for name, reason in ((b"b\xff", "a name that is not valid UTF-8"), (b"b\\c", "a name with a backslash")):
            with self.subTest(name):
                saved = write(self.paths.instance_root, "extensions/demo/" + os.fsdecode(name), b"x")
                try:
                    error = self.refused(lambda: self.create(88), "backup_incomplete", "extension_folders")
                finally:
                    saved.unlink()
                shown = "extensions/demo/" + name.decode("utf-8", "backslashreplace")
                self.assertEqual(error.details["path"], shown)
                self.assertEqual(error.message, f"The part extension_folders holds {reason}: {shown}")
                canonical_bytes(error.to_dict())

    def test_the_message_says_what_is_not_in_the_backup(self):
        pipe = entry("p", "a pipe", "special")
        files = [entry("a", "a name that is not valid UTF-8"), entry("b", "no permission to read the file"),
                 entry("c", "no permission to read the folder")]
        held = ("3 files or folders in the work of expert sessions are not in it: no permission (2), a name that is not "
                "valid UTF-8 (1).")
        special = "2 special files, such as sockets, are not in it; no backup can hold them."
        unknown = ("these entries are not in it, because Qorqbot does not know them: x. Keep your own copy of them.")
        start, listed = "The backup is saved, but ", " Here lists them all."
        cases = {
            "nothing": (([], []), None),
            "unknown only": ((["x"], []), start + unknown),
            "special only": (([], [pipe, pipe]), start + special + listed),
            "files only": (([], files), start + held + listed),
            "both": (([], [*files, pipe, pipe]), f"{start}{held} Also, {special}{listed}"),
            "all": ((["x"], [*files, pipe, pipe]), f"{start}{unknown} Also, {held} Also, {special}{listed}"),
            "one special file": (([], [pipe]), start + "1 special file, such as a socket, is not in it; no backup can "
                                 "hold it. Here lists it."),
            "one file": (([], files[:1]), start + "1 file or folder in the work of expert sessions is not in it: a name "
                         "that is not valid UTF-8 (1). Here lists it."),
        }
        for name, ((names, not_saved), expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(omissions_message(names, not_saved, "Here"), expected)


class Sessions(Case):
    """A complete backup hides no real loss: the sessions of the index keep their folders and Qorqbot's own files."""

    WORK = "operations/expert-agents/work"

    def session(self):
        """A session as the product makes one, with every file Qorqbot writes into it."""
        root = self.paths.instance_root / "operations/expert-agents"
        index = (root / "index.json").read_bytes()
        self.addCleanup((root / "index.json").write_bytes, index)
        self.addCleanup(remove, root / "work/limits")
        row = SessionStore(root).create("limits", "claude")
        folder = SessionStore(root).work_folder(row["id"])
        prepare.prepare(folder, SimpleNamespace(instructions="Work.\n"), endpoint="http://127.0.0.1:1/mcp",
                        session_id=row["id"], instance_root=self.paths.instance_root, credential="SESSION-KEY-SIX")
        return f"{self.WORK}/limits/{row['id']}"

    def refused_at(self, path):
        error = self.refused(lambda: self.create(91), "backup_incomplete", "expert_agents")
        self.assertEqual(error.details["path"], path, error.message)

    def without(self, name):
        """Set ``name`` aside and yield the path, then put it back."""
        path, aside = self.paths.instance_root / name, self.box / "aside"
        path.rename(aside)
        try:
            yield path, aside
        finally:
            remove(path)
            aside.rename(path)

    def closed(self, name):
        path = self.paths.instance_root / name
        mode = stat.S_IMODE(path.stat().st_mode)
        path.chmod(0)
        try:
            yield
        finally:
            path.chmod(mode)

    @OWNER_ONLY
    def test_a_folder_of_a_session_in_the_index_that_cannot_be_read_refuses_the_backup(self):
        session = self.session()
        for name in (session, f"{self.WORK}/limits", self.WORK):
            with self.subTest(name), contextmanager(self.closed)(name):
                self.refused_at(name)

    @LINUX
    def test_something_else_in_the_place_of_such_a_folder_refuses_the_backup(self):
        session = self.session()
        for name in (session, f"{self.WORK}/limits", self.WORK):
            for kind, put in (("a link", lambda path, aside: path.symlink_to(aside)),
                              ("a file", lambda path, aside: path.write_bytes(b"x")),
                              ("a pipe", lambda path, aside: os.mkfifo(path))):
                with self.subTest(name, kind=kind), contextmanager(self.without)(name) as (path, aside):
                    put(path, aside)
                    self.refused_at(name)

    def test_a_session_whose_folder_was_removed_is_named(self):
        session = self.session()
        with contextmanager(self.without)(session):
            metadata = self.create(92)
        self.assertIs(metadata["complete"], True)
        self.assertEqual(metadata["not_saved"], [entry(session, "the work folder is not there")])

    def test_an_index_that_cannot_be_parsed_refuses_the_backup(self):
        path = self.paths.instance_root / "operations/expert-agents/index.json"
        body = path.read_bytes()
        self.addCleanup(path.write_bytes, body)
        for broken in (b"{", b'{"sessions": []}'):
            with self.subTest(broken):
                path.write_bytes(broken)
                self.refused_at("operations/expert-agents/index.json")

    @OWNER_ONLY
    def test_an_index_that_cannot_be_read_refuses_the_backup(self):
        with contextmanager(self.closed)("operations/expert-agents/index.json"):
            self.refused_at("operations/expert-agents/index.json")

    OWN = (prepare.AGENTS_FILE, prepare.CLAUDE_FILE, prepare.CLAUDE_SETTINGS, prepare.CODEX_HOOKS,
           prepare.LAUNCH_SETTINGS, SESSION_FILE)

    @OWNER_ONLY
    def test_a_file_of_qorqbot_that_cannot_be_read_refuses_the_backup(self):
        session = self.session()
        for name in self.OWN:
            with self.subTest(name), contextmanager(self.closed)(f"{session}/{name}"):
                self.refused_at(f"{session}/{name}")
        for name in (".claude", ".codex", ".expert"):
            with self.subTest(name), contextmanager(self.closed)(f"{session}/{name}"):
                self.refused_at(f"{session}/{name}")
        # The files with keys are left out, so nothing is lost with them.
        for number, name in enumerate((prepare.MCP_FILE, prepare.CODEX_CONFIG, prepare.CREDENTIAL), 93):
            with self.subTest(name), contextmanager(self.closed)(f"{session}/{name}"):
                self.assertEqual(self.create(number)["not_saved"], [])

    @LINUX
    def test_a_link_in_the_place_of_a_file_of_qorqbot_is_saved_only_when_it_stays_in_the_work_folder(self):
        session, outside = self.session(), self.box / "outside"
        write(outside, "settings.local.json", b"{}\n")
        name = f"{session}/{prepare.AGENTS_FILE}"
        with contextmanager(self.without)(name) as (path, _):
            path.symlink_to(prepare.CLAUDE_FILE)
            self.assertEqual(self.create(96)["not_saved"], [])
            path.unlink()
            path.symlink_to("../" + prepare.AGENTS_FILE)
            self.refused_at(name)
        for name, target in ((f"{session}/{prepare.AGENTS_FILE}", outside / "settings.local.json"),
                             (f"{session}/.claude", outside)):
            with self.subTest(name), contextmanager(self.without)(name) as (path, _):
                path.symlink_to(target)
                self.refused_at(name)

    @LINUX
    def test_a_special_file_in_the_place_of_a_file_of_qorqbot_refuses_the_backup(self):
        session = self.session()
        with contextmanager(self.without)(f"{session}/{prepare.AGENTS_FILE}") as (path, _):
            os.mkfifo(path)
            self.refused_at(f"{session}/{prepare.AGENTS_FILE}")


def rewrite_archive(folder, change):
    """``change(name, body)`` gives the new body of each file, or ``None`` to leave it out."""
    archive = folder / "installation/files.tar"
    with tarfile.open(archive, "r:") as source:
        members = [(member, source.extractfile(member).read()) for member in source]
    with tarfile.open(archive, "w:", format=tarfile.PAX_FORMAT) as target:
        for member, body in members:
            body = change(member.name, body)
            if body is not None:
                member.size = len(body)
                target.addfile(member, io.BytesIO(body))


DAMAGE = {"missing": lambda body: None, "cut off": lambda body: body[:len(body) // 2],
          "changed": lambda body: bytes([body[0] ^ 1]) + body[1:]}


class Finished(Case):
    def damage(self, folder, item, kind):
        if item.get("store"):
            path = folder / "installation/stores" / (item["part"] + ".sqlite3")
            body = DAMAGE[kind](path.read_bytes())
            path.unlink() if body is None else path.write_bytes(body)
        else:
            rewrite_archive(folder, lambda name, body: DAMAGE[kind](body) if name == item["path"] else body)

    def test_every_saved_part_missing_cut_off_or_changed_is_named(self):
        cases = {}
        for item in self.manifest()["files"]:
            if item["size"] > 1:
                cases.setdefault((item["part"], bool(item.get("store"))), item)
        self.assertEqual({part for part, _ in cases}, set(SAVED_NAMES))
        self.assertEqual({part for part, store in cases if store}, STORE_PARTS)
        for (part, _), item in cases.items():
            for kind in DAMAGE:
                with self.subTest(part=part, kind=kind):
                    store, folder = self.copy()
                    self.damage(folder, item, kind)
                    self.refused(lambda: store.verify(uid(10)), "invalid_backup", part)
                    self.refused(lambda: store.restore(uid(10), self.box / "rehearsal"), "invalid_backup", part)
                    self.assertFalse((self.box / "rehearsal").exists())

    def test_the_component_itself_missing_or_changed_is_named(self):
        for change in (lambda folder: shutil.rmtree(folder / "installation"),
                       lambda folder: (folder / "installation/manifest.json").write_bytes(b"{}"),
                       lambda folder: (folder / "installation/files.tar").unlink()):
            store, folder = self.copy()
            change(folder)
            with self.assertRaises(DomainError) as raised:
                store.verify(uid(10))
            self.assertEqual(raised.exception.code, "invalid_backup")
            self.assertIn("part", raised.exception.details)

    def generations(self):
        """Three copies of the sealed generation on one day, the newest last."""
        destination = self.box / "retention"
        for number, hour in ((31, 1), (32, 2), (33, 3)):
            folder = destination / uid(number)
            shutil.copytree(self.sealed, folder)
            data = json.loads((folder / "generation.json").read_bytes())
            data.update(generation_id=uid(number), created_at=f"2026-11-01T0{hour}:00:00Z")
            (folder / "generation.json").write_bytes(canonical_bytes(data) + b"\n")
        return recovery.BackupStore(self.db, self.paths, destination, extensions=NO_EXTENSIONS), destination

    def test_damage_in_the_component_is_kept_and_skipped_by_retention(self):
        for number, (kind, item) in enumerate((kind, item) for kind in DAMAGE for item in (
                next(entry for entry in self.manifest()["files"] if entry.get("store")),
                next(entry for entry in self.manifest()["files"] if entry["part"] == "settings"))):
            with self.subTest(kind=kind, part=item["part"]):
                store, destination = self.generations()
                self.damage(destination / uid(33), item, kind)
                with self.assertLogs(recovery.LOGGER, logging.WARNING) as logged:
                    removed = store.prune(daily=1, weekly=1)
                self.assertEqual(removed, [uid(31)])
                self.assertIn(uid(33), logged.output[0])
                self.assertTrue((destination / uid(33)).is_dir())
                shutil.rmtree(destination)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs a file that its owner cannot read")
    def test_a_failed_read_in_the_component_keeps_that_generation(self):
        for name in ("installation/manifest.json", "installation/files.tar",
                     "installation/stores/context_questions.sqlite3", "installation"):
            with self.subTest(name):
                store, destination = self.generations()
                path = destination / uid(33) / name
                mode = stat.S_IMODE(path.stat().st_mode)
                path.chmod(0)
                try:
                    with self.assertLogs(recovery.LOGGER, logging.WARNING) as logged:
                        self.assertEqual(store.prune(daily=1, weekly=1), [uid(31)])
                    self.assertIn(uid(33), logged.output[0])
                    self.assertEqual(sorted(item.name for item in destination.iterdir()), [uid(32), uid(33)])
                finally:
                    path.chmod(mode)
                    shutil.rmtree(destination)


# A second process that writes into a session's work folder while the backup runs. It ends by itself after two minutes.
GROWS_ALL_THE_TIME = """
import sys, time
until = time.monotonic() + 120
with open(sys.argv[1], "ab", buffering=0) as stream:
    stream.write(b"first\\n")
    print("writing", flush=True)
    while time.monotonic() < until:
        stream.write(b"more\\n")
        time.sleep(0)       # a longer sleep can last as long as the backup reads the file
"""
# A second process that holds a lock file until it is ended, at the latest after two minutes.
HOLDS_THE_LOCK = """
import sys, time
from qorqut_system import locks
with locks.lock(sys.argv[1], sys.argv[2]):
    print("locked", flush=True)
    time.sleep(120)
"""
CHANGED = "It changed while the backup was made."
NO_SPACE = ("There is not enough free space for the backup. Check the disk where the backups are kept and the system "
            "disk. Free some space on the full one, then make the backup again.")
EXPERTS = "operations/expert-agents"


class OnlyTheClientStandsIn:
    """The product's launcher and a real host process. Stand-in: the client inside the host is ``FakeSession``, whose
    "claude" is a sleeping child process."""

    inspect_host = staticmethod(host_launcher.inspect_host)

    def __init__(self, log):
        self.log, self.detached = log, host_launcher.DetachedLauncher()

    def start_host(self, state_dir, spec, timeout=None):
        spec = {**spec, "driver": "test_managed_host:FakeSession", "idle_seconds": 0,
                "env": {**spec["env"], "FAKE_LOG": str(self.log)}}
        return host_launcher.start_host(state_dir, spec, launcher=self.detached, timeout=20)


def close_host(state_dir):
    try:
        HostClient(state_dir).close("now")
    except HostUnavailable:
        pass
    assert host_launcher.wait_until_gone(state_dir, 15), "the host of a test did not stop"


class Working(Case):
    """An expert that works while the backup is made: the backup succeeds, a file is in it whole or named."""

    def setUp(self):
        super().setUp()
        root = self.paths.instance_root / EXPERTS
        self.addCleanup((root / "index.json").write_bytes, (root / "index.json").read_bytes())
        for folder in (root / "work/limits", self.paths.instance_root / "operations/.runtime/expert-agents"):
            self.addCleanup(remove, folder)
        self.addCleanup(remove, self.box / "backups")

    def session(self, **options):
        """A session as the product makes one."""
        store = SessionStore(self.paths.expert_agents)
        row = store.create("limits", "claude", **options)
        folder = store.work_folder(row["id"])
        prepare.prepare(folder, SimpleNamespace(instructions="Work.\n"), endpoint="http://127.0.0.1:1/mcp",
                        session_id=row["id"], instance_root=self.paths.instance_root, credential="SESSION-KEY-SIX")
        return row, folder

    def relative(self, path):
        return path.relative_to(self.paths.instance_root).as_posix()

    def during(self, number, *changes):
        """A backup during which ``changes`` happen after the first look: each in turn before a file is copied."""
        pending = list(changes)

        def check():
            if list((self.box / "backups").glob(".incomplete-*/installation/files.tar")):
                while pending:
                    pending.pop(0)()

        metadata = self.create(number, check=check)
        self.assertEqual(pending, [])
        return metadata

    def another_process(self, program, *arguments):
        subprocess.run([sys.executable, "-c", program, *map(str, arguments)], check=True, timeout=60)

    def rehearse(self, number):
        destination = self.box / "rehearsal"
        self.addCleanup(remove, destination)
        store = recovery.BackupStore(self.db, self.paths, self.box / "backups", extensions=NO_EXTENSIONS)
        store.verify(uid(number))
        return destination, store.restore(uid(number), destination)

    def archived(self, number):
        return {member.name: body for member, body in members_of(self.box / "backups" / uid(number))}

    def test_a_file_that_is_written_all_the_time_is_named_and_the_rest_comes_back(self):
        _, folder = self.session()
        (folder / "big.log").write_bytes(b"x" * 40_000_000)
        (folder / "still.txt").write_bytes(b"still")
        writer = subprocess.Popen([sys.executable, "-c", GROWS_ALL_THE_TIME, str(folder / "big.log")],
                                  stdout=subprocess.PIPE)
        self.addCleanup(writer.stdout.close)
        self.addCleanup(writer.wait)
        self.addCleanup(writer.kill)
        self.assertEqual(writer.stdout.readline().strip(), b"writing")

        metadata = self.create(101)

        self.assertIsNone(writer.poll())
        self.assertEqual(metadata["not_saved"], [entry(self.relative(folder / "big.log"), CHANGED)])
        self.assertNotIn(self.relative(folder / "big.log"), self.archived(101))
        destination, result = self.rehearse(101)
        self.assertTrue(result["complete"])
        self.assertEqual(restored(destination, self.relative(folder / "still.txt")).read_bytes(), b"still")
        self.assertFalse(restored(destination, self.relative(folder / "big.log")).exists())

    def test_files_that_change_once_shrink_grow_disappear_and_appear(self):
        _, folder = self.session()
        for name in ("rewritten", "shorter", "longer", "goes", "replaced"):
            (folder / name).write_bytes(b"before " * 1000)
        change = """
import os, sys
folder = sys.argv[1]
def write(name, body):
    with open(os.path.join(folder, name), "wb") as stream:
        stream.write(body)
write("rewritten", b"other! " * 1000)
write("shorter", b"short")
write("longer", b"before " * 1000 + b"and more")
os.unlink(os.path.join(folder, "goes"))
write("new", b"put in its place")
os.replace(os.path.join(folder, "new"), os.path.join(folder, "replaced"))
os.mkdir(os.path.join(folder, "late"))
write(os.path.join("late", "inside"), b"came late")
write("later", b"came late")
"""

        metadata = self.during(102, lambda: self.another_process(change, folder))

        self.assertEqual(metadata["not_saved"], [
            entry(self.relative(folder / name), CHANGED) for name in ("goes", "late", "later")])
        destination, _ = self.rehearse(102)
        for name, body in (("rewritten", b"other! " * 1000), ("shorter", b"short"),
                           ("longer", b"before " * 1000 + b"and more"), ("replaced", b"put in its place")):
            with self.subTest(name):
                self.assertEqual(restored(destination, self.relative(folder / name)).read_bytes(), body)
        self.assertFalse(restored(destination, self.relative(folder / "goes")).exists())

    def test_a_link_or_a_pipe_put_in_the_place_of_a_file_is_not_followed_or_waited_for(self):
        _, folder = self.session()
        for name in ("linked", "piped"):
            (folder / name).write_bytes(b"as it was")

        def change():
            (folder / "linked").unlink()
            (folder / "linked").symlink_to(self.paths.instance_root / "config/owner-token")
            (folder / "piped").unlink()
            os.mkfifo(folder / "piped")

        metadata = self.during(103, change)

        self.assertEqual(metadata["not_saved"], [
            entry(self.relative(folder / name), CHANGED) for name in ("linked", "piped")])
        self.assertNotIn(b"OWNER-TOKEN", (self.box / "backups" / uid(103) / "installation/files.tar").read_bytes())
        self.rehearse(103)

    def test_a_pipe_that_appears_outside_the_work_folders_still_refuses_the_backup(self):
        late = self.paths.expert_agents / "late"
        self.addCleanup(late.unlink, missing_ok=True)

        self.refused(lambda: self.during(114, lambda: os.mkfifo(late)), "backup_incomplete", "expert_agents")

    def test_the_message_says_who_was_working_and_why_a_file_is_not_in_the_backup(self):
        working = [{"name": "Untitled", "folder": f"{EXPERTS}/work/limits/1", "not_saved": 0},
                   {"name": "Acme limits", "folder": f"{EXPERTS}/work/limits/2", "not_saved": 1},
                   {"name": "Two", "folder": f"{EXPERTS}/work/limits/3", "not_saved": 2}]
        said = ('The expert session "{}" was working while this backup was made. '
                "Files in its folder may not fit together.")
        sentences = " ".join((said.format("Untitled"), said.format("Acme limits"), "1 of its files was not saved.",
                              said.format("Two"), "2 of its files were not saved."))

        self.assertEqual(omissions_message([], [], "The job's result", working), sentences)
        self.assertEqual(omissions_message([], [entry("a", CHANGED)], "The job's result", working),
                         "The backup is saved, but 1 file or folder in the work of expert sessions is not in it: "
                         "changed while the backup was made (1). The job's result lists it. " + sentences)

    def test_no_more_than_the_limit_is_tried_again(self):
        _, folder = self.session()
        names = ("a", "b", "c")
        for name in names:
            (folder / name).write_bytes(b"before")

        def change():
            for name in names:
                (folder / name).write_bytes(b"after the first look")

        # Stand-in: smaller limits, so that three small files pass them.
        for number, limits, saved in ((104, {"AGAIN_FILES": 1}, "a"), (105, {"AGAIN_BYTES": 45}, "ab")):
            with self.subTest(limits):
                for name in names:
                    (folder / name).write_bytes(b"before")
                with mock.patch.multiple(installation_parts, **limits), mock.patch.object(
                        installation_parts, "_second_try", wraps=installation_parts._second_try) as tried:
                    metadata = self.during(number, change)
                self.assertEqual(metadata["not_saved"], [
                    entry(self.relative(folder / name), CHANGED) for name in names if name not in saved])
                self.assertEqual(tried.call_count, 1 if number == 104 else 3)
                for name in saved:
                    self.assertEqual(self.archived(number)[self.relative(folder / name)], b"after the first look")

    def test_qorqbots_own_file_that_is_gone_at_the_second_try_refuses_the_backup(self):
        _, folder = self.session()
        own = folder / "AGENTS.md"

        error = self.refused(lambda: self.during(106, own.unlink), "backup_incomplete", "expert_agents")

        self.assertEqual(error.details["path"], self.relative(own))

    def test_qorqbots_own_file_that_becomes_a_link_refuses_the_backup(self):
        _, folder = self.session()
        own = folder / "AGENTS.md"

        def change():
            own.unlink()
            own.symlink_to("CLAUDE.md")

        self.refused(lambda: self.during(107, change), "backup_incomplete", "expert_agents")

    def test_qorqbots_own_file_that_is_back_at_the_second_try_is_saved(self):
        _, folder = self.session()
        own, aside = folder / "AGENTS.md", self.box / "aside"
        tried = installation_parts._second_try

        def back_again(source, *rest):
            if source == own:
                aside.write_bytes(b"replaced")
                aside.rename(own)
            return tried(source, *rest)

        # Stand-in, for the moment only: the file comes back just before the product tries it a second time. No limit is
        # left for other files, and Qorqbot's own are tried nevertheless.
        with mock.patch.object(installation_parts, "_second_try", back_again), \
                mock.patch.object(installation_parts, "AGAIN_FILES", 0):
            metadata = self.during(108, own.unlink)

        self.assertEqual(metadata["not_saved"], [])
        self.assertEqual(self.archived(108)[self.relative(own)], b"replaced")

    def test_a_read_fault_while_a_work_file_is_copied_still_stops_the_backup(self):
        _, folder = self.session()
        (folder / "data").write_bytes(b"data")
        opened = installation_parts._open_unchanged

        class Damaged:
            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.content.close()

            def read(self, size):
                raise OSError(errno.EIO, "a fault of the disk")

        def faulty(path, number):
            content = opened(path, number)
            copying = list((self.box / "backups").glob(".incomplete-*/installation/files.tar"))
            return Damaged(content) if path == folder / "data" and copying else content

        # Stand-in: a disk that fails when the file is read for the copy, after it was read in the first look.
        with mock.patch.object(installation_parts, "_open_unchanged", faulty):
            error = self.refused(lambda: self.create(109), "backup_incomplete", "expert_agents")

        self.assertEqual(error.details["path"], self.relative(folder / "data"))

    def test_a_full_destination_is_said_to_be_one_and_leaves_the_older_backup_whole(self):
        _, folder = self.session()
        big = 3 * 1024 * 1024 + 7
        (folder / "data").write_bytes(b"data of the expert")
        (folder / "large").write_bytes(b"x" * big)
        older = self.create(130)
        destination = self.box / "backups"
        add, copied, opened, renamed = tarfile.TarFile.addfile, tarfile.copyfileobj, Path.open, os.rename
        written = []

        def no_space(number=errno.ENOSPC):
            return OSError(number, os.strerror(number))

        def first_file(archive, info, content=None):
            if content is not None:
                raise no_space()
            return add(archive, info, content)

        def middle(source, target, length=None, *rest, **options):
            if length != big:
                return copied(source, target, length, *rest, **options)
            before = target.tell()
            copied(source, target, length // 2, *rest, **options)
            written.append(target.tell() - before)
            raise no_space()

        def full_copy(path, mode="r", *rest, **options):
            if path.name == "again" and "w" in mode:
                raise no_space(errno.EDQUOT)
            return opened(path, mode, *rest, **options)

        def last_rename(source, target, **options):
            if Path(target).parent == destination:
                raise no_space()
            return renamed(source, target, **options)

        def change():
            (folder / "data").write_bytes(b"changed after the first look")

        # Stand-ins: no space left, or a spent quota, at one write each.
        cases = (
            ("the first file", mock.patch.object(tarfile.TarFile, "addfile", first_file), self.create),
            ("the middle of a large file", mock.patch.object(tarfile, "copyfileobj", middle), self.create),
            ("the second try", mock.patch.object(Path, "open", full_copy),
             lambda number: self.during(number, change)),
            ("the manifest", mock.patch.object(installation_parts, "atomic_write", side_effect=no_space()), self.create),
            ("the final rename", mock.patch.object(recovery.os, "rename", last_rename), self.create),
            ("a store", mock.patch.object(installation_parts, "_copy_store", side_effect=sqlite_full()), self.create))
        for number, (name, stand_in, backup) in enumerate(cases, 131):
            with self.subTest(name):
                with stand_in, self.assertRaises(DomainError) as raised:
                    backup(number)
                error = raised.exception
                self.assertEqual(error.code, "backup_incomplete")
                self.assertEqual(error.details["owner_message"], NO_SPACE)
                with self.db.transaction() as unit:
                    row = unit.repository("backup_runs").get(uid(number))
                self.assertEqual((row["state"], row["error_json"]["details"]["owner_message"]), ("failed", NO_SPACE))
                self.assertEqual(sorted(item.name for item in destination.iterdir()), [uid(130)])
                store = recovery.BackupStore(self.db, self.paths, destination, extensions=NO_EXTENSIONS)
                self.assertEqual(store.verify(uid(130))["installation"], older["installation"])
        self.assertGreater(written[0], 1024 * 1024)
        self.assertTrue(self.create(140)["complete"])

    def test_a_full_temporary_folder_while_the_new_backup_is_checked_says_so_and_leaves_nothing(self):
        older = self.create(144)
        destination = self.box / "backups"
        temporary = Path(tempfile.mkdtemp(dir=self.box))
        copied, make = shutil.copyfileobj, private_files.temporary_folder
        written = []

        def checking():
            return any(temporary.glob("qorqut-backup-verify-*"))

        def half_copied(source, target, *rest):
            if written or not checking():
                return copied(source, target, *rest)
            written.append(target.write(source.read(4096)))
            target.flush()
            raise OSError(errno.ENOSPC, "No space left on device")

        def no_folder(*arguments, prefix=None, **options):
            if prefix == "qorqut-backup-verify-":
                raise OSError(errno.ENOSPC, "No space left on device")
            return make(*arguments, prefix=prefix, **options)

        # Stand-ins: no space in the temporary folder, at one write each.
        cases = (("the copy of the database", mock.patch.object(shutil, "copyfileobj", half_copied)),
                 ("the folder for that copy", mock.patch.object(private_files, "temporary_folder", no_folder)))
        for number, (name, stand_in) in enumerate(cases, 145):
            with self.subTest(name):
                with mock.patch.object(tempfile, "tempdir", str(temporary)), stand_in, \
                        self.assertRaises(DomainError) as raised:
                    self.create(number)
                self.assertEqual(raised.exception.details["owner_message"], NO_SPACE)
                with self.db.transaction() as unit:
                    row = unit.repository("backup_runs").get(uid(number))
                self.assertEqual((row["state"], row["error_json"]["details"]["owner_message"]), ("failed", NO_SPACE))
                self.assertEqual(sorted(item.name for item in destination.iterdir()), [uid(144)])
                self.assertEqual(list(temporary.iterdir()), [])
        self.assertEqual(written, [4096])
        store = recovery.BackupStore(self.db, self.paths, destination, extensions=NO_EXTENSIONS)
        self.assertEqual(store.verify(uid(144))["installation"], older["installation"])
        self.assertTrue(self.create(147)["complete"])

    def test_the_row_of_a_failed_backup_is_written_when_the_unfinished_copy_is_gone(self):
        destination = self.box / "backups"
        # Stand-ins: no space at the manifest, and none for the row while the unfinished copy takes it.
        remember = unwritable_rows(lambda: any(destination.glob(".incomplete-*")))
        with mock.patch.object(installation_parts, "atomic_write",
                               side_effect=OSError(errno.ENOSPC, "No space left on device")), \
                mock.patch.object(recovery.BackupStore, "_remember", remember), \
                self.assertRaises(DomainError) as raised:
            self.create(142)

        self.assertEqual(raised.exception.details["owner_message"], NO_SPACE)
        with self.db.transaction() as unit:
            row = unit.repository("backup_runs").get(uid(142))
        self.assertEqual((row["state"], row["error_json"]["details"]["owner_message"]), ("failed", NO_SPACE))

    def test_a_row_that_cannot_be_written_leaves_the_first_error(self):
        # Stand-ins: no space at the manifest, and none for the row at any time.
        with mock.patch.object(installation_parts, "atomic_write",
                               side_effect=OSError(errno.ENOSPC, "No space left on device")), \
                mock.patch.object(recovery.BackupStore, "_remember", unwritable_rows(lambda: True)), \
                self.assertRaises(DomainError) as raised:
            self.create(143)

        self.assertEqual((raised.exception.code, raised.exception.details["owner_message"]),
                         ("backup_incomplete", NO_SPACE))
        self.assertIn("Could not record the failed backup.", raised.exception.__notes__)
        self.assertEqual(list((self.box / "backups").iterdir()), [])

    def test_another_fault_of_a_write_is_not_called_lack_of_space(self):
        with mock.patch.object(installation_parts, "atomic_write",
                               side_effect=OSError(errno.EIO, "a fault of the disk")), \
                self.assertRaises(DomainError) as raised:
            self.create(141)  # stand-in: a disk that fails at the manifest

        self.assertNotIn("owner_message", raised.exception.details or {})

    def test_a_list_of_sessions_that_stays_locked_refuses_the_backup_and_says_so(self):
        self.session()
        holder = subprocess.Popen([sys.executable, "-c", HOLDS_THE_LOCK, str(self.paths.expert_agents), "index.lock"],
                                  stdout=subprocess.PIPE)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), b"locked")

        # Stand-in: a shorter limit than the product's, so that the test does not wait it out.
        with mock.patch.object(installation_parts, "INDEX_WAIT", 0.3):
            error = self.refused(lambda: self.create(124), "backup_incomplete", "expert_agents")

        self.assertEqual(error.message, "The part expert_agents holds a session index that is in use: "
                                        f"{EXPERTS}/index.json")
        self.assertTrue(error.retryable)

    def test_the_nightly_job_ends_with_who_was_working(self):
        isolated_cli_environment.isolate(self)
        row, folder = self.session(name="Acme limits")
        self.host(row)
        job = uid(123)
        nightly = NightlyMaintenance(self.db, self.paths, locks=LockPaths.under(self.paths.locks),
                                     extensions=NO_EXTENSIONS, backup_destination=self.box / "backups")
        # Stand-ins: the job's control, and the authority that names the installation.
        control = SimpleNamespace(
            project_id=None, check=lambda: None, remaining_seconds=lambda: 600,
            job={"id": job, "kind": "maintenance.nightly", "definition_ref_json": {"digest": "0" * 64},
                 "principal_id": uid(1)},
            service=SimpleNamespace(database=self.db,
                                    authority=SimpleNamespace(installation=lambda unit: "synthetic")))
        nightly.run(control, {})
        quiesced(self.db, self.paths, lambda proof: nightly.backups.create(job, barrier=proof))

        result = nightly.run(control, {})

        self.assertEqual(result.data["working"],
                         [{"name": "Acme limits", "folder": self.relative(folder), "not_saved": 0}])
        self.assertEqual(result.data["stdout"],
                         'The expert session "Acme limits" was working while this backup was made. Files in its folder '
                         "may not fit together.")
        with self.db.transaction() as unit:
            self.assertEqual(unit.repository("backup_runs").get(job)["manifest_json"]["working"], result.data["working"])

    def test_a_restored_session_that_is_archived_before_it_is_opened_refuses_its_old_key(self):
        isolated_cli_environment.isolate(self)
        row, folder = self.session()
        state = self.host(row)
        old_key = (folder / ".expert/credential").read_text().strip()
        self.create(125)
        close_host(state)
        destination, result = self.rehearse(125)
        database = open_database(SimpleNamespace(database=Path(result["database"])))
        self.addCleanup(database.close)
        # The route's own way in. Stand-in: the class, because the installation of these tests has no class folder.
        caller = ExpertSessionCaller(
            SimpleNamespace(paths=SimpleNamespace(expert_agents=destination / "expert-agents")),
            Authentication(database, SimpleNamespace(runtime=destination / ".runtime")),
            class_lookup=lambda class_id: class_id)

        self.assertEqual(caller.authenticate("Bearer " + old_key).expert_session_id, row["id"])
        SessionStore(destination / "expert-agents").archive(row["id"])

        with self.assertRaises(DomainError) as raised:
            caller.authenticate("Bearer " + old_key)
        self.assertEqual(raised.exception.code, "forbidden")

    def test_the_list_of_sessions_and_the_folders_fit_together(self):
        store = SessionStore(self.paths.expert_agents)
        (replying, _), (removed, gone), = self.session(), self.session()
        read_at_start = (self.paths.expert_agents / "index.json").read_bytes()
        opened = {}
        read = installation_parts._index

        def before_the_first_look(paths):
            found = read(paths)
            if "early" not in opened:
                opened["early"] = self.session()
            return found

        def work():
            store.mark_reply(replying["id"], "2026-12-13T10:00:00+00:00")
            opened["late"] = self.session()
            shutil.rmtree(gone)

        # Stand-in, for the moment only: a session is opened between the first reading of the list and the first look.
        with mock.patch.object(installation_parts, "_index", before_the_first_look):
            metadata = self.during(110, work)

        self.assertTrue(metadata["complete"])
        destination, _ = self.rehearse(110)
        saved = destination / "expert-agents/index.json"
        self.assertEqual(saved.read_bytes(), read_at_start)
        named = {item["path"] for item in metadata["not_saved"]}
        for name in ("early", "late"):
            self.assertIn(self.relative(opened[name][1]), named)
            self.assertFalse(restored(destination, self.relative(opened[name][1])).exists(), name)
        entries = {f"{row['class']}/{row['id']}" for row in json.loads(read_at_start)["sessions"]}
        folders = {f"{path.parent.name}/{path.name}" for path in (destination / "expert-agents/work/limits").iterdir()}
        missing = {name for name in entries if name.startswith("limits/")} - folders
        self.assertEqual({f"{EXPERTS}/work/{name}" for name in missing} - named, set())
        self.assertEqual(folders - entries, set())
        self.assertIn(self.relative(gone), named)

    def host(self, row):
        """Open a session with a real host process; only its client is a stand-in."""
        isolated_cli_environment.tests_on_host_path(self)
        state = self.paths.operations / ".runtime/expert-agents" / row["uuid"]
        runtime = self.runtime(self.paths.operations, self.db)
        # A real key is issued only where the installation has a registered owner.
        with self.db.transaction() as unit:
            if unit.repository("installation").get("service") is None:
                unit.repository("installation").insert(dict(id="service", installation_id=uid(3),
                                                            owner_principal_id=uid(1)))
        # Without the made-up key of ``session``, so that the open issues a real one.
        (SessionStore(self.paths.expert_agents).work_folder(row["id"]) / ".expert/credential").unlink()
        self.addCleanup(close_host, state)
        runtime.open(row["id"])
        return state

    def runtime(self, operations, database):
        class_def = SimpleNamespace(instructions="Work.\n", message_hook="Hook.", tools=SimpleNamespace(web="full"))
        patcher = mock.patch.object(runtime_module, "load_class", lambda root, class_id: class_def)
        patcher.start()  # stand-in: the installation of these tests has no class folder
        self.addCleanup(patcher.stop)
        client = mock.patch.object(runtime_module, "find_executable",
                                   lambda program, env: str(self.box / "no-client" / program))  # never there
        client.start()  # stand-in: no client is installed, and none is asked for its version
        self.addCleanup(client.stop)
        return runtime_module.ExpertRuntime(
            operations_root=operations, store=SessionStore(operations / "expert-agents"),
            classes_root=operations / "expert-agents/classes", endpoint="http://127.0.0.1:1/mcp",
            issue_credential=lambda session, class_id: credentials.issue(database, session, class_id),
            defaults=lambda provider: (None, None), launcher=OnlyTheClientStandsIn(self.box / "client.log"))

    def test_an_open_session_is_said_to_work_and_a_folder_that_a_host_left_is_not(self):
        isolated_cli_environment.isolate(self)
        unnamed, folder = self.session()
        named, _ = self.session(name="Acme limits")
        state = self.host(unnamed)
        self.host(named)

        metadata = self.create(111)

        self.assertTrue(metadata["complete"])
        self.assertEqual(metadata["not_saved"], [])
        working = {item["name"]: item for item in metadata["working"]}
        self.assertEqual(working["Untitled"],
                         {"name": "Untitled", "folder": self.relative(folder), "not_saved": 0})
        self.assertEqual(sorted(working), ["Acme limits", "Untitled"])
        _, result = self.rehearse(111)
        store = recovery.BackupStore(self.db, self.paths, self.box / "backups", extensions=NO_EXTENSIONS)
        self.assertEqual((store.verify(uid(111))["working"], result["working"]), (metadata["working"],) * 2)
        for path, body in self.archived(111).items():
            self.assertNotIn(".runtime/expert-agents", path)

        close_host(state)
        self.assertTrue(state.is_dir())
        self.assertEqual([item["name"] for item in self.create(112)["working"]], ["Acme limits"])

    def test_a_restored_session_opens_takes_a_message_and_keeps_what_the_owner_chose(self):
        isolated_cli_environment.isolate(self)
        store = SessionStore(self.paths.expert_agents)
        row, folder = self.session(name="Acme limits", model="opus", effort="high")
        store.set_state(row["id"], "working")
        (folder / "findings.md").write_bytes(b"found")
        state = self.host(row)
        old_key = (folder / ".expert/credential").read_text().strip()
        row = store.get(row["id"])
        self.create(113)
        close_host(state)
        destination, result = self.rehearse(113)
        self.assertFalse((destination / ".runtime/expert-agents").exists())

        database = open_database(SimpleNamespace(database=Path(result["database"])))
        self.addCleanup(database.close)
        with database.transaction() as uow:  # stand-in: the restored copy put into use, which opens writes
            current = uow.repository("maintenance_state").get("service")
            uow.repository("maintenance_state").update("service", {"state": "open", "message": ""},
                                                       expected_revision=current["revision"])
        authentication = Authentication(database, SimpleNamespace(runtime=destination / ".runtime"))
        # The old key is in the saved database: it works until the session is opened.
        self.assertEqual(authentication.expert_session("Bearer " + old_key).expert_session_id, row["id"])

        restored_store = SessionStore(destination / "expert-agents")
        self.assertEqual(restored_store.get(row["id"]), row)
        runtime = self.runtime(destination, database)
        self.assertEqual((runtime.status(row["id"])["open"], runtime.status(row["id"])["turn_running"]), (False, False))

        for name, leftover in (("without the host's folder", False), ("with the folder a host left", True)):
            with self.subTest(name):
                restored_state = destination / ".runtime/expert-agents" / row["uuid"]
                if leftover:
                    remove(restored_state)
                    shutil.copytree(state, restored_state, ignore=shutil.ignore_patterns("control.sock"))
                self.addCleanup(close_host, restored_state)
                runtime = self.runtime(destination, database)

                self.assertTrue(runtime.open(row["id"])["open"])
                runtime.send(row["id"], "DONE after the restore", uid(900 + leftover))

                work = restored_store.work_folder(row["id"])
                self.assertEqual((work / "findings.md").read_bytes(), b"found")
                kept = restored_store.get(row["id"])
                self.assertEqual({key: kept[key] for key in ("name", "provider", "model", "effort", "state")},
                                 {"name": "Acme limits", "provider": "claude", "model": "opus", "effort": "high",
                                  "state": "working"})
                new_key = (work / ".expert/credential").read_text().strip()
                self.assertNotEqual(new_key, old_key)
                self.assertEqual(authentication.expert_session("Bearer " + new_key).expert_session_id, row["id"])
                with self.assertRaises(DomainError):
                    authentication.expert_session("Bearer " + old_key)
                self.assertIn("DONE after the restore", (self.box / "client.log").read_text())
                close_host(restored_state)


class Transcribed(Case):
    """The recorded expert conversations are saved with the rest of the expert agents, and one that grows while the
    backup is made is saved whole instead of stopping it."""

    ARCHIVE = "operations/expert-agents/transcripts/claude/11111111-1111-4111-8111-111111111111/"
    INFO, PAYLOAD = ARCHIVE + "info.json", ARCHIVE + "payload.raw"

    def transcribed(self, body=b'{"type": "user"}\n'):
        """An archived conversation as the recording writes one: a payload and the note beside it."""
        (self.paths.instance_root / self.ARCHIVE).mkdir(mode=0o700, parents=True)
        self.addCleanup(remove, self.paths.instance_root / "operations/expert-agents/transcripts")
        write(self.paths.instance_root, self.INFO, b'{"client": "claude-code"}\n').chmod(0o600)
        payload = write(self.paths.instance_root, self.PAYLOAD, body)
        payload.chmod(0o600)
        return payload

    def test_the_archive_is_saved_with_the_rest_and_comes_back_equal(self):
        payload = self.transcribed()
        metadata = self.create(103)
        self.assertIs(metadata["complete"], True)
        saved = {item["path"]: item for item in self.manifest(self.box / "backups" / uid(103))["files"]}
        self.assertIn(self.PAYLOAD, saved)
        self.assertIn(self.INFO, saved)
        destination = self.box / "rehearsal"
        self.addCleanup(remove, destination)
        store = recovery.BackupStore(self.db, self.paths, self.box / "backups", extensions=NO_EXTENSIONS)
        store.restore(uid(103), destination)
        self.assertEqual(restored(destination, self.PAYLOAD).read_bytes(), payload.read_bytes())
        self.assertEqual(restored(destination, self.INFO).read_bytes(), b'{"client": "claude-code"}\n')

    def test_a_transcript_that_grows_or_appears_while_the_backup_is_made_does_not_stop_it(self):
        payload = self.transcribed(b"x" * 1000)
        late = "operations/expert-agents/transcripts/codex/01a00000-1111-7111-8111-111111111111/payload.raw"

        def grow():
            with open(payload, "ab") as stream:
                stream.write(b"y" * 1000)
        changes = [grow, lambda: write(self.paths.instance_root, late, b'{"type": "session_meta"}\n')]
        pending = list(changes)

        def check():
            if list((self.box / "backups").glob(".incomplete-*/installation/files.tar")):
                while pending:
                    pending.pop(0)()

        metadata = self.create(104, check=check)
        self.assertEqual(pending, [])
        self.assertIs(metadata["complete"], True)
        # The file that grew after it was looked at is in the archive whole, and only the new folder is named.
        archived = {member.name: body for member, body in members_of(self.box / "backups" / uid(104))}
        self.assertEqual(len(archived[self.PAYLOAD]), 2000)
        saved = next(item for item in self.manifest(self.box / "backups" / uid(104))["files"]
                     if item["path"] == self.PAYLOAD)
        self.assertEqual((saved["size"], saved["sha256"]),
                         (2000, hashlib.sha256(archived[self.PAYLOAD]).hexdigest()))
        self.assertEqual(metadata["not_saved"], [entry("operations/expert-agents/transcripts/codex", CHANGED)])


class LocalTransport:
    """An unencrypted stand-in for restic: it keeps each path of a snapshot below one folder, as restic restores them."""

    def __init__(self, held):
        self.held, self.paths, self.generation = held, [], None

    def initialized(self):
        return True

    def kept(self, path):
        return self.held / Path(path).relative_to("/")

    def snapshots(self, generation=None):
        if not self.paths or generation not in (None, self.generation):
            return []
        return [{"short_id": "fixture", "tags": ["qorqut-generation:" + self.generation],
                 "paths": [str(path) for path in self.paths]}]

    def backup(self, paths, generation, timestamp, *, excludes):
        self.paths, self.generation = paths, generation
        for path in paths:
            shutil.copytree(path, self.kept(path))

    def verify(self):
        pass

    def forget(self, **kept):
        pass

    def dump(self, snapshot, path):
        return self.kept(path).read_text(encoding="utf-8")

    def restore(self, snapshot, raw):
        shutil.copytree(self.held, raw, dirs_exist_ok=True)


class ResticProcess:
    """Stands in for the restic program itself: ``subprocess.run`` of its commands, on a machine five hours behind UTC."""

    def __init__(self):
        self.stored, self.files, self.unreadable, self.taken = {}, {}, False, 0

    def __call__(self, command, *, env, **_):
        words = command[1:] if command[1] == "version" else command[5:]
        output, code = getattr(self, words[words[0] == "--json"])(words[1:], env), 0
        if isinstance(output, int):
            output, code = "", output
        return subprocess.CompletedProcess(command, code, stdout=output, stderr="")

    def version(self, words, env):
        return f"restic {full_recovery.RESTIC_VERSION} stand-in"

    def check(self, words, env):
        return ""

    def snapshots(self, words, env):
        wanted = [set(words[place + 1].split(",")) for place, word in enumerate(words) if word == "--tag"]
        return json.dumps([row for row in self.stored.values() if any(tags <= set(row["tags"]) for tags in wanted)])

    def backup(self, words, env):
        """restic reads ``--time`` in the machine's own zone, and a file it cannot read still leaves a snapshot: exit code 3."""
        self.taken += 1
        zone = "+00:00" if env.get("TZ") == "UTC" else "-05:00"
        self.stored[f"{self.taken:08x}"] = {
            "short_id": f"{self.taken:08x}", "time": words[words.index("--time") + 1].replace(" ", "T") + zone,
            "tags": [words[place + 1] for place, word in enumerate(words) if word == "--tag"], "paths": []}
        self.files.update({str(path): path.read_text() for word in words for path in Path(word).glob("generation.json")
                           if word.startswith("/")})
        return 3 if self.unreadable else ""

    def forget(self, words, env):
        if not words[0].startswith("--"):
            del self.stored[words[0]]
        return ""

    def dump(self, words, env):
        return self.files[words[1]]


class Full(Case):
    def restic(self, store):
        """``store`` with the real restic commands, which ``ResticProcess`` answers."""
        process = ResticProcess()
        store.restic = full_recovery._Restic(store.binary, store.repository, store.password_file, timeout_seconds=60,
                                             installation_tag="installation", earlier_tag="earlier")
        write(store.repository, "config", b"stand-in")
        self.addCleanup(remove, store.repository)
        patch = mock.patch.object(full_recovery, "subprocess", SimpleNamespace(**{**vars(subprocess), "run": process}))
        patch.start()
        self.addCleanup(patch.stop)
        return process

    def test_a_snapshot_without_the_files_restic_could_not_read_never_becomes_a_complete_backup(self):
        store = self.full()
        process = self.restic(store)
        process.unreadable = True
        for attempt in ("first", "again"):
            with self.subTest(attempt):
                with self.assertRaises(DomainError):
                    self.backup(store, 52)
                self.assertEqual(self.row(52)["state"], "failed")
                self.assertEqual(stored_generations(store), [])
        process.unreadable = False
        self.assertIs(self.backup(store, 52)["complete"], True)
        self.assertEqual([row["generation_id"] for row in stored_generations(store)], [uid(52)])

    def test_the_time_of_a_full_backup_does_not_move_with_the_zone_of_the_machine(self):
        store = self.full()
        self.restic(store)
        store.clock = lambda: "2026-11-01T12:00:00Z"
        self.assertEqual(self.backup(store, 53)["created_at"], "2026-11-01T12:00:00+00:00")

    def full(self):
        password = write(self.box, "password", b"fixture\n")
        password.chmod(0o600)
        # Never run: the transport replaces restic itself.
        binary = write(self.box, "restic", b"#!/bin/false\n")
        binary.chmod(0o700)
        store = FullRecoveryStore(self.db, self.paths, extensions=NO_EXTENSIONS, repository=self.box / "repository",
                                  password_file=password, authority_staging=self.box / "staging",
                                  restic=ResticBinary(binary, hashlib.sha256(binary.read_bytes()).hexdigest()),
                                  initialize_repository=True)
        store.binary, store.restic = store.restic.binary, LocalTransport(self.box / "held")
        return store

    def test_a_full_backup_holds_every_part_and_the_project_code_is_not_left_out(self):
        store = self.full()
        created = quiesced(self.db, self.paths, lambda proof: store.create(uid(40), quiescence=nullcontext(proof)))
        for result in (created, store.verify(uid(40))):
            self.assertIs(result["complete"], True)
            self.assertEqual(sorted(result["contents"]), sorted(SAVED_NAMES))
            left = [row["part"] for row in result["left_out"]]
            self.assertNotIn("project_code", left)
            self.assertIn("connections", left)
        row = self.row(40)
        self.assertEqual((row["state"], row["path"]), ("complete", str(self.box / "repository")))
        self.assertIs(row["manifest_json"]["complete"], True)
        destination = self.box / "rehearsal"
        result = store.restore(uid(40), destination)
        self.assertEqual(result["scope"], "installation_without_secrets")
        for name, body in FILES.items():
            self.assertEqual(restored(destination, name).read_bytes(), body, name)


    def row(self, number):
        with self.db.transaction() as unit:
            return unit.repository("backup_runs").get(uid(number))

    def backup(self, store, number):
        return quiesced(self.db, self.paths, lambda proof: store.create(uid(number), quiescence=nullcontext(proof)))

    def test_a_full_backup_that_restic_did_not_keep_is_not_recorded_as_complete(self):
        fault = DomainError("invalid_backup", "Encrypted recovery repository command failed")
        # Stand-ins: restic fails to store, fails its check, or does not list what it was given.
        for number, (name, patch) in enumerate((("backup", {"side_effect": fault}), ("verify", {"side_effect": fault}),
                                                ("snapshots", {"return_value": []})), 42):
            with self.subTest(name):
                store = self.full()
                with mock.patch.object(store.restic, name, **patch), self.assertRaises(DomainError) as raised:
                    self.backup(store, number)
                row = self.row(number)
                self.assertEqual((row["state"], row["error_json"]["code"]), ("failed", raised.exception.code))

    def test_the_row_of_a_full_backup_is_written_when_its_staging_is_gone(self):
        full = OSError(errno.ENOSPC, "No space left on device")
        for number, always in ((50, False), (51, True)):
            with self.subTest(always=always):
                store = self.full()
                staging = store.authority_staging / uid(number)
                remember = recovery.BackupStore._remember

                def outer_row(kept, generation, state, **options):
                    # Only the full backup's own row, which names the repository.
                    if options.get("path") and (always or staging.exists()):
                        with mock.patch.object(kept.database, "transaction", side_effect=sqlite_full()):
                            return remember(kept, generation, state, **options)
                    return remember(kept, generation, state, **options)

                # Stand-ins: no space for restic's repository, and none for the row while the staging takes it.
                with mock.patch.object(store.restic, "backup", side_effect=full), \
                        mock.patch.object(recovery.BackupStore, "_remember", outer_row), \
                        self.assertRaises(DomainError) as raised:
                    self.backup(store, number)

                self.assertEqual(raised.exception.details["owner_message"], NO_SPACE)
                if not always:
                    row = self.row(number)
                    self.assertEqual((row["state"], row["error_json"]["details"]["owner_message"]), ("failed", NO_SPACE))
                self.assertFalse(staging.exists())

    def test_a_retry_that_finds_a_good_snapshot_records_it_as_complete(self):
        fault = DomainError("invalid_backup", "Encrypted recovery repository command failed")
        for number, version in ((48, 3), (49, 2)):
            with self.subTest(version=version):
                store = self.full()
                # Stand-in: restic stores the snapshot and then fails its check once.
                with mock.patch.object(store.restic, "verify", side_effect=fault), self.assertRaises(DomainError):
                    self.backup(store, number)
                self.assertEqual(self.row(number)["state"], "failed")
                if version == 2:  # the snapshot as the earlier code wrote it
                    record = store.restic.kept(store.authority_staging / uid(number) / "generation.json")
                    data = json.loads(record.read_bytes())
                    for key in ("product", "installation", "contents", "left_out", "not_recognised", "not_saved", "working"):
                        del data[key]
                    record.write_bytes(canonical_bytes({**data, "schema_version": 2}) + b"\n")

                result = self.backup(store, number)

                row = self.row(number)
                self.assertEqual((row["state"], row["path"], row["error_json"]),
                                 ("complete", str(self.box / "repository"), None))
                self.assertIs(row["manifest_json"]["complete"], version == 3)
                self.assertIs(result["complete"], version == 3)
                shutil.rmtree(self.box / "held")

    @LINUX
    def test_a_failed_restore_of_a_deep_tree_tells_its_own_fault_and_leaves_nothing(self):
        folder = self.paths.instance_root / OTHER
        folder.mkdir(mode=0o700, parents=True)
        self.addCleanup(remove, folder)
        for _ in range(1500):
            folder /= "a"
            folder.mkdir()
        store = self.full()
        self.backup(store, 50)
        fault = DomainError("invalid_restore", "a fault after every file is placed")
        # Stand-in: that fault, raised where the rehearsal is marked incomplete.
        with mock.patch.object(store.context, "mark_incomplete", side_effect=fault), \
                self.assertRaises(DomainError) as raised:
            store.restore(uid(50), self.box / "failed")
        self.assertIs(raised.exception, fault)
        self.assertEqual([name for name in os.listdir(self.box) if name.startswith(".full-recovery-")], [])
        self.assertFalse((self.box / "failed").exists())

    def test_a_process_that_ends_before_restic_has_stored_leaves_no_complete_row(self):
        store = self.full()
        # Stand-in: the process ends, which no handler of an ordinary fault sees.
        with mock.patch.object(store.restic, "backup", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.backup(store, 45)
        self.assertIsNone(self.row(45))

    def test_a_fault_of_the_capture_is_recorded_and_a_fault_of_the_pruning_changes_nothing(self):
        source, aside = self.paths.instance_root / "config/agentic-layer.json", self.box / "aside"
        source.rename(aside)
        try:
            with self.assertRaises(DomainError):
                self.backup(self.full(), 46)
        finally:
            aside.rename(source)
        self.assertEqual(self.row(46)["state"], "failed")
        store = self.full()
        fault = DomainError("invalid_backup", "Encrypted recovery repository command failed")
        with mock.patch.object(store.restic, "forget", side_effect=fault), self.assertRaises(DomainError):
            self.backup(store, 47)
        self.assertEqual(self.row(47)["state"], "complete")

    def test_project_code_that_the_snapshot_names_must_come_back(self):
        code = write(self.paths.operations, "projects/alpha/code/main.py", b"print()\n")
        self.addCleanup(shutil.rmtree, code.parent)
        store = self.full()
        quiesced(self.db, self.paths, lambda proof: store.create(uid(41), quiescence=nullcontext(proof)))
        store.restore(uid(41), self.box / "whole")
        self.assertEqual((self.box / "whole/projects/alpha/code/main.py").read_bytes(), b"print()\n")
        shutil.rmtree(store.restic.kept(code.parent))
        with self.assertRaises(DomainError) as raised:
            store.restore(uid(41), self.box / "lacking")
        self.assertEqual((raised.exception.code, raised.exception.details), ("invalid_restore", {"path": str(code.parent)}))
        self.assertFalse((self.box / "lacking").exists())


class Tables(unittest.TestCase):
    def test_a_filled_extension_table_comes_back_and_its_old_database_copies_are_left_out(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        paths = build(home, tables=(ROW,))
        self.assertTrue(list((paths.instance_root / "extension-backups").rglob("*.sqlite3")))
        with closing(open_database(paths)) as db:
            with db.transaction() as unit:
                unit.repository("tablenote_items").insert(dict(id=uid(50), label="kept row"))
            store = recovery.BackupStore(db, paths, extensions=NO_EXTENSIONS)
            metadata = quiesced(db, paths, lambda proof: store.create(uid(50), barrier=proof))
            self.assertIn("database_copies", [row["part"] for row in metadata["left_out"]])
            self.assertEqual(metadata["not_recognised"], [])
            store.restore(uid(50), home / "rehearsal")
        with closing(sqlite3.connect(home / "rehearsal/.runtime/operations.sqlite3")) as connection:
            self.assertEqual(connection.execute("SELECT label FROM tablenote_items").fetchall(), [("kept row",)])


class Versions(Case):
    def stamped(self, saved, number, created, *, version=3):
        """A copy of the sealed generation. Version 2 is the same without what version 3 added."""
        folder = saved / uid(number)
        shutil.copytree(self.sealed, folder)
        data = json.loads((folder / "generation.json").read_bytes())
        data.update(generation_id=uid(number), created_at=created, schema_version=version)
        if version == 2:
            shutil.rmtree(folder / "installation")
            for key in ("product", "installation", "contents", "left_out", "not_recognised", "not_saved", "working"):
                del data[key]
        (folder / "generation.json").write_bytes(canonical_bytes(data) + b"\n")

    def test_a_version_2_backup_stays_readable_incomplete_and_kept_on_its_own(self):
        saved = self.box / "saved"
        # Two of each version on one day: the newest of each is kept.
        for number, hour, version in ((71, 1, 2), (72, 2, 2), (73, 3, 3), (74, 4, 3)):
            self.stamped(saved, number, f"2026-11-01T0{hour}:00:00Z", version=version)
        store = recovery.BackupStore(self.db, self.paths, saved, extensions=NO_EXTENSIONS)
        metadata = store.verify(uid(72))
        self.assertEqual((metadata["schema_version"], metadata["complete"]), (2, False))
        self.assertEqual(metadata["contents"], {part.name: {"state": "missing", "name": part.owner}
                                                for part in installation_parts.SAVED})
        result = store.restore(uid(72), self.box / "rehearsal")
        self.assertIs(result["complete"], False)
        self.assertFalse((self.box / "rehearsal/agentic").exists())
        self.assertEqual(store.prune(daily=1, weekly=1), [uid(71), uid(73)])
        self.assertEqual(sorted(item.name for item in saved.iterdir()), [uid(72), uid(74)])


if __name__ == "__main__":
    unittest.main()
