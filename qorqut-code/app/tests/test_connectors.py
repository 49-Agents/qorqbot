import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut import connectors


class ConnectorsTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.runtime_dir = self.directory / "runtime"
        self.runtime_dir.mkdir()
        self.bin = self.directory / "bin"
        self.bin.mkdir()
        npx = self.bin / "npx"
        npx.write_text("#!/bin/sh\n")
        npx.chmod(0o755)
        self.environ = {"PATH": str(self.bin), "HOME": str(self.directory), "SHELL": "/nonexistent"}
        self.runtime = SimpleNamespace(paths=SimpleNamespace(runtime=self.runtime_dir), resolver=SimpleNamespace(native_connections={}))

    def test_view_lists_only_the_extensions_the_registry_found(self):
        result = connectors.view(self.runtime, environ=self.environ)
        self.assertEqual(result["connectors"], [])
        self.assertEqual(set(result), {"connectors", "platform"})
        # No extension is written into the screen by hand: there is no list of such entries to keep.
        self.assertFalse(hasattr(connectors, "CATALOG"))
        self.assertFalse(hasattr(connectors, "HAND_WRITTEN"))

    def test_only_qorqbot_extensions_are_listed(self):
        items = connectors.view(self.runtime, environ=self.environ)["connectors"]
        self.assertLessEqual({item["kind"] for item in items}, {"extension"})
        ids = [item["id"] for item in items]
        for hidden in ("browser", "chrome", "playwright", "gmail", "google_calendar", "google_drive", "notion"):
            self.assertNotIn(hidden, ids)

    def test_google_is_a_contract_extension_with_no_hand_written_card(self):
        # Its card comes from its manifest (``qorqut.extension_connections``); the selection names no Google any more.
        ids = [item["id"] for item in connectors.view(self.runtime, environ=self.environ)["connectors"]]
        self.assertNotIn("google", ids)
        self.assertFalse(hasattr(connectors, "_google_status"))

    def test_the_view_never_runs_a_program(self):
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("no program may run")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("no program may run")):
            connectors.view(self.runtime, environ=self.environ)

    def test_treg_is_a_contract_extension_with_no_hand_written_card(self):
        # Its card comes from its manifest (``qorqut.extension_connections``); the selection names no treg any more.
        ids = [item["id"] for item in connectors.view(self.runtime, environ=self.environ)["connectors"]]
        self.assertNotIn("treg", ids)

    def test_openrouter_is_a_contract_extension_with_no_hand_written_card_or_key_status(self):
        # Its card comes from its manifest, like treg's; an object left in the selection does not bring a card back.
        self.assertFalse(hasattr(connectors, "KEYED"))
        self.assertFalse(hasattr(connectors, "_keyed_status"))
        self.runtime.selection = SimpleNamespace(extensions=(SimpleNamespace(id="openrouter", status=lambda: "connected"),))
        ids = [item["id"] for item in connectors.view(self.runtime, environ=self.environ)["connectors"]]
        self.assertNotIn("openrouter", ids)

    def test_slack_is_a_contract_extension_with_no_hand_written_card_or_status(self):
        # Its card comes from its manifest, like treg's; an object left in the selection does not bring a card back.
        self.assertFalse(hasattr(connectors, "_slack_status"))
        self.runtime.selection = SimpleNamespace(extensions=(SimpleNamespace(id="slack", setup=SimpleNamespace(
            status=lambda: {"state": "connected", "workspace": "Acme", "user": "Ana"})),))
        ids = [item["id"] for item in connectors.view(self.runtime, environ=self.environ)["connectors"]]
        self.assertNotIn("slack", ids)

    def test_whatsapp_is_a_contract_extension_with_no_hand_written_card_or_status(self):
        # Its card comes from its manifest, like treg's; an object left in the selection does not bring a card back.
        self.assertFalse(hasattr(connectors, "_whatsapp_status"))
        self.runtime.selection = SimpleNamespace(extensions=(SimpleNamespace(id="whatsapp", setup=SimpleNamespace(
            status=lambda: {"state": "connected", "note": "c", "qr": False, "send_ready": True})),))
        ids = [item["id"] for item in connectors.view(self.runtime, environ=self.environ)["connectors"]]
        self.assertNotIn("whatsapp", ids)


class ProbeEnvironmentTest(unittest.TestCase):
    def test_matches_the_owners_own_command_line(self):
        environ = {"HOME": "/app/home", "CLAUDE_CONFIG_DIR": "/Users/owner/.claude", "PATH": "/app/bin",
                   "QORQUT_NATIVE_USER_ENV": json.dumps({"HOME": "/Users/owner", "CLAUDE_CONFIG_DIR": None,
                                                         "PATH": "/Users/owner/.local/bin:/usr/bin"})}
        result = connectors._probe_environment(environ)
        self.assertEqual(result["HOME"], "/Users/owner")
        self.assertNotIn("CLAUDE_CONFIG_DIR", result)
        self.assertEqual(result["PATH"].split(":")[0], "/Users/owner/.local/bin")
        self.assertEqual(connectors._probe_environment({"HOME": "/h", "QORQUT_NATIVE_USER_ENV": "{"})["HOME"], "/h")


class PlatformTest(unittest.TestCase):
    def test_wsl_is_detected(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        version = directory / "version"
        version.write_text("Linux version 5.15.153.1-microsoft-standard-WSL2")
        with mock.patch.object(connectors._platform, "family", return_value="linux"), \
                mock.patch.object(connectors.os, "uname", return_value=SimpleNamespace(sysname="Linux"), create=True):
            self.assertEqual(connectors.host_platform(str(version)), "wsl")
            version.write_text("Linux version 6.8.0-generic")
            self.assertEqual(connectors.host_platform(str(version)), "linux")
            self.assertEqual(connectors.host_platform(str(directory / "missing")), "linux")
        runtime_dir = directory / "runtime"
        runtime_dir.mkdir()
        runtime = SimpleNamespace(paths=SimpleNamespace(runtime=runtime_dir), resolver=SimpleNamespace(native_connections={}))
        with mock.patch.object(connectors, "host_platform", return_value="wsl"):
            result = connectors.view(runtime, environ={})
        self.assertEqual(result["platform"], "wsl")


if __name__ == "__main__":
    unittest.main()
