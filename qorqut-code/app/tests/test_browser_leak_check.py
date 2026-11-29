"""The Shared browser starts with Chrome's leaked-password check off.

When a password used on a page is on Google's list of leaked passwords, Chrome opens a "Change your password" dialog over
the tab. A headless browser draws no dialog, nobody can close it, and while it is open the tab takes no clicks or keys at
all: the owner's input in the live view and the agent's own clicks are dropped for as long as the tab lives."""

import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from qorqut.browser import agent_supervisor as supervisor

AGENT = "8fdca155-2f3b-4735-800f-41624c6d26cc"


class Folder(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(os.path.realpath(temporary.name))
        self.profile = self.folder / "profile"
        self.preferences = self.profile / "Default" / "Preferences"

    def write(self, text):
        self.preferences.parent.mkdir(parents=True)
        self.preferences.write_text(text)

    def read(self):
        return json.loads(self.preferences.read_text())


class QuietLeakCheckTest(Folder):
    def test_a_new_profile_starts_with_the_check_off(self):
        self.profile.mkdir()
        supervisor.quiet_leak_check(self.profile)
        self.assertIs(self.read()["profile"]["password_manager_leak_detection"], False)
        self.assertEqual(self.preferences.stat().st_mode & 0o777, 0o600)

    def test_what_chrome_wrote_is_kept(self):
        self.write(json.dumps({"profile": {"name": "Person 1", "password_manager_leak_detection": True},
                               "browser": {"window_placement": {"left": 22}}, "intl": {"accept_languages": "en-US"}}))
        supervisor.quiet_leak_check(self.profile)
        self.assertEqual(self.read(), {"profile": {"name": "Person 1", "password_manager_leak_detection": False},
                                       "browser": {"window_placement": {"left": 22}}, "intl": {"accept_languages": "en-US"}})

    def test_a_file_that_already_has_it_off_is_not_rewritten(self):
        text = '{"profile": {"password_manager_leak_detection": false}, "z": 1}'
        self.write(text)
        before = self.preferences.stat().st_mtime_ns
        supervisor.quiet_leak_check(self.profile)
        self.assertEqual(self.preferences.read_text(), text)
        self.assertEqual(self.preferences.stat().st_mtime_ns, before)

    def test_a_profile_section_of_the_wrong_kind_is_replaced(self):
        self.write('{"profile": "garbage", "keep": [1]}')
        supervisor.quiet_leak_check(self.profile)
        self.assertEqual(self.read(), {"profile": {"password_manager_leak_detection": False}, "keep": [1]})

    def test_an_unreadable_file_is_left_to_chrome(self):
        for text in ("{not json", "[1, 2]", "\udcff"):
            with self.subTest(text=text):
                self.preferences.parent.mkdir(parents=True, exist_ok=True)
                self.preferences.write_bytes(text.encode("utf-8", "surrogateescape"))
                supervisor.quiet_leak_check(self.profile)
                self.assertEqual(self.preferences.read_bytes(), text.encode("utf-8", "surrogateescape"))

    def test_a_symlinked_preferences_file_is_not_followed(self):
        outside = self.folder / "outside.json"
        outside.write_text("{}")
        self.preferences.parent.mkdir(parents=True)
        self.preferences.symlink_to(outside)
        with self.assertRaises(OSError):
            supervisor.quiet_leak_check(self.profile)
        self.assertEqual(outside.read_text(), "{}")


class ServeTest(Folder):
    """The supervisor turns the check off before it starts Chrome, and starts Chrome even when it cannot."""

    def serve(self, unsafe=False):
        state = self.folder / AGENT
        state.mkdir(mode=0o700)
        self.profile = state / "profile"
        if unsafe:      # preferences that lead out of the profile are not written through
            (self.folder / "elsewhere").mkdir()
            self.profile.mkdir(mode=0o700)
            (self.profile / "Default").symlink_to(self.folder / "elsewhere")
        self.preferences = self.profile / "Default" / "Preferences"
        (state / "meta.json").write_text(json.dumps({
            "schema_version": 1, "mode": "managed", "agent_id": AGENT,
            "managed": {"chrome": "/chrome", "port": 20400, "profile": str(self.profile)},
            "target": {"content": {"cdp_endpoint": "http://127.0.0.1:20400"}}}))
        seen = []

        def start(command, **options):
            seen.append(json.loads(self.preferences.read_text()) if self.preferences.exists() else None)
            raise OSError("the browser itself is not started in this test")

        with mock.patch.object(supervisor, "port_free", return_value=True), \
                mock.patch.object(supervisor, "process_identity", return_value="boot:1"), \
                mock.patch.object(supervisor, "chrome_environment", return_value={"PATH": "/usr/bin:/bin"}), \
                mock.patch.object(supervisor, "normal_user_agent", return_value=None), \
                mock.patch.object(supervisor.subprocess, "Popen", side_effect=start):
            self.assertEqual(supervisor.serve(state, threading.Event()), supervisor.EXIT_FAILED)
        return seen

    def test_chrome_reads_preferences_with_the_check_off(self):
        seen, = self.serve()
        self.assertIs(seen["profile"]["password_manager_leak_detection"], False)

    def test_chrome_still_starts_when_the_preferences_cannot_be_written(self):
        seen = self.serve(unsafe=True)
        self.assertEqual(seen, [None])
        self.assertEqual(list((self.folder / "elsewhere").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
