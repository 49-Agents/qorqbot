"""Processes: start in the background, observe, identify and stop, with everything a process started."""
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from qorqut_system import processes, processes_unix
from qorqut_system.errors import PipeExchange, UnsupportedSystem

WINDOWS = os.name == "nt"
PYTHON = sys.executable
SLEEP = [PYTHON, "-c", "import time; time.sleep(30)"]
# A process that makes the terminal it was given its own controlling terminal, as a shell started on one does, and stays.
ON_A_TERMINAL = "import os, sys, time; os.open(sys.argv[1], os.O_RDWR); time.sleep(30)"


def ended(pid):
    """Whether the process is gone or only its zombie remains."""
    try:
        return processes.is_zombie(pid)
    except (ProcessLookupError, FileNotFoundError):
        return True


class Started(unittest.TestCase):
    """Starts children that the test stops again, and waits for an observation to become possible."""

    def setUp(self):
        self.started = []

    def tearDown(self):
        for process in self.started:
            if process.poll() is None:
                processes.stop_process_group(process)

    def start(self, argv=None, **options):
        options.setdefault("stdin", subprocess.DEVNULL)
        options.setdefault("stdout", subprocess.DEVNULL)
        options.setdefault("stderr", subprocess.DEVNULL)
        process = processes.start_in_background(argv or list(SLEEP), **options)
        self.started.append(process)
        return process

    def wait_for(self, check, message, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                value = check()
            except (ProcessLookupError, FileNotFoundError):
                value = None
            if value:
                return value
            time.sleep(0.02)
        self.fail(message)


class ForkRegistration(unittest.TestCase):
    """A child after a fork must not inherit the store's file locks; where there is no fork, there is nothing to do."""

    @unittest.skipIf(WINDOWS, "Windows has no fork")
    def test_the_registration_reaches_the_runtime(self):
        def callback():
            return None
        with mock.patch.object(processes_unix.os, "register_at_fork") as register:
            processes.register_after_fork(callback)
        register.assert_called_once_with(after_in_child=callback)

    @unittest.skipUnless(WINDOWS, "only Windows has no fork")
    def test_where_there_is_no_fork_there_is_nothing_to_register(self):
        self.assertIsNone(processes.register_after_fork(lambda: None))


class BackgroundProcesses(Started):
    def test_a_started_process_is_alive_and_is_stopped(self):
        process = self.start()
        self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        self.assertIsNone(process.poll())
        processes.stop_process_group(process)
        self.assertIsNotNone(process.poll())

    @unittest.skipIf(WINDOWS, "Windows has no process group and no os.killpg to stand in for")
    def test_a_process_that_already_ended_is_not_an_error(self):
        process = self.start([PYTHON, "-c", "pass"])
        process.wait()
        processes.stop_process_group(process)
        self.assertIsNotNone(process.poll())

    @unittest.skipIf(WINDOWS, "Windows has no process group and no os.killpg to stand in for")
    def test_the_group_is_signalled_even_when_the_leader_has_ended(self):
        process = self.start([PYTHON, "-c", "pass"])
        process.wait()                                       # a leader that has exited, as a caller's loop may find it
        with mock.patch.object(processes_unix.os, "killpg", side_effect=ProcessLookupError) as group:
            processes.stop_process_group(process, even_when_ended=True)
        self.assertEqual(group.call_args_list[0].args, (process.pid, signal.SIGTERM))
        self.assertIsNotNone(process.poll())

    @unittest.skipIf(WINDOWS, "Windows has no process group and no os.killpg to stand in for")
    def test_the_group_is_not_signalled_when_the_caller_does_not_ask(self):
        process = self.start([PYTHON, "-c", "pass"])
        process.wait()
        with mock.patch.object(processes_unix.os, "killpg") as group:
            processes.stop_process_group(process)
        group.assert_not_called()

    def test_identity_names_the_boot_and_the_start(self):
        process = self.start()
        token = self.wait_for(lambda: processes.start_token(process.pid), "the process did not start")
        self.assertEqual(processes.identity(process.pid), processes.boot_id() + ":" + token)
        self.assertEqual(processes.pid_identity(process.pid), f"{process.pid}:{token}")

    def test_boot_and_machine_identity_are_stable(self):
        self.assertTrue(processes.boot_id())
        self.assertEqual(processes.boot_id(), processes.boot_id())
        self.assertTrue(processes.machine_id())
        self.assertTrue(processes.namespace_id())

    @unittest.skipIf(WINDOWS, "Windows has no /proc stat line")
    def test_a_process_id_that_is_not_a_number_is_read_as_the_old_lines_did(self):
        process = self.start()
        fields = self.wait_for(lambda: processes.fields_as_given(process.pid), "the process did not start")
        self.assertEqual(processes.fields_as_given(process.pid)[19], fields[19])
        self.assertFalse(processes.is_zombie_as_given(process.pid))
        if sys.platform == "darwin":
            return      # a Mac's old lines went through the process reader, which converts the value as fields() does
        for value in ("abc", 12.0, None):
            with self.assertRaises(OSError):
                processes.fields_as_given(value)
            with self.assertRaises(OSError):
                processes.is_zombie_as_given(value)

    @unittest.skipIf(WINDOWS, "Windows has no /proc descriptor table")
    def test_the_open_links_of_this_process_are_raw_targets(self):
        descriptor = os.open("/dev/null", os.O_RDONLY)
        self.addCleanup(os.close, descriptor)
        if sys.platform == "darwin":
            self.assertEqual(processes.open_links(os.getpid()), [])     # macOS shows no descriptor table
            return
        self.assertIn("/dev/null", processes.open_links(os.getpid()))
        with self.assertRaises(ValueError):                 # the old line converted the value into the path
            processes.open_links("abc")

    @unittest.skipIf(WINDOWS, "Windows has no process group and no os.killpg to stand in for")
    def test_the_effective_user_is_the_one_the_process_acts_as(self):
        self.assertEqual(processes.effective_user_id(), os.geteuid() if not WINDOWS else None)

    @unittest.skipIf(WINDOWS, "Windows has no process group and no os.killpg to stand in for")
    def test_a_live_process_is_not_a_zombie(self):
        process = self.start()
        self.wait_for(lambda: processes.start_token(process.pid), "the process did not start")
        self.assertFalse(processes.is_zombie(process.pid))

    @unittest.skipIf(WINDOWS, "Windows has no sessions")
    @unittest.skipIf(WINDOWS, "Windows has no process group and no os.killpg to stand in for")
    def test_a_started_process_leads_its_own_session(self):
        process = self.start()
        self.wait_for(lambda: processes.start_token(process.pid), "the process did not start")
        self.assertEqual(os.getsid(process.pid), process.pid)
        self.assertEqual(os.getpgid(process.pid), process.pid)

    @unittest.skipIf(WINDOWS, "the first Windows version cannot read a process group")
    def test_the_process_group_is_read_for_another_process(self):
        process = self.start()
        self.wait_for(lambda: processes.start_token(process.pid), "the process did not start")
        self.assertEqual(processes.process_group(process.pid), process.pid)
        self.assertEqual(processes.process_group(os.getpid()), os.getpgrp())

    @unittest.skipIf(WINDOWS, "Windows has no terminal whose foreground group could be read")
    def test_a_process_without_a_terminal_has_no_foreground_group(self):
        """A process started in a session of its own, as every background one is, has no terminal in front of it."""
        process = self.start()
        self.wait_for(lambda: processes.start_token(process.pid), "the process did not start")
        self.assertEqual(processes.foreground_group(process.pid), -1)

    @unittest.skipIf(WINDOWS, "Windows has no terminal whose foreground group could be read")
    def test_the_foreground_group_of_a_terminal_is_the_group_that_runs_in_it(self):
        import pty                            # imported here: the module needs termios, which Windows does not have

        try:
            master, slave = pty.openpty()
        except OSError:
            self.skipTest("this machine offers no pseudo-terminal")
        self.addCleanup(os.close, master)
        try:
            process = self.start([PYTHON, "-c", ON_A_TERMINAL, os.ttyname(slave)])
        finally:
            os.close(slave)
        self.wait_for(lambda: processes.foreground_group(process.pid) >= 0, "the terminal has no foreground group")
        self.assertEqual(processes.foreground_group(process.pid), processes.process_group(process.pid))

    def test_the_terminal_session_of_a_process_is_read_where_the_system_has_them(self):
        try:
            found = processes.session_id(os.getpid())
        except UnsupportedSystem:
            self.skipTest("this system keeps no terminal sessions")
        self.assertEqual(found, os.getsid(os.getpid()))
        process = self.start()
        self.wait_for(lambda: processes.start_token(process.pid), "the process did not start")
        self.assertEqual(processes.session_id(process.pid), process.pid)

    @unittest.skipIf(WINDOWS, "Windows has no gentle signal for one process")
    def test_one_process_is_asked_to_stop(self):
        process = self.start()
        self.wait_for(lambda: processes.start_token(process.pid), "the process did not start")
        processes.terminate_pid(process.pid)
        self.assertEqual(process.wait(timeout=10), -signal.SIGTERM)

    @unittest.skipIf(WINDOWS, "Windows ends the process without a signal, so it reports an exit code")
    def test_one_process_is_stopped_by_force(self):
        process = self.start()
        self.wait_for(lambda: processes.start_token(process.pid), "the process did not start")
        processes.kill_pid(process.pid)
        self.assertEqual(process.wait(timeout=10), -signal.SIGKILL)

    @unittest.skipIf(WINDOWS, "the first Windows version cannot watch a child exit without reaping it")
    def test_a_child_is_observed_as_exited_without_being_reaped(self):
        process = self.start([PYTHON, "-c", "pass"])
        self.addCleanup(process.wait)
        self.assertTrue(processes.wait_for_exit_without_reaping(process.pid))

    @unittest.skipIf(WINDOWS, "Windows stops the job instead of signalling")
    def test_a_process_that_ignores_the_gentle_signal_is_killed(self):
        script = ("import signal, time\n"
                  "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                  "print('ready', flush=True)\n"
                  "time.sleep(30)\n")
        process = self.start([PYTHON, "-c", script], stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        self.assertEqual(process.stdout.readline().strip(), "ready")
        processes.stop_process_group(process, grace=0.5)
        self.assertIsNotNone(process.poll())

    @unittest.skipIf(WINDOWS, "Windows stops the job instead of signalling")
    def test_stopping_takes_every_process_the_group_started(self):
        script = ("import subprocess, sys, time\n"
                  "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                  "print(child.pid, flush=True)\n"
                  "time.sleep(30)\n")
        process = self.start([PYTHON, "-c", script], stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        child = int(process.stdout.readline().strip())
        self.wait_for(lambda: not ended(child) and processes.start_token(child), "the child did not start")
        processes.stop_process_group(process, grace=1.0)
        self.wait_for(lambda: ended(child), "the process the group started survived the stop", timeout=5)

    @unittest.skipIf(WINDOWS, "Windows has no zombie state")
    def test_an_ended_process_has_no_identity(self):
        process = self.start([PYTHON, "-c", "pass"])
        try:
            self.wait_for(lambda: self.identity_ended(process.pid), "the process kept its identity after it ended")
            self.assertTrue(processes.is_zombie(process.pid))
        finally:
            process.wait()

    @staticmethod
    def identity_ended(pid):
        try:
            processes.pid_identity(pid)
        except (ProcessLookupError, FileNotFoundError):
            return True
        return False


class Observations(Started):
    def setUp(self):
        super().setUp()
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        self.process = self.start(list(SLEEP), cwd=str(self.root),
                                  env=dict(os.environ, QORQUT_TEST_MARKER=str(self.root)))
        self.wait_for(lambda: processes.exe(self.process.pid), "the process did not start")
        if not WINDOWS:
            # Linux names the program of a process a moment before its arguments can be read.
            self.wait_for(lambda: processes.cmdline(self.process.pid), "the process has no command line")

    def test_the_process_list_holds_the_process(self):
        self.assertIn(self.process.pid, processes.pids())

    def test_name_program_and_parent(self):
        pid = self.process.pid
        self.assertEqual(processes.parent_pid(pid), os.getpid())
        self.assertTrue(os.path.samefile(processes.exe(pid), PYTHON))
        name = processes.name(pid)
        self.assertTrue(name)
        self.assertIn(name.lower(), processes.exe(pid).name.lower())

    @unittest.skipIf(WINDOWS, "the first Windows version does not read the other observations")
    def test_command_line_folder_environment_and_owner(self):
        pid = self.process.pid
        self.assertEqual(processes.cmdline(pid), list(SLEEP))
        self.assertEqual(processes.cwd(pid).resolve(), self.root)
        self.assertEqual(processes.environ(pid).get("QORQUT_TEST_MARKER"), str(self.root))
        self.assertIn(os.geteuid(), processes.uids(pid))

    @unittest.skipIf(WINDOWS, "Windows has no stat fields")
    def test_the_stat_fields_agree_with_the_start_token(self):
        values = processes.fields(self.process.pid)
        self.assertEqual(values[19], processes.start_token(self.process.pid))
        self.assertEqual(int(values[1]), os.getpid())

    @unittest.skipIf(WINDOWS, "the first Windows version does not read the sockets of a process")
    def test_the_listening_socket_of_this_process_is_found(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        self.assertTrue(processes.owns_listener(os.getpid(), port, "127.0.0.1"))
        self.assertTrue(processes.owns_listener(os.getpid(), port))
        self.assertFalse(processes.owns_listener(os.getpid(), port + 1, "127.0.0.1"))


class Signalling(unittest.TestCase):
    """Asking a process to stop, and forcing it: only a group this layer made is signalled as a group."""

    @unittest.skipIf(WINDOWS, "Windows has no process group and no os.killpg to stand in for")
    def test_a_group_is_signalled_only_when_asked_and_only_when_the_process_leads_it(self):
        process = mock.Mock(pid=123)
        with mock.patch.object(processes_unix.os, "getpgid", return_value=123), \
                mock.patch.object(processes_unix.os, "killpg") as killpg:
            processes.terminate_process(process, group=False)
            killpg.assert_not_called()
            process.terminate.assert_called_once_with()
            processes.terminate_process(process, group=True)
            killpg.assert_called_once()
            self.assertEqual(killpg.call_args.args[0], 123)
        with mock.patch.object(processes_unix.os, "getpgid", return_value=1), \
                mock.patch.object(processes_unix.os, "killpg") as killpg:
            processes.kill_process(process, group=True)      # not ours: never the group
            killpg.assert_not_called()
            process.kill.assert_called_once_with()

    @unittest.skipIf(WINDOWS, "Windows has no process group and no os.killpg to stand in for")
    def test_a_process_that_has_gone_is_not_an_error(self):
        process = mock.Mock(pid=123)
        with mock.patch.object(processes_unix.os, "getpgid", side_effect=ProcessLookupError):
            processes.terminate_process(process)
        process.terminate.assert_not_called()

    @unittest.skipIf(WINDOWS, "Windows has no process group and no os.killpg to stand in for")
    def test_a_whole_group_is_signalled_by_the_id_it_leads(self):
        import signal
        with mock.patch.object(processes_unix.os, "killpg") as killpg:
            processes.terminate_process_group(123)
            self.assertEqual(killpg.call_args.args, (123, signal.SIGTERM))
            processes.kill_process_group(123)
            self.assertEqual(killpg.call_args.args, (123, signal.SIGKILL))
        with mock.patch.object(processes_unix.os, "killpg", side_effect=ProcessLookupError):
            with self.assertRaises(ProcessLookupError):
                processes.terminate_process_group(123)     # a group that has gone raises, as os.killpg does
            with self.assertRaises(ProcessLookupError):
                processes.kill_process_group(123)

    @unittest.skipIf(WINDOWS, "Windows has no signal of its own to give one process")
    @unittest.skipIf(WINDOWS, "Windows has no process group and no os.killpg to stand in for")
    def test_one_process_is_signalled_by_its_id_and_not_its_group(self):
        import signal
        with mock.patch.object(processes_unix.os, "kill") as kill, \
                mock.patch.object(processes_unix.os, "killpg") as killpg:
            processes.terminate_pid(123)
            self.assertEqual(kill.call_args.args, (123, signal.SIGTERM))
            processes.kill_pid(123)
            self.assertEqual(kill.call_args.args, (123, signal.SIGKILL))
            killpg.assert_not_called()

    @unittest.skipIf(WINDOWS, "Windows has no signal of its own to give one process")
    def test_a_process_that_has_gone_raises_as_its_signal_does(self):
        with mock.patch.object(processes_unix.os, "kill", side_effect=ProcessLookupError):
            with self.assertRaises(ProcessLookupError):
                processes.terminate_pid(123)
            with self.assertRaises(ProcessLookupError):
                processes.kill_pid(123)

    @unittest.skipIf(WINDOWS, "Windows stops the job instead of signalling")
    def test_one_process_is_stopped_by_its_id_alone(self):
        process = processes.start_in_background(list(SLEEP), stdin=subprocess.DEVNULL,
                                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(processes.kill_process, process)
        processes.terminate_pid(process.pid)
        process.wait(timeout=10)
        self.assertIsNotNone(process.poll())
        with self.assertRaises(ProcessLookupError):
            processes.kill_pid(process.pid)

    @unittest.skipIf(WINDOWS, "Windows stops the job instead of signalling")
    def test_the_gentle_signal_stops_a_process_and_the_forced_one_stops_a_stubborn_one(self):
        polite = processes.start_in_background(list(SLEEP), stdin=subprocess.DEVNULL,
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(processes.kill_process, polite)
        processes.terminate_process(polite)
        polite.wait(timeout=10)
        self.assertIsNotNone(polite.poll())
        stubborn = processes.start_in_background([PYTHON, "-c", "import signal, time\n"
                                                  "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                                                  "print('ready', flush=True)\ntime.sleep(30)\n"],
                                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        self.addCleanup(stubborn.stdout.close)
        self.assertEqual(stubborn.stdout.readline().strip(), "ready")
        processes.terminate_process(stubborn)
        time.sleep(0.2)
        self.assertIsNone(stubborn.poll())          # the gentle signal is ignored
        processes.kill_process(stubborn)
        stubborn.wait(timeout=10)
        self.assertIsNotNone(stubborn.poll())

    @unittest.skipIf(WINDOWS, "Windows has no hang-up signal")
    def test_a_hang_up_can_be_ignored(self):
        import signal
        previous = signal.getsignal(signal.SIGHUP)
        self.addCleanup(signal.signal, signal.SIGHUP, previous)
        processes.ignore_hangup()
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)


class Tokens(Started):
    """A token names one process: the same computer, the same process id and the same start."""

    def test_a_token_names_this_process_and_is_alive(self):
        token = processes.process_token()
        host, pid, start = token.rsplit(":", 2)
        self.assertEqual(host, socket.gethostname())
        self.assertEqual(int(pid), os.getpid())
        if not WINDOWS:
            self.assertEqual(start, processes.start_token(os.getpid()))
        self.assertTrue(processes.token_alive(token))

    def test_a_foreign_or_unreadable_token_counts_as_alive_and_a_changed_start_as_gone(self):
        host, pid, start = processes.process_token().rsplit(":", 2)
        self.assertTrue(processes.token_alive(""))
        self.assertTrue(processes.token_alive("nonsense"))
        self.assertTrue(processes.token_alive(f"another-computer:{pid}:{start}"))
        self.assertFalse(processes.token_alive(f"{host}:{pid}:{start}1") if start else False)

    @unittest.skipIf(WINDOWS, "the first Windows version cannot compare a token read through this test")
    def test_the_token_of_a_started_process_is_alive_until_it_is_gone(self):
        process = self.start()
        self.wait_for(lambda: processes.start_token(process.pid), "the process did not start")
        token = f"{socket.gethostname()}:{process.pid}:{processes.start_token(process.pid)}"
        self.assertTrue(processes.token_alive(token))
        processes.stop_process_group(process)
        self.wait_for(lambda: not processes.token_alive(token), "the ended process still reads as alive", timeout=5)


@unittest.skipIf(WINDOWS, "the first Windows version does not list the files a process holds open")
class OpenFileTable(Started):
    def test_the_files_this_process_holds_open_are_listed(self):
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root)
        with (root / "held").open("w"):
            opened = processes.open_files(os.getpid())
        if sys.platform == "darwin":
            self.assertEqual(opened, [])        # macOS shows no descriptor table, so none is found there
            return
        found = [item for item in opened if item.path == root / "held"]
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0].device, found[0].inode), (os.stat(root / "held").st_dev, os.stat(root / "held").st_ino))

    def test_the_flags_tell_a_file_opened_for_writing_from_one_opened_for_reading(self):
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root)
        with (root / "held").open("w") as written, (root / "held").open("rb") as read:
            if sys.platform == "darwin":
                with self.assertRaises(OSError):        # macOS shows no such table
                    processes.open_flags(os.getpid(), str(written.fileno()))
                return
            self.assertEqual(processes.open_flags(os.getpid(), str(written.fileno())) & os.O_ACCMODE, os.O_WRONLY)
            self.assertEqual(processes.open_flags(os.getpid(), str(read.fileno())) & os.O_ACCMODE, os.O_RDONLY)
            closed = str(read.fileno())
        with self.assertRaises(OSError):
            processes.open_flags(os.getpid(), closed)

    def test_the_flags_are_the_octal_number_of_the_kernels_own_table(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        table = root / "proc/42/fdinfo"
        table.mkdir(parents=True)
        (table / "3").write_text("pos:\t0\nflags:\t0102002\nmnt_id:\t29\n")
        (table / "4").write_text("pos:\t0\n")
        with mock.patch.object(processes_unix, "darwin", return_value=False), \
                mock.patch.object(processes_unix, "Path", lambda value: root / str(value).lstrip("/")):
            self.assertEqual(processes_unix.open_flags(42, "3"), 0o102002)
            for missing in ("4", "5"):
                with self.subTest(missing), self.assertRaises(OSError):
                    processes_unix.open_flags(42, missing)



@unittest.skipIf(WINDOWS, "the first Windows version does not scan for the processes of a folder")
class FolderOwnership(unittest.TestCase):
    def test_the_executable_and_the_folder_marker_select_a_process(self):
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root)
        table = {2: {"exe": root / "runtime/python", "env": {}},
                 3: {"exe": Path("/usr/bin/tmux"), "env": {"QORQUT_FOLDER_ROOT": str(root)}},
                 4: {"exe": Path("/usr/bin/node"), "env": {}}}
        with mock.patch.object(processes_unix, "darwin", return_value=False), \
                mock.patch.object(processes_unix, "pids", return_value=list(table)), \
                mock.patch.object(processes_unix, "uids", side_effect=lambda pid: (os.geteuid(),) * 3), \
                mock.patch.object(processes_unix, "is_zombie", return_value=False), \
                mock.patch.object(processes_unix, "identity", side_effect=lambda pid: f"boot:{pid}"), \
                mock.patch.object(processes_unix, "exe", side_effect=lambda pid: table[pid]["exe"]), \
                mock.patch.object(processes_unix, "environ", side_effect=lambda pid: table[pid]["env"]), \
                mock.patch.object(processes_unix, "parent_pid", side_effect=lambda pid: 1):
            found = [item["pid"] for item in processes.owned(root)]
        self.assertEqual(found, [2, 3])


@unittest.skipUnless(WINDOWS, "the first Windows version refuses what it cannot read")
class WindowsLimits(unittest.TestCase):
    def test_operations_without_a_first_windows_version_are_refused(self):
        cases = ((processes.fields, (os.getpid(),)),
                 (processes.foreground_group, (os.getpid(),)),
                 (processes.owns_listener, (os.getpid(), 80, None)),)
        for operation, arguments in cases:
            with self.subTest(operation=operation.__name__):
                with self.assertRaises(UnsupportedSystem) as raised:
                    operation(*arguments)
                self.assertTrue(str(raised.exception))

    def test_the_one_namespace_of_this_system_is_named_and_holds_no_other_pids(self):
        """As on macOS, a system with one process-id namespace names it by its boot and finds no pid read inside another."""
        self.assertTrue(processes.namespace_id().startswith("windows:"))
        self.assertEqual(processes.namespace_pids(), {})

    def test_a_process_outside_a_job_object_cannot_be_stopped(self):
        process = subprocess.Popen([PYTHON, "-c", "import time; time.sleep(30)"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.end, process)
        with self.assertRaises(UnsupportedSystem):
            processes.stop_process_group(process)

    @staticmethod
    def end(process):
        if process.poll() is None:
            process.kill()
        process.wait()


class BoundedConversation(unittest.TestCase):
    """A program is talked to over its pipes, bounded in time and in the bytes it may answer.

    The programs here read and write bytes, so a system that translates text lines in its standard streams does not
    change the answer the conversation compares with."""

    ECHO = [PYTHON, "-c", "import sys\nfor line in sys.stdin.buffer:\n"
                          "    sys.stdout.buffer.write(b'got ' + line)\n"
                          "    sys.stdout.buffer.flush()\n"]

    def test_the_caller_sends_and_reads_each_answer_in_turn(self):
        with processes.converse(self.ECHO, timeout=20) as talk:
            talk.send(b"hello\n")
            talk.expect(b"got hello")
            talk.send(b"again\n")
            talk.expect(b"got again")
            talk.finish()

    def test_an_answer_that_is_not_the_one_expected_is_refused(self):
        with processes.converse(self.ECHO, timeout=20) as talk:
            talk.send(b"hello\n")
            with self.assertRaises(PipeExchange) as caught:
                talk.expect(b"other")
        self.assertEqual(caught.exception.reason, "acknowledgement")

    def test_a_program_that_never_answers_runs_out_of_time(self):
        quiet = [PYTHON, "-c", "import time; time.sleep(30)"]
        with processes.converse(quiet, timeout=0.5) as talk:
            with self.assertRaises(PipeExchange) as caught:
                talk.expect(b"never")
        self.assertEqual(caught.exception.reason, "timeout")

    def test_a_program_that_answers_past_the_bound_is_refused(self):
        noisy = [PYTHON, "-c", "import sys\nfor _ in range(1000):\n"
                               "    sys.stdout.buffer.write(b'x' * 1000)\n"
                               "    sys.stdout.buffer.flush()\n"]
        with processes.converse(noisy, timeout=20, output_bound=4096) as talk:
            with self.assertRaises(PipeExchange) as caught:
                talk.expect(b"never")
        self.assertEqual(caught.exception.reason, "bound")

    def test_a_program_that_ends_before_its_answer_is_refused(self):
        empty = [PYTHON, "-c", "import sys; sys.exit(0)"]
        with processes.converse(empty, timeout=20) as talk:
            with self.assertRaises(PipeExchange) as caught:
                talk.expect(b"never")
        self.assertEqual(caught.exception.reason, "ended")

    @unittest.skipIf(os.name == "nt", "the Windows conversation still waits for its whole limit here")
    def test_a_program_that_closes_its_output_before_it_ends_is_refused_as_ended(self):
        closing = [PYTHON, "-c", "import os, time\nos.close(1)\nos.close(2)\ntime.sleep(0.3)\nos._exit(0)\n"]
        with processes.converse(closing, timeout=10) as talk:
            with self.assertRaises(PipeExchange) as caught:
                talk.expect(b"never")
        self.assertEqual(caught.exception.reason, "ended")

    def test_a_program_that_closes_its_output_and_goes_on_runs_out_of_time(self):
        lingering = [PYTHON, "-c", "import os, time\nos.close(1)\nos.close(2)\ntime.sleep(30)\n"]
        with processes.converse(lingering, timeout=1) as talk:
            began = time.monotonic()
            with self.assertRaises(PipeExchange) as caught:
                talk.expect(b"never")
            took = time.monotonic() - began
        self.assertEqual(caught.exception.reason, "timeout")
        self.assertLess(took, 4, "the wait went on past its limit of one second")

    def test_a_line_written_before_the_output_closed_is_still_read(self):
        last = [PYTHON, "-c", "import os\nos.write(1, b'done\\n')\nos.close(1)\nos.close(2)\n"]
        with processes.converse(last, timeout=20) as talk:
            talk.expect(b"done")
            talk.finish()

    def test_a_line_is_read_although_the_error_output_closed_before_it(self):
        half = [PYTHON, "-c", "import os, time\nos.close(2)\ntime.sleep(0.3)\nos.write(1, b'done\\n')\n"]
        with processes.converse(half, timeout=20) as talk:
            talk.expect(b"done")
            talk.finish()

    def test_a_line_that_arrived_during_a_send_counts_although_the_output_is_closed(self):
        early = [PYTHON, "-c", "import os, sys, time\nos.write(1, b'done\\n')\nos.close(1)\nos.close(2)\n"
                               "time.sleep(0.3)\nsys.stdin.buffer.read(1048576)\n"]
        with processes.converse(early, timeout=20) as talk:
            talk.send(b"x" * 1048576)
            talk.expect(b"done")
            talk.finish()

    def test_a_program_that_ends_dirty_is_refused(self):
        failing = [PYTHON, "-c", "import sys; sys.stdout.buffer.write(b'junk\\n'); "
                                 "sys.stdout.buffer.flush(); sys.exit(3)"]
        with processes.converse(failing, timeout=20) as talk:
            with self.assertRaises(PipeExchange) as caught:
                talk.finish()
        self.assertEqual(caught.exception.reason, "dirty")

    def test_the_callers_abort_word_reaches_a_program_that_is_still_running(self):
        abortable = [PYTHON, "-c", "import sys\nfor line in sys.stdin.buffer:\n"
                                   "    if line.strip() == b'stop':\n"
                                   "        sys.stdout.buffer.write(b'stopped\\n')\n"
                                   "        sys.stdout.buffer.flush()\n"
                                   "        sys.exit(9)\n"]
        with processes.converse(abortable, timeout=20) as talk:
            talk.abort(b"stop\n")
            talk.expect(b"stopped")
            with self.assertRaises(PipeExchange) as caught:
                talk.finish()
        self.assertEqual(caught.exception.reason, "dirty")

    def test_a_send_larger_than_the_pipe_is_drained_while_it_waits(self):
        script = ("import sys, time\n"
                  "sys.stdout.buffer.write(b'ready\\n')\n"
                  "sys.stdout.buffer.flush()\n"
                  "time.sleep(0.2)\n"
                  "seen = 0\n"
                  "for line in sys.stdin.buffer:\n"
                  "    seen += len(line)\n"
                  "    if seen >= 262144:\n"
                  "        break\n"
                  "sys.stdout.buffer.write(b'got %d\\n' % seen)\n"
                  "sys.stdout.buffer.flush()\n")
        with processes.converse([PYTHON, "-c", script], timeout=20) as talk:
            talk.expect(b"ready")
            line = b"x" * 1023 + b"\n"
            talk.send(line * 256)
            talk.expect(b"got 262144")
            talk.finish()

    def test_a_program_that_is_given_up_on_gets_time_to_end_by_itself(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        marker = root / "marker"
        script = ("import sys, time\n"
                  "rest = sys.stdin.buffer.read()\n"
                  "time.sleep(0.3)\n"
                  "open(sys.argv[1], 'wb').write(b'ended')\n")
        talk = processes.converse([PYTHON, "-c", script, str(marker)], timeout=20)
        try:
            talk.abort(b"abort\n")
        finally:
            talk.close()
        self.assertTrue(marker.exists(), "the program was killed before it could end by itself")

    def test_a_line_that_arrives_after_the_deadline_is_refused(self):
        late = [PYTHON, "-c", "import sys, time\ntime.sleep(0.4)\n"
                              "sys.stdout.buffer.write(b'late\\n')\n"
                              "sys.stdout.buffer.flush()\n"]
        with processes.converse(late, timeout=0.2) as talk:
            started = time.monotonic()
            with self.assertRaises(PipeExchange) as caught:
                talk.expect(b"late")
            elapsed = time.monotonic() - started
        self.assertEqual(caught.exception.reason, "timeout")
        self.assertLess(elapsed, 0.35, "the wait did not refuse at the deadline")


if __name__ == "__main__":
    unittest.main()


class OutputWaiting(unittest.TestCase):
    """A program's output stream is waited on before it is read, whichever way this system answers that.

    The program writes one byte after a moment, so the first wait has nothing to see and the later ones have; it then
    ends, which closes its end of the pipe."""

    SLOW = [PYTHON, "-c", "import sys,time\ntime.sleep(0.4)\n"
                         "sys.stdout.buffer.write(b'x')\nsys.stdout.buffer.flush()\n"]

    def test_a_waiter_says_when_a_read_will_not_block_and_when_the_writer_has_closed(self):
        process = processes.start_in_background(self.SLOW, stdin=subprocess.DEVNULL,
                                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(self.end, process)
        waiter = processes.output_waiter(process.stdout)
        self.addCleanup(waiter.close)
        self.addCleanup(process.stdout.close)
        self.assertFalse(waiter.wait(0.05))
        self.assertTrue(waiter.wait(20.0))
        self.assertEqual(os.read(process.stdout.fileno(), 1), b"x")
        self.assertTrue(waiter.wait(20.0))
        self.assertEqual(os.read(process.stdout.fileno(), 1), b"")
        waiter.close()

    @staticmethod
    def end(process):
        if process.poll() is None:
            process.kill()
        process.wait()


class IdentifiedStopping(Started):
    """Stopping one exact process by its identity, and the signals a detached session host takes."""

    def test_the_exact_process_is_stopped(self):
        process = self.start()
        identity = self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        self.assertTrue(processes.stop_identified_process(process.pid, identity))
        self.assertIsNotNone(process.wait(10))
        self.assertTrue(ended(process.pid))

    def test_a_process_with_another_start_time_is_never_signalled(self):
        process = self.start()
        identity = self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        self.assertFalse(processes.stop_identified_process(process.pid, identity + "0"))
        self.assertFalse(processes.stop_identified_process(process.pid, None))
        self.assertFalse(processes.stop_identified_process(os.getpid(), identity))
        self.assertIsNone(process.poll())

    @unittest.skipIf(WINDOWS, "Windows ends the process instead of signalling it")
    def test_a_gentle_stop_moves_on_to_the_stronger_one(self):
        script = ("import signal, time\n"
                  "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                  "print('ready', flush=True)\n"
                  "time.sleep(30)\n")
        process = self.start([PYTHON, "-c", script], stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        self.assertEqual(process.stdout.readline().strip(), "ready")
        identity = self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        self.assertTrue(processes.stop_identified_process(process.pid, identity, term_wait=0.3, kill_wait=1.0))
        self.assertIsNotNone(process.wait(10))

    @unittest.skipIf(WINDOWS, "Windows ends the process instead of signalling it")
    def test_stopping_takes_every_process_the_group_started(self):
        script = ("import subprocess, sys, time\n"
                  "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                  "print(child.pid, flush=True)\n"
                  "time.sleep(30)\n")
        process = self.start([PYTHON, "-c", script], stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        child = int(process.stdout.readline().strip())
        self.wait_for(lambda: not ended(child) and processes.start_token(child), "the child did not start")
        identity = self.wait_for(lambda: processes.identity(process.pid), "the process did not start")
        self.assertTrue(processes.stop_identified_process(process.pid, identity, term_wait=1.0, kill_wait=1.0))
        self.wait_for(lambda: ended(child), "the process the group started survived the stop", timeout=5)


if __name__ == "__main__":
    unittest.main()


