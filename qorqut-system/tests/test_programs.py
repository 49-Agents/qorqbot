"""Programs: launchers for our programs, and the command strings the clients and the agents are given."""
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from qorqut_system import programs


class Quoting(unittest.TestCase):
    def test_one_word_is_quoted_for_a_posix_shell(self):
        self.assertEqual(programs.quote("plain"), "plain")
        self.assertEqual(programs.quote("a b"), "'a b'")

    def test_one_command_is_quoted_for_a_posix_shell(self):
        self.assertEqual(programs.command(["prog", "a b"]), "prog 'a b'")

    def test_a_hook_is_quoted_for_the_shell_of_its_client(self):
        claude = programs.hook_command("claude-code", ["/w/.qorqut/codex-hook", "bootstrap"])
        self.assertEqual(claude, "/w/.qorqut/codex-hook bootstrap")
        codex = programs.hook_command("codex", ["/w with space/.qorqut/codex-hook", "bootstrap"])
        if sys.platform == "win32":
            self.assertEqual(codex, "& '/w with space/.qorqut/codex-hook' bootstrap")
        else:
            self.assertEqual(codex, "'/w with space/.qorqut/codex-hook' bootstrap")

    def test_an_unknown_client_is_refused(self):
        with self.assertRaises(ValueError):
            programs.hook_command("someone-else", ["prog"])

    def test_the_helper_an_agent_types_is_its_quoted_path(self):
        self.assertEqual(programs.helper_command("/w/.qorqut/agentic"), "/w/.qorqut/agentic")
        self.assertEqual(programs.helper_command("/w with space/.qorqut/agentic"), "'/w with space/.qorqut/agentic'")


class RulePaths(unittest.TestCase):
    """A Claude Code permission rule with an absolute path: ``//`` and a POSIX form (its own permissions page)."""

    def test_the_path_is_spelled_the_way_claude_code_matches_it_on_this_system(self):
        if sys.platform == "win32":
            # Windows normalizes a path to POSIX form before matching, and a single leading "/" is relative to the
            # settings file: an absolute rule is "//" and a lower-case drive letter.
            self.assertEqual(programs.rule_path(r"C:\Users\alice"), "//c/Users/alice")
            self.assertEqual(programs.rule_path(Path("D:/ops/projects/alpha")), "//d/ops/projects/alpha")
        else:
            self.assertEqual(programs.rule_path("/home/alice"), "//home/alice")
            self.assertEqual(programs.rule_path(Path("/srv/ops")), "//srv/ops")

    @unittest.skipUnless(sys.platform == "win32", "only this system has drives, and a share it cannot spell")
    def test_a_path_without_a_drive_is_refused(self):
        with self.assertRaises(ValueError):
            programs.rule_path(Path(r"\\server\share\file"))


class PowerShellQuoting(unittest.TestCase):
    def test_a_plain_program_is_written_as_it_is(self):
        self.assertEqual(programs.powershell_command(["C:\\x\\python.exe", "-m", "mod"]),
                         "C:\\x\\python.exe -m mod")

    def test_a_program_path_with_a_space_needs_the_call_operator(self):
        self.assertEqual(programs.powershell_command(["C:\\Program Files\\python.exe", "-m", "mod"]),
                         "& 'C:\\Program Files\\python.exe' -m mod")

    def test_a_quote_inside_a_word_is_doubled(self):
        self.assertEqual(programs.powershell_command(["prog", "it's"]), "prog 'it''s'")

    def test_no_parts_make_no_command(self):
        self.assertEqual(programs.powershell_command([]), "")


