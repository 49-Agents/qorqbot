"""A failed extension keeps the extensions that need it out of the running host."""
import importlib
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

import yaml

import no_real_clients  # noqa: F401 - before every product import
from qorqut import extension_registry as registry
from qorqut.composition.catalog import builtin_registry
from qorqut.extension_private import PrivateFolder
from qorqut.extensions import NO_EXTENSIONS
from qorqut_operations.contracts import plain
from qorqut_system import private_files

from test_extension_registry import StoreCase
from test_extension_runtime import KEYED, remove_tree
from test_extension_tables_runtime import TablesRuntimeCase

NEEDS = "It needs the extension {!r}, which needs attention."
FACTORY_FAULT = "\ndef create(config=None):\n    raise RuntimeError('factory failed')\n"
INSTALL_FAULT = "\nKeyed.install = lambda self, runtime: 1 / 0\n"
SERVICES_FAULT = "\nKeyed.services = lambda self: 1 / 0\n"
COUNT_INSTALL = """
_original_install = Keyed.install

def counted_install(self, runtime):
    self.install_calls = getattr(self, "install_calls", 0) + 1
    return _original_install(self, runtime)

Keyed.install = counted_install
"""
TABLES = """
from qorqut_operations.storage.assembly import StorageContribution
Keyed.tables = lambda self: (StorageContribution('keyed', schema=(
    'CREATE TABLE keyed_items (id TEXT PRIMARY KEY)',)),)
"""


def fixture(root, ext_id, *, needs=(), setup=False, delivery="downloadable", addition=""):
    """Copy the code and skill example under an id, with a dependency and a single named tool."""
    folder = root / ext_id
    shutil.copytree(KEYED, folder)
    (folder / "code" / "qorqut_keyed").rename(folder / "code" / f"qorqut_{ext_id}")
    (folder / "plugin" / "skills" / "keyed").rename(folder / "plugin" / "skills" / ext_id)
    for path in folder.rglob("*"):
        if path.is_file():
            text = path.read_text().replace("keyed_status", "keyed_ping").replace("keyed", ext_id)
            path.write_text(text)
    manifest = folder / "extension.yaml"
    data = yaml.safe_load(manifest.read_text())
    data["delivery"] = delivery
    data["requires"]["extensions"] = list(needs)
    data["agents"] = {"allowed": ["ordubashy", "global-worker"], "on_after_setup": ["ordubashy"]}
    if not setup:
        data["setup"] = {"kind": "none"}
    manifest.write_text(yaml.safe_dump(data, sort_keys=False))
    code = folder / "code" / f"qorqut_{ext_id}" / "extension.py"
    code.write_text(code.read_text() + addition)
    importlib.invalidate_caches()
    return folder


def forget(*ids):
    for name in list(sys.modules):
        if name.split(".")[0] in {f"qorqut_{ext_id}" for ext_id in ids}:
            del sys.modules[name]
    importlib.invalidate_caches()


def close_files(runtime):
    runtime.release_instance()
    runtime.database.close()
    layers = (runtime.agentic_layer, runtime.agentic_view.layer)
    for layer in {id(layer): layer for layer in layers}.values():
        store = layer._ctx.store
        connection = store._version_conn
        store._version_conn = None
        if connection is not None:
            connection.close()


