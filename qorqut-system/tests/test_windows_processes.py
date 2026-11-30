"""Processes on Windows: a job object that stops everything a process started, the observations of another process,
and a session host that outlives the server that started it.

These tests run on Windows only. They state what the layer must do there: the processes a server starts end with it
when it stops them, a host it starts lives on after it, and a second server finds that host again and stops it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from qorqut_system import processes
from qorqut_system.errors import UnsupportedSystem

import windows_helpers as helpers

PYTHON = sys.executable
SLEEP = [PYTHON, "-c", "import time; time.sleep(120)"]
A_CHILD_OF_MINE = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
print(child.pid, flush=True)
time.sleep(120)
"""
NO_CONSOLE = """
import ctypes
print(bool(ctypes.windll.kernel32.GetConsoleWindow()), flush=True)
import time; time.sleep(120)
"""
A_SERVER_THAT_STARTS_A_HOST = """
import json, subprocess, sys, time
from qorqut_system import processes
from qorqut_system.errors import UnsupportedSystem
folder, record = sys.argv[1], sys.argv[2]
host = processes.start_in_background([sys.executable, "-c", "import time; time.sleep(120)"],
                                     env={**__import__("os").environ, "QORQUT_FOLDER_ROOT": folder},
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, outlive_caller=True)
with open(record, "w") as stream:
    json.dump({"pid": host.pid, "identity": processes.identity(host.pid)}, stream)
"""


