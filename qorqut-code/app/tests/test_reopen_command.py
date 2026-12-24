"""``./qorqbot reopen``, ``status`` and a refused start of the package's launcher, with the real command on a real small store.

The launcher's preparation of a package is left out (no package is built here); its Python is a stand-in for the one in
``runtime/venv`` that runs this test's own."""
import contextlib
import errno
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "distribution"))

import native_launch  # noqa: E402
from qorqut.service import no_room  # noqa: E402
from qorqut.service.main import refused_start  # noqa: E402
from qorqut.service.ownership import InstanceOwnership  # noqa: E402
from qorqut.storage import backup_place, maintenance_gate as gate  # noqa: E402
from qorqut_operations.contracts import DomainError, new_id, utc_now  # noqa: E402

from test_maintenance_gate import Case, OPTION  # noqa: E402
from test_recovery_window import failed_write  # noqa: E402

PLACE = backup_place.KEPT_INSIDE + "\n"


class LauncherCase(Case):
    def setUp(self):
        if sys.platform == "darwin":            # its own temporary folder is too long a path for the browser sockets
            short = mock.patch.object(tempfile, "tempdir", "/tmp")
            short.start()
            self.addCleanup(short.stop)
        super().setUp()
        self.folder = self.root / "a folder" / "qorqbot"
        self.folder.mkdir(parents=True)
        self.paths = self.installation("a folder/qorqbot/instance")
        config = self.paths.instance_root / "config"
        config.mkdir(mode=0o700, exist_ok=True)
        (config / "extensions.json").write_text('{"extensions": []}')
        (config / "extensions.json").chmod(0o600)
        (self.folder / native_launch.INITIALIZATION_RECEIPT).write_text("{}")
        python = self.folder / "runtime/venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(f"#!/bin/sh\n[ \"$1\" = -I ] && shift\nPYTHONPATH='{os.pathsep.join(filter(None, sys.path))}' "
                          f"exec '{sys.executable}' \"$@\"\n")
        python.chmod(0o755)
        for name, value in (("__file__", str(self.folder / "runtime/launch.py")), ("require_platform", lambda runtime: None),
                            ("require_completed_extension_installs", lambda runtime: None),
                            ("require_completed_update", lambda root: None), ("require_prerequisites", lambda env, **_: None),
                            ("bundled", lambda runtime: ()), ("prepare", self.prepared), ("initialize", lambda root, env: {}),
                            ("environment", lambda root, home: dict(os.environ)), ("active", lambda path: self.running)):
            patch = mock.patch.object(native_launch, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.running, self.prepared_times = None, 0

    def prepared(self, root, env):
        self.prepared_times += 1

    def launch(self, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            return native_launch.main(list(arguments)), output.getvalue()

    def refuses(self, text, *arguments):
        before = self.state()
        with self.assertRaisesRegex(RuntimeError, text):
            self.launch("reopen", *arguments)
        self.assertEqual(self.state(), before)


class Reopen(LauncherCase):
    def test_a_finished_restore(self):
        self.close(gate.FULL_RESTORE_MESSAGE)
        gate.record_finished_restore(self.paths, backup_id=new_id(), original_root=self.paths.operations, parts=["database"])
        code, text = self.launch("status")
        self.assertEqual(code, 1)
        self.assertTrue(text.startswith("Stopped\nThe restore is complete."), text)
        self.assertIn(f"\n'{self.folder / 'qorqbot'}' reopen\n", text)
        self.assertEqual(self.launch("reopen"), (0, "Qorqbot is open again. Run ./qorqbot to start.\n"))
        self.assertEqual(self.row()["state"], "open")
        self.assertEqual(self.launch("status"), (1, "Stopped\n" + PLACE))
        self.assertEqual(self.launch("reopen"), (0, "Qorqbot was not closed. Nothing was changed. Run ./qorqbot to start.\n"))

    def test_a_lock_of_an_older_version_asks_first(self):
        self.close()
        self.refuses("run the command again with " + OPTION)
        self.assertEqual(self.launch("reopen", OPTION)[0], 0)
        self.assertIsNone(gate.advice(self.paths))

    def test_an_entry_of_an_older_version_that_a_start_carries_over_is_no_reason_to_refuse(self):
        (self.paths.instance_root / "config/extensions.json").write_text(
            '{"extensions": [{"factory": "qorqut_google_calendar.extension:create", "config": {}}]}')
        self.close()
        self.assertEqual(self.launch("reopen", OPTION)[0], 0)
        self.assertEqual(self.row()["state"], "open")

    def test_what_stays_closed_stays_closed(self):
        self.close(gate.REHEARSAL_MESSAGE)
        self.refuses("It stays closed.")
        self.refuses("It stays closed.", OPTION)
        self.assertNotIn("reopen", self.launch("status")[1])

    def test_not_while_qorqbot_runs(self):
        self.close()
        self.running = {"url": "http://127.0.0.1:1"}                # it is not asked
        self.refuses("Qorqbot is running. Stop it first")
        self.running = None
        ownership = InstanceOwnership(self.paths).acquire()         # started in another way than by this launcher
        self.addCleanup(ownership.release)
        self.refuses(".", OPTION)

    def serves(self, status, answer):
        """A stand-in for the running service, at an address of its own."""
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.path)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(answer.encode())

            def log_message(self, *_):
                pass
        asked, server = [], HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.running = {"url": f"http://127.0.0.1:{server.server_port}", "terminal": True}
        return f"Running at {self.running['url']} from Terminal\n", asked

    def test_a_running_qorqbot_says_what_its_dashboard_says_about_backups(self):
        texts = ["Changes have been paused since the last backup. Restart Qorqbot.", "The backup of 13 December did not finish."]
        first, asked = self.serves(200, json.dumps({"status": "ok", "data": {"notices": [{"text": text} for text in texts]}}))
        self.assertEqual(self.launch("status"), (0, first + "\n".join(texts) + "\n" + PLACE))
        self.assertEqual(asked, ["/api/root/backup-notices"])

    def test_a_running_qorqbot_that_does_not_answer_that_says_nothing_about_it(self):
        self.close()                                                # a backup is at work: the saved gate alone says nothing
        for status, answer in ((503, "{}"), (404, "no"), (200, "no json"), (200, '{"data": null}')):
            with self.subTest(status=status, answer=answer):
                first, _ = self.serves(status, answer)
                self.assertEqual(self.launch("status"), (0, first + PLACE))

    def test_a_stopped_one_says_the_same_from_what_is_saved(self):
        self.execute("INSERT INTO backup_runs (id, path, state, schema_version, checksum, manifest_json, error_json, created_at, "
                     "updated_at) VALUES (?, 'x', 'failed', 1, NULL, '{}', ?, ?, ?)",
                     (new_id(), json.dumps({"code": "timeout", "message": "synthetic"}), utc_now(), utc_now()))
        code, text = self.launch("status")
        self.assertEqual(code, 1)
        self.assertRegex(text, r"\AStopped\nThe backup of .* did not finish\. It took too long\. There is no complete backup yet\.\n"
                         + re.escape(PLACE) + r"\Z")
        self.execute("UPDATE backup_runs SET error_json=?", (json.dumps({"code": "timeout", "message": "synthetic", "closed": True}),))
        self.assertEqual(self.launch("status"), (1, "Stopped\n" + PLACE))

    def test_it_prepares_an_updated_version_first(self):
        self.launch("reopen")
        self.assertEqual(self.prepared_times, 1)

    def test_restore_runs_before_any_set_up_and_says_what_the_command_says(self):
        (self.folder / native_launch.INITIALIZATION_RECEIPT).unlink()
        python = self.folder / "runtime/venv/bin/python"
        python.write_text('#!/bin/sh\nprintf \'{"ok": true, "result": {"text": "%s %s"}}\' "$5" "$*"\n')
        with mock.patch.object(native_launch, "initialize", side_effect=AssertionError("a new installation was set up")):
            code, text = self.launch("restore", "--from", "a folder", "--list")
        self.assertEqual((code, self.prepared_times), (0, 1))
        self.assertIn(f"-m qorqut.storage.restore --instance-root {self.folder / 'instance'} "
                      f"--prepared-root {self.folder / 'runtime'} --from a folder --list", text)
        self.running = {"url": "http://127.0.0.1:1"}
        with self.assertRaisesRegex(RuntimeError, "Qorqbot is running. Stop it first"):
            self.launch("restore", "--from", "a folder", "--list")
        self.running = None
        write = self.folder / native_launch.INITIALIZATION_RECEIPT
        with self.assertRaisesRegex(RuntimeError, "not set up in this folder yet, so there is nothing to back up"):
            self.launch("backup", "--to", "a folder")
        write.write_text("{}")
        self.assertIn(f"-m qorqut.storage.backup --instance-root {self.folder / 'instance'} "
                      f"--prepared-root {self.folder / 'runtime'} --to a folder", self.launch("backup", "--to", "a folder")[1])

    def test_nothing_is_set_up_yet(self):
        (self.folder / native_launch.INITIALIZATION_RECEIPT).unlink()
        self.refuses("not set up in this folder yet")
        self.assertEqual(self.launch("status"), (1, "Stopped\n"))

    def test_the_option_belongs_to_reopen(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit) as stopped:
            self.launch("stop", OPTION)
        self.assertEqual(stopped.exception.code, 2)


class RefusedStart(LauncherCase):
    def start(self, code=3):
        """The launcher's own wait for a service that ends during its start."""
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{probe.getsockname()[1]}"
        with (self.root / "log").open("ab") as log, mock.patch.object(native_launch, "identity", return_value={}), \
                mock.patch("signal.signal"), self.assertRaises(RuntimeError) as refused:
            native_launch.run_service([sys.executable, "-c", f"raise SystemExit({code})"], env=dict(os.environ), cwd=self.folder,
                                      log=log, state=self.root / "app.json", url=url, show=False)
        return str(refused.exception)

    def test_it_says_why_and_names_the_command(self):
        self.close()
        text = self.start()
        self.assertIn("Qorqbot is closed, probably by a backup of an older version", text)
        self.assertIn(f"'{self.folder / 'qorqbot'}' reopen", text)

    def test_a_full_disk_is_named_also_when_the_installation_is_closed(self):
        self.assertEqual((native_launch.NO_ROOM, native_launch.NO_ROOM_TEXT), (no_room.EXIT_NO_ROOM, no_room.TEXT))
        self.assertEqual(self.start(no_room.EXIT_NO_ROOM), no_room.TEXT)
        self.close()
        self.assertEqual(self.start(no_room.EXIT_NO_ROOM), no_room.TEXT)

    def test_the_launcher_itself_names_a_full_disk_only_when_the_system_says_so(self):
        for number in (errno.ENOSPC, errno.EDQUOT):
            self.assertEqual(native_launch.failure_text(OSError(number, "synthetic")), "The disk is full. Free some space. Then try again.")
        self.assertEqual(native_launch.failure_text(OSError(errno.EIO, "synthetic")), no_room.TEXT)
        for error in (RuntimeError("as it is"), ValueError("as it is")):
            self.assertEqual(native_launch.failure_text(error), "as it is")
        self.assertIn("synthetic", native_launch.failure_text(OSError(errno.EACCES, "synthetic")))

    def test_the_service_says_that_the_disk_is_the_reason(self):
        caught = DomainError("storage_error", "synthetic")
        caught.__cause__ = failed_write()
        for error in (failed_write(), caught, OSError(28, "synthetic")):
            with self.assertLogs("qorqut.service.main", "ERROR") as logged:
                self.assertEqual(refused_start(error, 3), no_room.EXIT_NO_ROOM)
            self.assertIn(no_room.TEXT, logged.output[0])
        for error in (None, DomainError("storage_error", "synthetic"), OSError(2, "synthetic")):
            self.assertEqual(refused_start(error, 3), 3)

    def test_any_other_failure_keeps_its_text(self):
        self.assertEqual(self.start(), "Qorqbot exited during startup. Details are in instance/logs/application.log")

    def test_a_version_that_cannot_be_asked_keeps_it_too(self):
        self.close()
        (self.folder / "runtime/venv/bin/python").write_text("#!/bin/sh\necho no json\n")
        self.assertIn("Details are in instance/logs/application.log", self.start())


if __name__ == "__main__":
    unittest.main()