class DiscoveryAndInstallTest(StoreCase):
    def setUp(self):
        super().setUp()
        path, modules = list(sys.path), dict(sys.modules)

        def restore():
            sys.path[:] = path
            forget("a", "b", "c", "d", "keyed", "network", "other")
            sys.modules.update({name: module for name, module in modules.items()
                                if name.split(".")[0] in {"qorqut_a", "qorqut_b", "qorqut_c", "qorqut_d",
                                                            "qorqut_keyed", "qorqut_network", "qorqut_other"}})
        self.addCleanup(restore)
        forget("a", "b", "c", "d", "keyed", "network", "other")

    def found_by_id(self):
        return {item.id: item for item in self.discover()}

    def test_duplicate_ids_have_diagnostics_and_load_neither(self):
        fixture(self.built_in, "keyed", delivery="built-in")
        fixture(self.downloaded, "keyed")
        found = self.discover()
        self.assertEqual(len(found), 2)
        self.assertTrue(all(any("is also used by the folder" in note for note in item.findings) for item in found))
        found, selection, loaded = registry.load_code(found, NO_EXTENSIONS)
        self.assertEqual((selection.ids, loaded), ((), {}))

    def test_missing_and_unsupported_providers_keep_the_existing_sentences(self):
        fixture(self.downloaded, "network", needs=("keyed",))
        self.assertEqual(self.found_by_id()["network"].unsupported,
                         "It needs the extension 'keyed', which is not installed.")
        keyed = fixture(self.downloaded, "keyed")
        self.manifest(keyed, lambda data: data.update(platforms=["mac"]))
        found = self.found_by_id()
        self.assertEqual(found["keyed"].unsupported, "It runs only on mac, not on linux.")
        self.assertEqual(found["network"].unsupported,
                         "It needs the extension 'keyed', which cannot run on this computer.")

    def test_cycles_and_their_dependents_are_unsupported(self):
        fixture(self.downloaded, "a", needs=("b",))
        fixture(self.downloaded, "b", needs=("a",))
        fixture(self.downloaded, "c", needs=("c",))
        fixture(self.downloaded, "d", needs=("a",))
        fixture(self.downloaded, "e", needs=("c",))
        found = self.found_by_id()
        self.assertEqual(found["a"].unsupported, "It is part of a dependency cycle with 'a', 'b'.")
        self.assertEqual(found["b"].unsupported, "It is part of a dependency cycle with 'a', 'b'.")
        self.assertIn("`requires.extensions` names the extension itself.", found["c"].findings)
        self.assertEqual(found["d"].unsupported, "It needs the extension 'a', which cannot run on this computer.")
        self.assertFalse(found["e"].fine)
        self.assertIn("'c'", found["e"].unsupported)
        _, selection, loaded = registry.load_code(tuple(found.values()), NO_EXTENSIONS)
        self.assertNotIn("e", selection.ids)
        self.assertNotIn("e", loaded)

    def test_overlapping_cycles_share_the_sorted_component_sentence(self):
        fixture(self.downloaded, "a", needs=("b",))
        fixture(self.downloaded, "b", needs=("c", "a"))
        fixture(self.downloaded, "c", needs=("b",))
        fixture(self.downloaded, "d", needs=("a",))
        found = self.found_by_id()
        for ext_id in ("a", "b", "c"):
            self.assertEqual(found[ext_id].unsupported, "It is part of a dependency cycle with 'a', 'b', 'c'.")
        self.assertEqual(found["d"].unsupported, "It needs the extension 'a', which cannot run on this computer.")

    def test_a_transitive_failure_names_each_direct_provider(self):
        fixture(self.downloaded, "a", needs=("network",))
        fixture(self.downloaded, "keyed", addition=FACTORY_FAULT)
        fixture(self.downloaded, "network", needs=("keyed",))
        fixture(self.downloaded, "other")
        found, selection, loaded = registry.load_code(self.discover(), NO_EXTENSIONS)
        by_id = {item.id: item for item in found}
        self.assertEqual(by_id["network"].findings, (NEEDS.format("keyed"),))
        self.assertEqual(by_id["a"].findings, (NEEDS.format("network"),))
        self.assertEqual((selection.ids, set(loaded)), (("other",), {"other"}))

    def test_install_waits_for_providers_even_when_the_consumer_was_loaded_first(self):
        fixture(self.downloaded, "a", needs=("keyed",), addition=COUNT_INSTALL)
        fixture(self.downloaded, "keyed", addition=INSTALL_FAULT)
        fixture(self.downloaded, "other")
        found, selection, loaded = registry.load_code(self.discover(), NO_EXTENSIONS)
        self.assertEqual(list(loaded), ["a", "keyed", "other"])
        consumer = loaded["a"].extension
        extensions = registry.ExtensionRegistry(found, changes=self.feed, code=loaded)
        operations = builtin_registry()
        runtime = SimpleNamespace(registry=operations,
                                  extension_private=lambda ext_id: PrivateFolder(self.paths.instance_root, ext_id))
        registry.install_code(runtime, extensions, operations)
        extensions.sync(self.database, self.layer)
        self.assertEqual((extensions.get("a").status, extensions.get("a").note),
                         ("needs_attention", NEEDS.format("keyed")))
        self.assertEqual(getattr(consumer, "install_calls", 0), 0)
        self.assertFalse(operations.known("a_ping"))
        self.assertEqual((extensions.get("other").status, operations.known("other_ping")), ("ready", True))