class Started(unittest.TestCase):
    """Starts children that the test stops again, and waits for an observation to become possible."""

    def setUp(self):
        self.started = []

    def tearDown(self):
        for process in self.started:
            if process.poll() is None:
                try:
                    processes.stop_process_group(process)
                except Exception:
                    process.kill()

    def start(self, argv=None, **options):
        options.setdefault("stdin", subprocess.DEVNULL)
        options.setdefault("stdout", subprocess.DEVNULL)
        options.setdefault("stderr", subprocess.DEVNULL)
        process = processes.start_in_background(argv or list(SLEEP), **options)
        self.started.append(process)
        return process

    def wait_for(self, check, message, timeout=20.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                value = check()
            except (ProcessLookupError, FileNotFoundError):
                value = None
            if value:
                return value
            time.sleep(0.05)
        self.fail(message)

    def gone(self, pid):
        try:
            processes.identity(pid)
        except (ProcessLookupError, FileNotFoundError):
            return True
        return False


@unittest.skipUnless(helpers.WINDOWS, "job objects and the process of Windows")
class StartedProcesses(Started):
    def test_a_child_of_a_child_ends_with_the_job(self):
        process = self.start([PYTHON, "-c", A_CHILD_OF_MINE], stdout=subprocess.PIPE, text=True)
        grandchild = int(process.stdout.readline())
        self.wait_for(lambda: processes.identity(grandchild), "the second process did not start")
        processes.stop_process_group(process)
        self.wait_for(lambda: self.gone(grandchild), "a process the child started outlived the job it was in")

    def test_a_stop_by_process_id_ends_the_child_as_well(self):
        """The program's first act is to start a child, and a started program is suspended until its job holds it, so
        nothing it starts can escape: the id form ends the program and that child."""
        process = self.start([PYTHON, "-c", A_CHILD_OF_MINE], stdout=subprocess.PIPE, text=True)
        child = int(process.stdout.readline())
        self.wait_for(lambda: processes.identity(child), "the second process did not start")
        self.assertIsNotNone(processes.identity(process.pid))
        processes.kill_process_group(process.pid)
        self.wait_for(lambda: self.gone(process.pid), "the process itself was not ended")
        self.wait_for(lambda: self.gone(child), "the child started at once outlived the stop by its id")

    def test_a_process_without_a_job_is_ended_alone(self):
        """A program started to outlive its caller has no job, so the id form ends that one process and nothing else."""
        process = self.start([PYTHON, "-c", A_CHILD_OF_MINE], stdout=subprocess.PIPE, text=True, outlive_caller=True)
        child = int(process.stdout.readline())
        self.wait_for(lambda: processes.identity(child), "the second process did not start")
        try:
            processes.kill_process_group(process.pid)
            self.wait_for(lambda: self.gone(process.pid), "the process was not ended")
            self.assertFalse(self.gone(child))
        finally:
            processes.kill_pid(child)

    def test_the_job_of_a_process_is_named_after_its_identity(self):
        """A reused process id names no job, because the job of a process is named after its identity and not its id."""
        from qorqut_system import processes_windows       # the facade carries the public names only
        first = self.start()
        second = self.start()
        one = self.wait_for(lambda: processes.identity(first.pid), "the first process did not start")
        other = self.wait_for(lambda: processes.identity(second.pid), "the second process did not start")
        self.assertNotEqual(one, other)
        self.assertEqual(processes_windows._job_name(first.pid), "Local\\qorqut-" + one)
        self.assertNotEqual(processes_windows._job_name(first.pid), processes_windows._job_name(second.pid))

    def test_a_started_program_is_let_run(self):
        """A start returns a program that runs, not one left suspended where it was created."""
        process = self.start([PYTHON, "-c", "print('up', flush=True); import time; time.sleep(120)"],
                             stdout=subprocess.PIPE, text=True)
        self.assertEqual(process.stdout.readline().strip(), "up")

    def test_the_started_process_gets_no_console_window(self):
        process = self.start([PYTHON, "-c", NO_CONSOLE], stdout=subprocess.PIPE, text=True)
        self.assertEqual(process.stdout.readline().strip(), "False")
        self.assertIsNone(process.poll())

    def test_the_started_process_is_detached_from_the_caller(self):
        process = self.start()
        self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        self.assertEqual(processes.parent_pid(process.pid), os.getpid())
        self.assertIsNone(process.poll())
        self.assertFalse(processes.is_zombie(process.pid))

    def test_a_live_process_has_an_identity_of_its_creation_and_the_boot(self):
        process = self.start()
        token = self.wait_for(lambda: processes.start_token(process.pid), "the process did not start")
        self.assertEqual(processes.identity(process.pid), processes.boot_id() + ":" + token)
        self.assertEqual(processes.identity(process.pid), processes.identity(process.pid))
        other = self.start()
        self.assertNotEqual(processes.identity(other.pid), processes.identity(process.pid))

    def test_a_process_that_is_gone_is_not_identified(self):
        process = self.start([PYTHON, "-c", "pass"])
        process.wait(timeout=30)
        with self.assertRaises(ProcessLookupError):
            processes.identity(process.pid)


@unittest.skipUnless(helpers.WINDOWS, "job objects and the process of Windows")
class AnotherProcess(Started):
    """What a server reads about a process of its own folder: its command line, program, folder, environment, owner."""

    def setUp(self):
        super().setUp()
        self.root = Path(tempfile.mkdtemp(prefix="qorqut-processes-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def child_here(self):
        return self.start([PYTHON, "-c", "import time; time.sleep(120)", "marker-value"],
                          env={**os.environ, "QORQUT_FOLDER_ROOT": str(self.root)}, cwd=self.root)

    def test_a_block_the_process_has_not_converted_yet_is_read(self):
        # A process carries the block its parent wrote for a moment, and there every text is named by its offset from
        # the block's start; reading an offset as an address answers "only part of a ReadProcessMemory request was
        # completed" (299). All three readers add the block's base while the normalized bit is clear, so a read straight
        # after the start answers.
        for _ in range(8):
            process = self.child_here()
            self.assertEqual(os.path.normcase(str(processes.cwd(process.pid))), os.path.normcase(str(self.root)))
            self.assertEqual(processes.cmdline(process.pid)[-1], "marker-value")
            self.assertIn("QORQUT_FOLDER_ROOT", processes.environ(process.pid))

    def test_a_read_of_a_block_still_being_written_is_taken_again(self):
        # A process that has just started, or a runtime rewriting its own block (the MSYS one rewrites its current
        # folder), answers a read with ERROR_PARTIAL_COPY (299) while it changes. The whole read is taken again from the
        # process's own structure, so a read that fails once answers.
        from qorqut_system import processes_windows     # this half needs the system it is written for
        process = self.child_here()
        answered = processes_windows._read_remote
        failed = []

        def partial_copy_once(handle, address, size):
            if not failed:
                failed.append(address)
                raise OSError(299, "Only part of a ReadProcessMemory request was completed")
            return answered(handle, address, size)

        with mock.patch.object(processes_windows, "_read_remote", partial_copy_once):
            self.assertEqual(os.path.normcase(str(processes.cwd(process.pid))), os.path.normcase(str(self.root)))
            self.assertEqual(processes.cmdline(process.pid)[-1], "marker-value")
            self.assertIn("QORQUT_FOLDER_ROOT", processes.environ(process.pid))
        self.assertEqual(len(failed), 1)

    def test_the_command_line_of_another_process_is_read(self):
        process = self.child_here()
        line = self.wait_for(lambda: processes.cmdline(process.pid), "the process did not start")
        self.assertIsInstance(line, list)
        self.assertEqual(line[-1], "marker-value")
        self.assertTrue(line[0].lower().endswith("python.exe"), line[0])

    def test_the_current_folder_of_another_process_is_read(self):
        process = self.child_here()
        folder = self.wait_for(lambda: processes.cwd(process.pid), "the process did not start")
        self.assertEqual(os.path.normcase(str(folder)), os.path.normcase(str(self.root)))

    def test_the_environment_of_another_process_is_read(self):
        process = self.child_here()
        environment = self.wait_for(lambda: processes.environ(process.pid), "the process did not start")
        self.assertEqual(environment.get("QORQUT_FOLDER_ROOT"), str(self.root))

    def test_the_program_the_parent_and_the_owner_are_read(self):
        process = self.child_here()
        self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        self.assertEqual(Path(processes.exe(process.pid)).name.lower(), Path(PYTHON).name.lower())
        self.assertEqual(processes.parent_pid(process.pid), os.getpid())
        self.assertEqual(processes.user_id(), helpers.user_sid())
        self.assertIn(processes.user_id(), processes.uids(process.pid))

    def test_the_process_list_holds_both_processes(self):
        process = self.child_here()
        self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        listed = processes.pids()
        self.assertIn(os.getpid(), listed)
        self.assertIn(process.pid, listed)

    def test_a_process_of_this_folder_is_found_by_it(self):
        process = self.child_here()
        self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        found = {item["pid"]: item["identity"] for item in processes.owned(self.root)}
        self.assertIn(process.pid, found)
        self.assertEqual(found[process.pid], processes.identity(process.pid))
        self.assertNotIn(os.getpid(), found)

    def test_a_process_of_another_folder_is_not_found(self):
        elsewhere = Path(tempfile.mkdtemp(prefix="qorqut-elsewhere-"))
        self.addCleanup(shutil.rmtree, elsewhere, True)
        process = self.start(cwd=elsewhere)
        self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        self.assertNotIn(process.pid, {item["pid"] for item in processes.owned(self.root)})


@unittest.skipUnless(helpers.WINDOWS, "job objects and the process of Windows")
class Stopping(Started):
    def test_an_identified_process_is_stopped(self):
        process = self.start()
        identity = self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        self.assertTrue(processes.stop_identified_process(process.pid, identity))
        self.wait_for(lambda: self.gone(process.pid), "the process was still there after it was stopped")

    def test_a_process_with_another_identity_is_left_alone(self):
        process = self.start()
        self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        self.assertFalse(processes.stop_identified_process(process.pid, "another identity"))
        self.assertFalse(self.gone(process.pid))

    def test_a_process_id_the_layer_must_never_end_is_refused(self):
        for pid in (1, 0, -1, "abc", None, True):
            with self.subTest(pid=pid):
                self.assertFalse(processes.stop_identified_process(pid, "0:0"))

    def test_a_process_this_layer_started_is_ended_by_its_job(self):
        process = self.start()
        self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        processes.terminate_process(process)
        self.wait_for(lambda: process.poll() is not None, "the process was not ended")

    def test_a_forced_stop_ends_the_whole_job(self):
        process = self.start([PYTHON, "-c", A_CHILD_OF_MINE], stdout=subprocess.PIPE, text=True)
        grandchild = int(process.stdout.readline())
        self.wait_for(lambda: processes.identity(grandchild), "the second process did not start")
        processes.kill_process(process)
        self.wait_for(lambda: self.gone(grandchild), "a process of the job was left behind")

    def test_there_is_no_gentle_signal_on_windows(self):
        with self.assertRaises(UnsupportedSystem):
            processes.terminate_pid(os.getpid())

    def test_there_is_no_hang_up_to_ignore(self):
        """A console closing ends no process here, so the Unix call has nothing to set and says so by doing nothing."""
        self.assertIsNone(processes.ignore_hangup())


@unittest.skipUnless(helpers.WINDOWS, "job objects and the process of Windows")
class ASessionHostOutlivesTheServer(unittest.TestCase):
    """A host the server starts lives on after it, and the next server finds it again and stops it."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="qorqut-host-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.record = self.root / "host.json"
        self.stopped = []
        self.addCleanup(self.stop_leftovers)

    def stop_leftovers(self):
        if not self.record.is_file():
            return
        item = json.loads(self.record.read_text())
        try:
            processes.kill_pid(item["pid"])
        except (OSError, KeyError, UnsupportedSystem):
            pass

    def test_a_host_outlives_the_server_and_is_found_and_stopped_again(self):
        server = helpers.child(A_SERVER_THAT_STARTS_A_HOST, self.root, self.record)
        out, err = server.communicate(timeout=60)
        self.assertEqual(server.returncode, 0, err)
        deadline = time.monotonic() + 30.0
        while not self.record.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.record.is_file(), f"the server recorded no host: {out} {err}")
        item = json.loads(self.record.read_text())
        host = self.record_host(item)
        found = {entry["pid"]: entry["identity"] for entry in processes.owned(self.root)}
        self.assertIn(host[0], found, "the second server did not find the host of its folder")
        self.assertEqual(found[host[0]], host[1])
        self.assertTrue(processes.stop_identified_process(*host))
        self.stopped.append(host[0])

    def record_host(self, item):
        pid, identity = int(item["pid"]), item["identity"]
        self.assertEqual(processes.identity(pid), identity, "the host did not outlive the server that started it")
        return pid, identity


class ExplicitEnvironment(unittest.TestCase):
    """A child given an environment of only PATH.

    Windows cannot load its socket layer in a process started without ``SYSTEMROOT``: a Python child fails at once with
    ``WinError 10106``, in the import that opens a socket. The layer gives an explicit environment the folder Windows
    keeps its own programs in, so the same start works here as on the other systems."""

    ENVIRONMENT = {"PATH": os.defpath}
    IMPORTS_A_SOCKET = [PYTHON, "-c", "import socket"]

    def test_a_child_started_in_the_background_can_import_a_socket(self):
        process = processes.start_in_background(self.IMPORTS_A_SOCKET, env=dict(self.ENVIRONMENT),
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _, errors = process.communicate(timeout=60)
        self.assertEqual((process.returncode, errors.decode(errors="replace").strip()), (0, ""))

    def test_a_child_talked_to_over_its_pipes_can_import_a_socket(self):
        with processes.converse(self.IMPORTS_A_SOCKET, env=dict(self.ENVIRONMENT), timeout=60) as talk:
            talk.finish()                       # requires the program to end cleanly



if __name__ == "__main__":
    unittest.main()