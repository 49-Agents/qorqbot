"""An installation made before the email engine came under the extension contract is carried over by
``qorqut.bootstrap.mail_carry_over``, which the launcher and the direct service start run with the installation's own Python:
the engine's private folder ``private/mail-engine/`` (its database, the arrival cursors and what sits beside them) moves by one
rename to ``private/extensions/mail/``, with every name and mode inside kept, while no engine runs. A folder that cannot be
moved stays exactly where it is for the next start, a folder already in the new place is never replaced, the arrival cursors
survive the move (so mail that arrives after the last note is noted once and none is noted twice), nothing here prints a path
or a value, and nothing raises."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).parent))

from qorqut.bootstrap import mail_carry_over  # noqa: E402
from qorqut.bootstrap.mail_carry_over import MAIL_CARRY_CONFLICT, MAIL_CARRY_FAILED, MAIL_CARRY_RUNNING, carry_over, main  # noqa: E402
from qorqut.mail_engine.arrivals import CURSOR_FILE  # noqa: E402
from qorqut.service import main as service_main  # noqa: E402
from qorqut_system import locks  # noqa: E402

from test_mail_engine_arrivals import SPACING, START, MailArrivalsCase  # noqa: E402

DATABASE = "engine.sqlite3"
# What an engine of the old layout leaves in its folder when it is stopped: the database with its write-ahead files and its lock,
# and the cursors of the note writer. The bytes are made up.
OLD_FILES = {DATABASE: b"made-up database bytes", DATABASE + "-wal": b"made-up log bytes", DATABASE + "-shm": b"made-up index bytes",
             DATABASE + ".lock": b""}
CURSORS = {"version": 3, "cursors": {"fake": {"seq": 2, "epoch": "abcd1234"}, "fastmail_engine": {"seq": 7, "epoch": "ef567890"}},
           "last_note_at": START - 10 * SPACING}


def modes(folder):
    """``{name: permission bits}`` of the folder and every file in it, the folder as ``.``."""
    return {".": stat.S_IMODE(os.lstat(folder).st_mode),
            **{path.name: stat.S_IMODE(os.lstat(path).st_mode) for path in sorted(Path(folder).iterdir())}}


def contents(folder):
    return {path.name: path.read_bytes() for path in sorted(Path(folder).iterdir())}


def old_folder(instance, cursors=CURSORS):
    """The old layout under ``instance``: a 0700 folder with 0600 files; returns the folder."""
    private = instance / "private"
    folder = private / "mail-engine"
    for directory in (private, folder):
        directory.mkdir(mode=0o700, exist_ok=True)
        os.chmod(directory, 0o700)
    files = dict(OLD_FILES)
    if cursors is not None:
        files[CURSOR_FILE] = json.dumps(cursors, sort_keys=True).encode()
    for name, data in files.items():
        (folder / name).write_bytes(data)
        os.chmod(folder / name, 0o600)
    return folder


class MailCarryOverTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / "instance"
        self.instance.mkdir(mode=0o700)
        os.chmod(self.instance, 0o700)
        self.old = self.instance / "private" / "mail-engine"
        self.folder = self.instance / "private" / "extensions" / "mail"

    def run_carry_over(self):
        """(the answer, what went to standard error)."""
        errors = io.StringIO()
        with redirect_stderr(errors):
            answer = carry_over(self.instance)
        return answer, errors.getvalue()

    def test_nothing_to_carry_changes_nothing_and_says_nothing(self):
        answer, said = self.run_carry_over()
        self.assertEqual((answer, said), (False, ""))
        self.assertFalse((self.instance / "private").exists())
        (self.instance / "private").mkdir(mode=0o700)
        self.assertEqual(self.run_carry_over(), (False, ""))
        self.assertEqual(sorted(path.name for path in (self.instance / "private").iterdir()), [])

    def test_the_folder_moves_with_every_name_mode_and_byte_kept(self):
        old = old_folder(self.instance)
        before_modes, before_contents = modes(old), contents(old)
        answer, said = self.run_carry_over()
        self.assertEqual((answer, said), (True, ""))
        self.assertFalse(os.path.lexists(self.old))
        self.assertEqual((modes(self.folder), contents(self.folder)), (before_modes, before_contents))
        self.assertEqual(before_modes["."], 0o700)
        self.assertEqual({stat.S_IMODE(os.lstat(path).st_mode) for path in (self.folder.parent, self.folder.parent.parent)}, {0o700})
        self.assertEqual(json.loads((self.folder / CURSOR_FILE).read_text()), CURSORS)

    def test_it_is_done_once_and_a_second_run_finds_nothing(self):
        old_folder(self.instance)
        self.assertEqual(self.run_carry_over(), (True, ""))
        before = contents(self.folder)
        self.assertEqual(self.run_carry_over(), (False, ""))
        self.assertEqual(contents(self.folder), before)

    def test_an_empty_folder_already_in_the_new_place_is_replaced_by_the_old_one(self):
        old_folder(self.instance)
        for directory in (self.folder.parent, self.folder):
            directory.mkdir(mode=0o700)
            os.chmod(directory, 0o700)
        self.assertEqual(self.run_carry_over(), (True, ""))
        self.assertFalse(os.path.lexists(self.old))
        self.assertEqual(set(contents(self.folder)), {*OLD_FILES, CURSOR_FILE})

    def test_files_already_in_the_new_place_win_and_the_old_folder_stays(self):
        old = old_folder(self.instance)
        for directory in (self.folder.parent, self.folder):
            directory.mkdir(mode=0o700)
            os.chmod(directory, 0o700)
        (self.folder / DATABASE).write_bytes(b"made-up newer database")
        os.chmod(self.folder / DATABASE, 0o600)
        before_old, before_new = contents(old), contents(self.folder)
        answer, said = self.run_carry_over()
        self.assertEqual((answer, said), (True, MAIL_CARRY_CONFLICT + "\n"))
        self.assertEqual((contents(old), contents(self.folder)), (before_old, before_new))

    def test_a_running_engine_leaves_everything_in_place_until_it_has_stopped(self):
        old = old_folder(self.instance)
        before = contents(old)
        with locks.lock(old, DATABASE + ".lock", exclusive=True, wait=False, create=False):
            answer, said = self.run_carry_over()
            self.assertEqual((answer, said), (True, MAIL_CARRY_RUNNING + "\n"))
            self.assertEqual(contents(old), before)
            self.assertFalse(self.folder.exists())
        self.assertEqual(self.run_carry_over(), (True, ""))
        self.assertEqual(contents(self.folder), before)
        self.assertFalse(os.path.lexists(self.old))

    def test_a_folder_that_is_not_private_is_not_moved(self):
        old = old_folder(self.instance)
        os.chmod(old, 0o755)
        before = contents(old)
        answer, said = self.run_carry_over()
        self.assertEqual((answer, said), (True, MAIL_CARRY_FAILED + "\n"))
        self.assertEqual(contents(old), before)
        self.assertFalse(self.folder.exists())

    def test_a_link_in_the_old_place_is_not_followed(self):
        (self.instance / "private").mkdir(mode=0o700)
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        (elsewhere / "kept.txt").write_bytes(b"not an engine folder")
        self.old.symlink_to(elsewhere)
        answer, said = self.run_carry_over()
        self.assertEqual((answer, said), (True, MAIL_CARRY_FAILED + "\n"))
        self.assertTrue(self.old.is_symlink())
        self.assertEqual(contents(elsewhere), {"kept.txt": b"not an engine folder"})
        self.assertFalse(self.folder.exists())

    def test_the_command_always_exits_zero_and_says_only_fixed_lines(self):
        old_folder(self.instance)
        os.chmod(self.old, 0o755)
        errors, output = io.StringIO(), io.StringIO()
        with redirect_stderr(errors), redirect_stdout(output):
            status = main(["--instance-root", str(self.instance)])
        self.assertEqual((status, output.getvalue(), errors.getvalue()), (0, "", MAIL_CARRY_FAILED + "\n"))
        for line in (MAIL_CARRY_FAILED, MAIL_CARRY_RUNNING, MAIL_CARRY_CONFLICT):
            self.assertNotIn("/", line)
            self.assertIn("email engine", line)

    def test_a_failure_nobody_expected_is_a_fixed_line_and_no_exception(self):
        old_folder(self.instance)
        errors = io.StringIO()
        original = mail_carry_over._carry_over
        mail_carry_over._carry_over = lambda instance: 1 / 0
        self.addCleanup(setattr, mail_carry_over, "_carry_over", original)
        with redirect_stderr(errors):
            self.assertFalse(carry_over(self.instance))
        self.assertEqual(errors.getvalue(), MAIL_CARRY_FAILED + "\n")

    def test_the_direct_start_runs_it_and_asks_for_no_selection_entry(self):
        old_folder(self.instance)
        (self.instance / "config").mkdir(mode=0o700)
        (self.instance / "config" / "extensions.json").write_text(json.dumps({"extensions": []}))
        service_main.carry_over_converted(SimpleNamespace(instance_root=self.instance), None)
        self.assertFalse(os.path.lexists(self.old))
        self.assertEqual(set(contents(self.folder)), {*OLD_FILES, CURSOR_FILE})

    def test_the_direct_start_with_another_selection_file_changes_nothing(self):
        old = old_folder(self.instance)
        elsewhere = self.root / "other.json"
        elsewhere.write_text(json.dumps({"extensions": []}))
        service_main.carry_over_converted(SimpleNamespace(instance_root=self.instance), elsewhere)
        self.assertEqual(set(contents(old)), {*OLD_FILES, CURSOR_FILE})
        self.assertFalse(self.folder.exists())


class CursorsSurviveTheMoveTests(MailArrivalsCase):
    """The note writer reads its cursors from the folder the carry-over moved: mail that came after the last note is noted
    once, and none is noted again."""

    def test_the_mail_after_the_last_note_is_noted_once_and_never_twice(self):
        instance = self.runtime.paths.instance_root
        instance.mkdir(mode=0o700, exist_ok=True)
        for _ in range(3):
            self.source.add(subject="Seen")
        old_folder(instance)
        self.assertTrue(carry_over(instance))
        self.assertFalse(os.path.lexists(instance / "private" / "mail-engine"))
        self.assertEqual(self.cursors(), {"fake": 2, "fastmail_engine": 7})
        self.assertEqual(self.arrivals.run_once(), 1)
        [event] = self.events()
        self.assertEqual([line["subject"] for line in self.mail_of(event)["mailboxes"][0]["messages"]], ["Seen"])
        self.assertEqual(self.mail_of(event)["count"], 1)
        self.assertEqual(self.cursors()["fake"], 3)
        self.later(SPACING + 1)
        self.assertEqual(self.arrivals.run_once(), 0)
        self.later(SPACING + 1)
        self.source.add(subject="New")
        self.assertEqual(self.arrivals.run_once(), 1)
        self.assertEqual([self.mail_of(item)["count"] for item in self.events()], [1, 1])
        self.assertEqual(len(self.events()), 2)


if __name__ == "__main__":
    unittest.main()
