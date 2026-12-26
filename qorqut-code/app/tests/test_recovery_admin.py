"""The recovery administration refuses a socket folder other users can reach."""
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from uuid import UUID

from qorqut_operations.contracts import DomainError
from qorqut.storage import recovery_admin
from qorqut_system import private_files


class PrivateSocketParent(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        private_files.make_private_directory(self.root)

    def folder(self):
        descriptor = private_files.open_folder(self.root)
        self.addCleanup(descriptor.close)
        return descriptor

    def test_a_private_folder_is_accepted(self):
        recovery_admin._require_private_parent(self.folder())

    @unittest.skipIf(sys.platform == "win32", "a Windows folder's access list cannot be loosened with a mode")
    def test_a_folder_other_users_can_enter_is_refused(self):
        os.chmod(self.root, 0o755)
        with self.assertRaises(DomainError) as raised:
            recovery_admin._require_private_parent(self.folder())
        self.assertEqual(raised.exception.code, "invalid_configuration")

    @unittest.skipIf(os.name == "nt", "Windows has no permission bits")
    def test_a_path_that_is_not_a_folder_is_refused(self):
        file = self.root / "socket"
        file.write_text("")
        os.chmod(file, 0o700)                          # private, so only "not a folder" can refuse it
        descriptor = os.open(file, os.O_RDONLY)
        self.addCleanup(os.close, descriptor)
        with self.assertRaises(DomainError):
            recovery_admin._require_private_parent(descriptor)


class LongList(unittest.TestCase):
    def test_a_list_of_many_backups_is_answered(self):
        rows = [{"generation_id": str(UUID(int=number)), "snapshot_id": f"{number:08x}",
                 "created_at": "2026-11-01T12:00:00Z"} for number in range(400)]
        here, there = socket.socketpair()
        self.addCleanup(here.close)
        self.addCleanup(there.close)
        sender = threading.Thread(target=recovery_admin.RecoveryAdministration._send,
                                  args=(None, there, {"ok": True, "result": {"snapshots": rows}}))
        sender.start()
        with here.makefile("rb") as answer:
            self.assertEqual(json.loads(answer.readline()), {"ok": True, "result": {"snapshots": rows}})
        sender.join(10)


if __name__ == "__main__":
    unittest.main()
