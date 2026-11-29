"""Where things live on Windows, and the parts this system does not offer.

These tests run on Windows only. They state what the layer must do there: the folders a per-user installation uses, no
limit on a channel's path, no service manager to run a session host under, and a refusal that names the reason for each
part Windows does not have.
"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from qorqut_system import host, places, publication
from qorqut_system.errors import UnsupportedSystem

import windows_helpers as helpers


@unittest.skipUnless(helpers.WINDOWS, "the folders and the parts of Windows")
class Places(unittest.TestCase):
    def test_the_data_folder_is_the_one_this_user_keeps_an_application_in(self):
        folder = places.data_folder()
        self.assertIsInstance(folder, Path)
        self.assertTrue(folder.is_absolute())
        self.assertEqual(os.path.normcase(str(folder)), os.path.normcase(str(Path(os.environ["LOCALAPPDATA"]))))

    def test_the_temporary_folder_is_the_one_this_process_is_given(self):
        folder = places.temporary_folder()
        self.assertTrue(folder.is_absolute())
        self.assertTrue(folder.is_dir())
        self.assertEqual(os.path.normcase(str(folder)), os.path.normcase(tempfile.gettempdir()))

    def test_a_channel_path_has_no_length_limit_here(self):
        self.assertIsNone(places.channel_path_limit())
        self.assertTrue(places.channel_path_fits("x" * 500))
        self.assertTrue(places.channel_path_fits(Path(tempfile.gettempdir()) / ("y" * 300)))

    def test_windows_has_no_service_manager_of_its_own(self):
        self.assertFalse(places.service_manager_available())
        with self.assertRaises(UnsupportedSystem) as raised:
            places.require_service_manager()
        self.assertIn("app", str(raised.exception))

    def test_every_session_host_operation_refuses_with_the_reason(self):
        host_call = dict(unit="qorqut-managed-x.service", description="an agent's host",
                         working_directory=Path(tempfile.gettempdir()), stop_timeout=5, command=["host"])
        for call in (places.service_manager_environment,
                     lambda: places.session_host_command(**host_call),
                     lambda: places.run_session_host(**host_call),
                     lambda: places.session_host_state(host_call["unit"]),
                     lambda: places.stop_session_host(host_call["unit"]),
                     lambda: places.service_main_pid(host_call["unit"])):
            with self.subTest(call=call), self.assertRaises(UnsupportedSystem) as raised:
                call()
            self.assertIn("app", str(raised.exception))

    def test_a_service_has_no_private_bind_mount_of_its_own(self):
        path = Path(tempfile.gettempdir()) / "data"
        self.assertEqual(places.outside_private_mounts(path), path)


@unittest.skipUnless(helpers.WINDOWS, "an exclusive publication is not offered by this system")
class Publication(unittest.TestCase):
    def test_a_publication_is_not_offered_and_says_why(self):
        self.assertFalse(publication.publication_supported())
        for call in (lambda: publication.require_anonymous_publication(),
                     lambda: publication.prepare_publication(None),
                     lambda: publication.require_same_device(),
                     lambda: publication.anonymous_file(None),
                     lambda: publication.publish(None, None, "name")):
            with self.subTest(call=call), self.assertRaises(UnsupportedSystem) as raised:
                call()
            self.assertTrue(str(raised.exception), "a refusal must say what is missing")

    def test_a_pending_file_is_discarded_by_closing_it(self):
        descriptor = os.open(os.devnull, os.O_RDONLY)
        publication.discard(publication.Pending(descriptor))
        with self.assertRaises(OSError):
            os.close(descriptor)


@unittest.skipUnless(helpers.WINDOWS, "the machine tables of Windows")
class MachineFacts(unittest.TestCase):
    """What the release worker's session backup reads: it runs on the release machines only, so each refuses here."""

    def test_the_mount_table_refuses_with_a_reason(self):
        with self.assertRaises(UnsupportedSystem) as raised:
            host.mounts()
        self.assertTrue(str(raised.exception))

    def test_the_address_list_refuses_with_a_reason(self):
        with self.assertRaises(UnsupportedSystem) as raised:
            host.local_addresses()
        self.assertTrue(str(raised.exception))


if __name__ == "__main__":
    unittest.main()