# The instance every refusal test starts from, made once per process: both classes below share the one seeded
# instance of ``TablesRuntimeCase`` (``shared``), so a second making would find the first one's folders in the way.
REFUSAL = {}


class RefusalCase(TablesRuntimeCase):
    """A started instance with a provider, its consumer and an unrelated extension; the tests are in the two classes
    below, so that each stays within the time limit of one test run."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not REFUSAL:
            REFUSAL["pristine"] = cls.seed_refusal_instance()
        cls.pristine = REFUSAL["pristine"]

    @classmethod
    def seed_refusal_instance(cls):
        """Start the provider, its consumer and the unrelated extension once on a clean copy of the seeded instance,
        and keep the folder that results; it is the copy every test starts from."""
        remove_tree(cls.paths.instance_root)
        private_files.make_private_directory(cls.paths.instance_root, parents=True)
        shutil.copytree(cls.pristine, cls.paths.instance_root, symlinks=True, dirs_exist_ok=True)
        shutil.rmtree(cls.paths.installed_extensions / "network")
        fixture(cls.paths.installed_extensions, "keyed")
        fixture(cls.paths.installed_extensions, "network", needs=("keyed",), addition=COUNT_INSTALL)
        fixture(cls.paths.installed_extensions, "other")
        from qorqut.service.runtime import build_runtime
        path = list(sys.path)
        runtime = build_runtime(cls.export, paths=cls.paths, make_tables=True)
        try:
            runtime.own_instance()
            runtime.extension_registry.sync(runtime.database, runtime.agentic_layer)
            runtime.extension_setups.kept_new()
        finally:
            close_files(runtime)
            sys.path[:] = path
            forget("keyed", "network", "other")
        pristine = cls.paths.instance_root.parent / "refusal-pristine"
        shutil.copytree(cls.paths.instance_root, pristine, symlinks=True)
        return pristine

    def setUp(self):
        super().setUp()
        for ext_id in ("keyed", "network", "other"):
            shutil.rmtree(self.paths.installed_extensions / ext_id)
        self.closed = set()
        self.keyed = fixture(self.paths.installed_extensions, "keyed")
        self.network = fixture(self.paths.installed_extensions, "network", needs=("keyed",), addition=COUNT_INSTALL)
        fixture(self.paths.installed_extensions, "other")

    def start(self, make_tables=True):
        from qorqut.service.runtime import build_runtime
        runtime = build_runtime(self.export, paths=self.paths, make_tables=make_tables)
        runtime.own_instance()
        runtime.extension_registry.sync(runtime.database, runtime.agentic_layer)
        runtime.extension_setups.kept_new()
        self.addCleanup(self.close, runtime)
        return runtime

    def close(self, runtime):
        if id(runtime) in self.closed:
            return
        self.closed.add(id(runtime))
        close_files(runtime)
        folders = {str(self.paths.installed_extensions / ext_id / "code")
                   for ext_id in ("a", "keyed", "network", "other")}
        sys.path[:] = [entry for entry in sys.path if entry not in folders]
        forget("a", "keyed", "network", "other")

    def code(self, ext_id):
        return self.paths.installed_extensions / ext_id / "code" / f"qorqut_{ext_id}" / "extension.py"

    def add(self, ext_id, addition):
        path = self.code(ext_id)
        path.write_text(path.read_text() + addition)
        importlib.invalidate_caches()

    def assert_blocked(self, runtime, ext_id="network", provider="keyed", *, check_visibility=False):
        entry = runtime.extension_registry.get(ext_id)
        self.assertEqual((entry.status, entry.note), ("needs_attention", NEEDS.format(provider)))
        self.assertNotIn(ext_id, runtime.extension_registry.code)
        self.assertEqual(runtime.extension_gates.get(ext_id, ()), ())
        for agent in (self.created["agents"]["ordubashy"], self.created["agents"]["learning-applier"]):
            self.assertFalse(runtime.extension_registry.is_on(ext_id, agent))
            if check_visibility:
                self.assertNotIn(f"{ext_id}_ping", self.tools(runtime, agent))
                self.assertNotIn(f"qorqut-plugin-{ext_id}", self.skills(runtime, agent))
        self.assertEqual(runtime.extension_registry.get("other").status, "ready")
        self.assertTrue(runtime.registry.known("other_ping"))
        self.assertTrue(runtime.extension_registry.is_on("other", self.created["agents"]["ordubashy"]))
        if check_visibility:
            self.assertIn("other_ping", self.tools(runtime, self.created["agents"]["ordubashy"]))


class ProviderFailureTest(RefusalCase):
    def test_factory_failure_blocks_tools_and_plugin(self):
        self.add("keyed", FACTORY_FAULT)
        runtime = self.start()
        self.assert_blocked(runtime, check_visibility=True)
        self.assertFalse(runtime.registry.known("network_ping"))
        self.assertNotIn("network", runtime.selection.ids)

    def test_install_failure_never_calls_the_consumer_install(self):
        self.add("keyed", INSTALL_FAULT)
        runtime = self.start()
        self.assert_blocked(runtime)
        self.assertFalse(runtime.registry.known("network_ping"))
        self.assertEqual(getattr(runtime.extensions["network"], "install_calls", 0), 0)

    def test_tables_refused_by_make_unloads_the_consumer(self):
        self.add("keyed", TABLES)
        with mock.patch("qorqut.bootstrap.extension_tables.make", return_value={"keyed": "The tables failed."}):
            runtime = self.start()
        self.assert_blocked(runtime)
        self.assertNotIn("network", runtime.selection.ids)
        self.assertFalse(runtime.registry.known("network_ping"))

    def test_tables_left_for_the_next_start_unload_the_consumer(self):
        self.add("keyed", TABLES)
        runtime = self.start(make_tables=False)
        self.assert_blocked(runtime)
        self.assertNotIn("network", runtime.selection.ids)


class ServiceAndRepairTest(RefusalCase):
    def test_service_failure_clears_already_built_transitive_gates(self):
        fixture(self.paths.installed_extensions, "a", needs=("network",))
        self.add("keyed", SERVICES_FAULT)
        runtime = self.start()
        self.assert_blocked(runtime)
        self.assert_blocked(runtime, "a", "network")
        self.assertEqual(runtime.extension_gates["a"], ())
        self.assertEqual(runtime.extension_gates["network"], ())

    def test_services_that_do_not_fit_block_the_consumer(self):
        code = self.code("keyed")
        code.write_text(code.read_text().replace('ServiceDeclaration("keyed_ticker"',
                                                 'ServiceDeclaration("background"'))
        runtime = self.start()
        self.assert_blocked(runtime)

    def test_provider_not_set_up_does_not_block_the_consumer(self):
        manifest = self.keyed / "extension.yaml"
        data = yaml.safe_load(manifest.read_text())
        data["setup"] = yaml.safe_load((KEYED / "extension.yaml").read_text())["setup"]
        manifest.write_text(yaml.safe_dump(data, sort_keys=False))
        runtime = self.start()
        with runtime.database.transaction() as uow:
            runtime.extension_registry.set_status("keyed", "not_set_up", uow=uow)
        self.assertEqual(runtime.extension_registry.get("keyed").status, "not_set_up")
        self.assertEqual(runtime.extension_registry.get("network").status, "ready")
        self.assertIn("network", runtime.extension_registry.code)
        self.assertIn("network_ping", self.tools(runtime, self.created["agents"]["ordubashy"]))

    def test_repair_restores_a_saved_switch_and_registers_once(self):
        agent = self.created["agents"]["ordubashy"]
        initial = self.start()
        answer = self.invoke(initial, "extensions_switch", {"extension": "network", "agent_id": agent, "on": True})
        self.assertEqual(answer.status, "ok", plain(answer.error))
        self.close(initial)
        original = self.code("keyed").read_text()
        self.add("keyed", FACTORY_FAULT)
        broken = self.start()
        self.assert_blocked(broken)
        self.close(broken)
        self.code("keyed").write_text(original)
        importlib.invalidate_caches()
        repaired = self.start()
        self.assertEqual(repaired.extension_registry.get("network").status, "ready")
        self.assertTrue(repaired.extension_registry.is_on("network", agent))
        self.assertIn("network_ping", self.tools(repaired, agent))
        self.assertIn("qorqut-plugin-network", self.skills(repaired, agent))
        self.assertEqual([item.name for item in repaired.registry.installed()].count("network_ping"), 1)
        self.assertEqual(repaired.extensions["network"].install_calls, 1)


if __name__ == "__main__":
    unittest.main()
