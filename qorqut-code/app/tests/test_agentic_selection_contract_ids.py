"""The instruction layer is opened with the installation's configured selection, never with a contract folder's id.

``qorqut.agentic.installation.OPTIONAL`` keys the old imported procedures of ``telegram``, ``whatsapp``, ``content``,
``paper`` and ``fastmail`` by extension id. An extension that follows the contract is found as a folder and its code
joins the selection after the configured one was read. Its id must not reach the layer's selection: a contract extension
named ``content`` would otherwise switch on (or demand) the old ``imported-content`` procedures, which belong to the old
add-on of the same id and not to it."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut.agentic.installation import OPTIONAL
from qorqut.extensions import NO_EXTENSIONS, Extension, ExtensionSet
from qorqut.instance_paths import InstancePaths
from qorqut_operations.storage.database import Database
from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut_system import private_files


class Stop(Exception):
    """Raised by the stand-in once the layer has been opened."""


class ContractExtension(Extension):
    """What a contract folder's code part adds to the selection: an extension with the folder's id and nothing else."""

    def __init__(self, ext_id):
        self.id = ext_id


class LayerSelectionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name).resolve()
        root = folder / "instance"
        private_files.make_private_directory(root, parents=True)
        (root / "operations" / ".runtime").mkdir(parents=True, mode=0o700)
        self.app, self.dashboard, self.workspace = (folder / name for name in ("app", "dashboard", "workspace"))
        for made in (self.app, self.dashboard, self.workspace):
            made.mkdir()
        self.paths = InstancePaths(root, {"app": self.app, "dashboard": self.dashboard})
        Database(self.paths.database, assembly=host_assembly(ChangeFeed(), NO_EXTENSIONS)).initialize_target().close()

    def opened_with(self, configured, joining):
        """The ids ``build_runtime`` opens the instruction layer with, when ``joining`` contract ids join ``configured``."""
        from qorqut import extension_registry
        from qorqut.service import runtime
        handed = {}

        def load_code(found, selection, *, recorded=()):
            joined = ExtensionSet((*selection.extensions, *(ContractExtension(ext_id) for ext_id in joining)))
            return found, joined, {}

        def open_installation(paths, selected):
            handed["selected"] = tuple(selected)
            raise Stop

        with mock.patch.object(extension_registry, "discover", return_value=()), \
                mock.patch.object(extension_registry, "load_code", load_code), \
                mock.patch("qorqut.agentic.installation.open_installation", open_installation), \
                self.assertRaises(Stop):
            runtime.build_runtime(self.workspace, paths=self.paths, extensions=configured)
        return handed["selected"]

    def test_a_contract_folder_named_content_does_not_select_the_old_content_procedures(self):
        self.assertIn("content", OPTIONAL)          # the key this test guards: the OLD add-on's procedures
        self.assertEqual(self.opened_with(NO_EXTENSIONS, ("content",)), ())

    def test_no_contract_id_reaches_the_layer_whatever_it_is_named(self):
        for ext_id in sorted(OPTIONAL):
            with self.subTest(ext_id):
                self.assertNotIn(ext_id, self.opened_with(NO_EXTENSIONS, (ext_id, "treg")))

    def test_the_configured_selection_still_reaches_the_layer(self):
        configured = ExtensionSet((ContractExtension("telegram"),))
        self.assertEqual(self.opened_with(configured, ("content",)), ("telegram",))


if __name__ == "__main__":
    unittest.main()