class Launchers(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def test_the_generated_text_is_todays(self):
        self.assertEqual(programs.launcher_text(["prog", "a b"]), "#!/bin/sh\nexec prog 'a b'\n")
        self.assertEqual(programs.launcher_text(["prog"], forward_arguments=True), '#!/bin/sh\nexec prog "$@"\n')
        self.assertEqual(programs.launcher_text(["prog"], header="# a comment\n"),
                         "#!/bin/sh\n# a comment\nexec prog\n")
        self.assertEqual(programs.launcher_text(["env", "A='b c'", "prog", '"$@"'], quoted=True, forward_arguments=True),
                         "#!/bin/sh\nexec env A='b c' prog \"$@\" \"$@\"\n")

    def test_a_launcher_is_written_with_todays_text(self):
        path = self.root / "helper"
        programs.write_launcher(path, ["prog", "a b"])
        self.assertEqual(path.read_text(encoding="utf-8"), programs.launcher_text(["prog", "a b"]))
        if sys.platform != "win32":
            self.assertTrue(os.access(path, os.X_OK))

    def test_an_older_launcher_is_replaced_and_nothing_else_is_left(self):
        path = self.root / "helper"
        path.write_text("old\n", encoding="utf-8")
        programs.write_launcher(path, ["prog"])
        self.assertEqual(path.read_text(encoding="utf-8"), "#!/bin/sh\nexec prog\n")
        self.assertEqual([name for name in os.listdir(self.root) if name != "helper"], [])

    def test_an_unchanged_launcher_is_left_alone_when_asked(self):
        path = self.root / "helper"
        programs.write_launcher(path, ["prog"])
        before = path.stat().st_mtime_ns
        programs.write_launcher(path, ["prog"], keep_unchanged=True)
        self.assertEqual(path.stat().st_mtime_ns, before)
        programs.write_launcher(path, ["other"], keep_unchanged=True)
        self.assertEqual(path.read_text(encoding="utf-8"), "#!/bin/sh\nexec other\n")
        if sys.platform != "win32":
            path.chmod(0o600)  # A launcher this user may not run is written again.
            programs.write_launcher(path, ["other"], keep_unchanged=True)
            self.assertTrue(os.access(path, os.X_OK))

    def test_a_launcher_runs_one_of_several_commands_by_its_argument(self):
        self.assertEqual(programs.mode_launcher({"bootstrap": ["prog", "a b"], "skills": ["other"]},
                                                header="# a comment\n"),
                         "#!/bin/sh\n# a comment\n[ \"$#\" -eq 1 ] || exit 64\ncase \"$1\" in\n"
                         "  bootstrap) exec prog 'a b' ;;\n  skills) exec other ;;\n  *) exit 64 ;;\nesac\n")
        self.assertEqual(programs.mode_launcher({}, header="# only a comment\n"),
                         "#!/bin/sh\n# only a comment\n[ \"$#\" -eq 1 ] || exit 64\ncase \"$1\" in\n"
                         "  *) exit 64 ;;\nesac\n")

    def test_the_owner_header_helper_is_todays_script(self):
        self.assertEqual(programs.headers_launcher(),
                         "#!/bin/sh\n# Prints the Qorqut owner-session MCP authorization header for this root.\n"
                         "set -e\nprintf '{\"Authorization\":\"Bearer %s\"}' "
                         "\"$(tr -d '[:space:]' < \"$(dirname \"$0\")/credential\")\"\n")


class ClientCommand(unittest.TestCase):
    def test_the_command_that_runs_a_launcher_is_todays(self):
        self.assertEqual(programs.launcher_command("/w/.qorqut/codex-hook"), ["/bin/sh", "/w/.qorqut/codex-hook"])

    def test_a_client_gets_the_command_of_this_system(self):
        command = programs.client_command("/opt/python3", ["-m", "qorqut.bootstrap.mcp_reconnect"],
                                          launcher="/w/.qorqut/mcp-bridge")
        if sys.platform == "win32":
            self.assertEqual(command, ["/opt/python3", "-m", "qorqut.bootstrap.mcp_reconnect"])
        else:
            self.assertEqual(command, ["/bin/sh", "/w/.qorqut/mcp-bridge"])


class Loading(unittest.TestCase):
    def test_the_module_names_its_operations(self):
        self.assertEqual(sorted(programs.__all__), sorted([
            "HOOK_CLIENTS", "client_command", "command", "find", "headers_launcher", "helper_command", "hook_command",
            "launcher_command", "launcher_text", "mode_launcher", "powershell_command", "quote", "rule_path", "runnable",
            "system_path", "write_launcher"]))
        self.assertEqual(programs.HOOK_CLIENTS, ("claude-code", "codex"))


class Runnable(unittest.TestCase):
    """What this system counts as a program a caller may start: one answer for the client lookup and the tool lookup."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_a_file_this_system_would_run(self):
        if sys.platform == "win32":
            program = self.root / "git.exe"
            program.write_bytes(b"MZ")
            self.assertTrue(programs.runnable(program))
            plain = self.root / "git"
            plain.write_bytes(b"#!/bin/sh\n")
            self.assertFalse(programs.runnable(plain))          # Windows runs a program only from a .exe file
        else:
            program = self.root / "git"
            program.write_bytes(b"#!/bin/sh\n")
            program.chmod(0o755)
            self.assertTrue(programs.runnable(program))
            program.chmod(0o644)
            self.assertFalse(programs.runnable(program))

    def test_a_folder_is_not_a_program(self):
        folder = self.root / ("tools.exe" if sys.platform == "win32" else "tools")
        folder.mkdir()
        self.assertFalse(programs.runnable(folder))

    def test_a_file_that_is_not_there_is_not_runnable(self):
        name = "missing.exe" if sys.platform == "win32" else "missing"
        self.assertFalse(programs.runnable(self.root / name))


class SystemPrograms(unittest.TestCase):
    def test_the_system_folders_are_the_systems_own(self):
        if sys.platform == "win32":
            self.assertNotEqual(programs.system_path(), os.defpath)
            self.assertIn("\\System32", programs.system_path())
        else:
            self.assertEqual(programs.system_path(), os.defpath)

    def test_a_program_in_those_folders_is_found(self):
        if sys.platform == "win32":
            self.skipTest("this test names a program of the Unix systems")
        found = programs.find("git")
        self.assertTrue(found.startswith("/"), found)
        self.assertEqual(Path(found).name, "git")
        self.assertIsNone(programs.find("no-program-has-this-name"))


@unittest.skipUnless(sys.platform == "win32", "the system folders of Windows")
class WindowsSystemPrograms(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)
        self.system, self.windows = self.base / "system", self.base / "windows"
        self.system.mkdir()
        self.windows.mkdir()

    def program(self, folder, name):
        path = Path(folder) / name
        path.write_bytes(b"MZ")
        return path

    def folders(self, machine_path=""):
        """This test's folders in the place of the system's own, and that machine ``Path``."""
        from qorqut_system import programs_windows
        self.enterContext(mock.patch.object(programs_windows, "_system_folder", return_value=str(self.system)))
        self.enterContext(mock.patch.object(programs_windows, "_windows_folder", return_value=str(self.windows)))
        self.enterContext(mock.patch.object(programs_windows, "_machine_path", return_value=machine_path))

    def test_a_planted_program_in_the_current_folder_is_not_the_one_found(self):
        planted = self.program(self.base, "git.exe")
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.base)
        self.assertNotEqual(str(planted), programs.find("git"))
        self.folders()
        self.assertIsNone(programs.find("git"))

    def test_a_relative_machine_path_entry_is_dropped(self):
        import winreg
        other = self.base / "own"
        other.mkdir()
        self.program(other, "git.exe")
        from qorqut_system import programs_windows

        def registry(name):
            if name == "Path":
                return ("relative\\bin" + os.pathsep + str(other), winreg.REG_SZ)
            raise OSError("the machine records no such value")

        self.enterContext(mock.patch.object(programs_windows, "_system_folder", return_value=str(self.system)))
        self.enterContext(mock.patch.object(programs_windows, "_windows_folder", return_value=str(self.windows)))
        self.enterContext(mock.patch.object(programs_windows, "_registry", side_effect=registry))
        self.assertEqual([str(self.system), str(self.windows), str(other)], programs.system_path().split(os.pathsep))
        self.assertEqual(str(other / "git.exe"), programs.find("git"))

    def test_a_machine_that_records_no_path_keeps_the_system_folders(self):
        from qorqut_system import programs_windows

        def registry(name):
            raise FileNotFoundError(name)

        self.enterContext(mock.patch.object(programs_windows, "_system_folder", return_value=str(self.system)))
        self.enterContext(mock.patch.object(programs_windows, "_windows_folder", return_value=str(self.windows)))
        self.enterContext(mock.patch.object(programs_windows, "_registry", side_effect=registry))
        self.assertEqual([str(self.system), str(self.windows)], programs.system_path().split(os.pathsep))

    def test_only_a_windows_program_file_is_accepted(self):
        self.folders()
        self.program(self.system, "git.cmd")
        self.assertIsNone(programs.find("git"))
        self.program(self.system, "git.exe")
        self.assertEqual(str(self.system / "git.exe"), programs.find("git"))


if __name__ == "__main__":
    unittest.main()
