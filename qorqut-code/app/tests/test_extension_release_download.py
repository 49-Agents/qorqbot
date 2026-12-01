"""A release written by ``build_release``, served over HTTP on this computer only (``127.0.0.1``, a port the system
picks), and installed by the job an installation runs: the ``network`` example's index entry is staged, the bundle comes
down from the server, the change is applied at the next start, and the extension starts ready.

``release`` and ``Server`` come from ``test_extension_release``; the server keeps the request lines it saw and nothing of
the change or the start is replaced."""
import os
import unittest

from qorqut import extension_index
from qorqut.bootstrap import extension_change as change

from test_extension_change import ChangeCase
from test_extension_release import Server, release


class DownloadCase(ChangeCase):
    """The ``network`` example released by ``build_release`` into a folder served over HTTP by this computer."""

    def setUp(self):
        super().setUp()
        self.served = self.root / "served"
        self.served.mkdir()
        self.server = Server(self.served, self)
        self.base = f"http://127.0.0.1:{self.server.port}/release"
        self.written = release.build_release([self.source], None, "1.7.0", self.base, self.served / "release")
        self.bundle = self.served / "release" / "network-1.0.0-any.tar.gz"

    def download(self):
        """``stage`` over the line of the release's index: the bundle comes from the server."""
        entry, chosen = extension_index.load(self.written["index"]).entry_for("network", "linux-x86_64")
        return change.stage(self.paths, entry, chosen, requested_by="agent-ordubashy", restart=self.restart)

    def assertNothingStaged(self, outcome):
        self.assertFalse(outcome.staged)
        self.assertEqual((self.restarts, change.pending(self.paths)), ([], None))
        self.assertEqual(os.listdir(change.staging(self.paths)), [])
        self.assertFalse(self.installed().exists())


class DownloadTest(DownloadCase):
    def test_the_bundle_of_the_release_is_downloaded_and_the_extension_starts_ready(self):
        self.assertStaged(self.download())
        self.assertEqual(self.server.lines, ["GET /release/network-1.0.0-any.tar.gz"])
        change.apply_pending(self.paths)
        self.assertTrue((self.installed() / "extension.yaml").is_file())
        self.assertEqual([(item.id, item.status) for item in self.start().list()], [("network", "ready")])

    def test_a_bundle_that_changed_after_the_index_was_written_is_refused(self):
        body = bytearray(self.bundle.read_bytes())
        body[len(body) // 2] ^= 0xFF
        self.bundle.write_bytes(bytes(body))
        outcome = self.download()
        self.assertEqual(outcome, change.Outcome(False, "The downloaded bundle does not have the checksum the index "
                                                        "gives."))
        self.assertNothingStaged(outcome)

    def test_a_bundle_the_server_does_not_have_is_refused(self):
        self.bundle.unlink()
        outcome = self.download()
        self.assertIn("The bundle could not be downloaded or unpacked:", outcome.note)
        self.assertNothingStaged(outcome)

    def test_a_bundle_larger_than_the_index_says_is_refused(self):
        size = self.bundle.stat().st_size
        self.bundle.write_bytes(self.bundle.read_bytes() + b"more")
        outcome = self.download()
        self.assertEqual(outcome, change.Outcome(False, f"The bundle is larger than the {size} bytes the index gives."))
        self.assertNothingStaged(outcome)


if __name__ == "__main__":
    unittest.main()