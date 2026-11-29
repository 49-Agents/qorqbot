"""The managed completion check reads and closes the authored root as a layer ``Folder``.

The installed binding is checked after every completed managed update, so an extension install runs this. The layer
opens a folder as a ``Folder`` object, not as a descriptor; handing that object to ``os.fstat``/``os.close`` raised
``TypeError`` here and left the install with no reason and no log.
"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import types
import unittest

from qorqut.agentic import layout_files, managed_ancestry


class CompletionIdentity(unittest.TestCase):
    def test_a_completed_update_reads_the_authored_root_through_the_layer(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            root, state = base / "agentic", base / "runtime"
            (root / ".git").mkdir(parents=True)
            state.mkdir()
            (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
            paths = types.SimpleNamespace(instance_root=base / "instance", agentic_root=root, agentic_runtime=state)
            # No copy receipt: the live directories and the open root must match the journal.
            intent = {"plan": {"plan_digest": "1" * 64,
                               "identity": {name: {"device": os.stat(location).st_dev, "inode": os.stat(location).st_ino}
                                            for name, location in (("root", root), ("state", state))}},
                      "receipt_sha256": "2" * 64}
            journal = {"phase": "complete", "root": layout_files._identity(os.stat(root)),
                       "gitdir": layout_files._identity(os.stat(root / ".git"))}
            self.assertIsNone(managed_ancestry._check_identities(paths, {}, intent, journal))


if __name__ == "__main__":
    unittest.main()