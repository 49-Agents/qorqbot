"""The prepared hook reads its credential and a checkpoint receipt only when nobody else may read them."""

import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from urllib.error import URLError

from qorqut.bootstrap import activity_hook as hook
from qorqut_system import private_files

if sys.platform == "win32":
    try:
        from windows_access import let_everyone_read
    except ImportError:             # the helper arrives with the Windows test work
        let_everyone_read = None
else:
    let_everyone_read = None

TOKEN = "t" * 64


def open_to_others(path):
    """Let another account read ``path``, the way this system expresses it."""
    if sys.platform == "win32":
        if let_everyone_read is None:
            raise unittest.SkipTest("the Windows access helper is not in this tree")
        let_everyone_read(path)
    else:
        os.chmod(path, 0o644)


def closed_port():
    """A loopback port nothing listens on, so a request that gets past the checks fails at the connection."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class TemporaryFolder(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(os.path.realpath(temporary.name))

    def workspace(self):
        """A registration's workspace with its private folder and nothing else in it."""
        folder = self.root / "work"
        private_files.make_private_directory(folder / ".qorqut", parents=True)   # what the product makes, on every system
        return folder


class ReceiptTest(TemporaryFolder):
    def receipt(self, content=None):
        path = self.workspace() / ".qorqut/agent.checkpoint.json"
        path.write_text(json.dumps({"claim_id": "c1"} if content is None else content))
        os.chmod(path, 0o600)
        return path

    def test_a_private_receipt_is_read(self):
        self.assertEqual(hook.checkpoint_receipt(self.receipt()), {"claim_id": "c1"})

    def test_a_receipt_other_accounts_may_read_is_refused(self):
        path = self.receipt()
        open_to_others(path)
        with self.assertRaises(ValueError) as raised:
            hook.checkpoint_receipt(path)
        self.assertIn("checkpoint receipt", str(raised.exception))

    def test_a_receipt_larger_than_the_bound_is_refused(self):
        path = self.receipt({"claim_id": "c" * 4096})
        with self.assertRaises(ValueError) as raised:
            hook.checkpoint_receipt(path)
        self.assertIn("checkpoint receipt", str(raised.exception))

    def test_a_receipt_that_is_not_there_is_no_receipt(self):
        self.assertEqual(hook.checkpoint_receipt(self.workspace() / ".qorqut/agent.checkpoint.json"), {})


class CredentialTest(TemporaryFolder):
    def credential(self):
        path = self.workspace() / ".qorqut/credential"
        path.write_text(TOKEN + "\n")
        os.chmod(path, 0o600)
        return path

    def post(self, workspace):
        registration = {"workspace": str(workspace), "service_url": f"http://127.0.0.1:{closed_port()}/mcp"}
        return hook.checkpoint_post(registration, {"hook": "test"}, timeout=2)

    def test_a_private_credential_is_used(self):
        workspace = self.workspace()
        self.credential()
        with self.assertRaises(URLError):       # nothing listens there: the credential was read and the request was made
            self.post(workspace)

    def test_a_credential_other_accounts_may_read_is_refused_before_any_request(self):
        workspace = self.workspace()
        open_to_others(self.credential())
        with self.assertRaises(ValueError) as raised:
            self.post(workspace)
        self.assertEqual(str(raised.exception), "invalid credential")

    def test_a_credential_larger_than_the_bound_is_refused(self):
        workspace = self.workspace()
        path = workspace / ".qorqut/credential"
        path.write_text(TOKEN * 100)
        os.chmod(path, 0o600)
        with self.assertRaises(ValueError) as raised:
            self.post(workspace)
        self.assertEqual(str(raised.exception), "invalid credential")


if __name__ == "__main__":
    unittest.main()