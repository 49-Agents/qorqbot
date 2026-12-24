"""The loader may roll back only the refused extension's own imports and search path entries."""
import importlib
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut import extension_registry as registry
from qorqut.extensions import NO_EXTENSIONS
from qorqut_operations.application.registry import OperationRegistry


PROBE = """
from qorqut.extensions import Extension, OwnerRoute
import _x1_prior as prior

class Probe(Extension):
    id = "probe"

def create():
    from _x1_prior import helper
    import _x1_prior.child
    import _x1_wheel, _x1_host
    prior.attempts.append((helper, _x1_wheel, _x1_host))
    return object() if prior.invalid else Probe()
"""

OTHER = """
from qorqut.extensions import Extension
import _x1_prior, _x1_existing

class Other(Extension):
    id = "other"
    def setup_handler(self):
        return _x1_prior, _x1_existing
"""


class RefusedImportsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.code = self.root / "probe" / "code"
        self.site = self.root / "probe" / "deps" / "site"
        package = self.code / "_x1_prior"
        package.mkdir(parents=True)
        self.site.mkdir(parents=True)
        (package / "__init__.py").write_text("attempts = []\ninvalid = False\nchild = object()\n")
        for name in ("helper", "child", "late", "separate"):
            (package / f"{name}.py").touch()
        (self.site / "_x1_existing.py").touch()
        (self.site / "_x1_wheel.py").touch()
        (self.root / "_x1_host.py").touch()
        (self.code / "_x1_host.py").write_text("raise ImportError('host must come first')\n")
        (self.site / "_x1_other.py").write_text("raise ImportError('code must come first')\n")

        # One existing copy of code/ comes *after* the first site. Removing the last match changes the order.
        self.enterContext(mock.patch.object(sys, "path", [str(self.root), *sys.path, str(self.code), str(self.site),
                                                          str(self.code), str(self.site)]))
        self.assertFalse(any(name.startswith("_x1_") for name in sys.modules))
        self.addCleanup(self.forget_fixture)
        self.prior = importlib.import_module("_x1_prior")
        self.child = self.prior.child
        self.existing = importlib.import_module("_x1_existing")
        self.before = sys.path.copy()

    def forget_fixture(self):
        for name in list(sys.modules):
            if name.startswith("_x1_"):
                del sys.modules[name]
        importlib.invalidate_caches()

    def folder(self, ext_id="probe", source=PROBE, factory="create", *, needs=(), setup=()):
        folder = self.root / ext_id
        code = folder / "code"
        code.mkdir(parents=True, exist_ok=True)
        (code / f"_x1_{ext_id}.py").write_text(source)
        importlib.invalidate_caches()      # setUp made Python list this folder; a file this new can be missing there
        manifest = SimpleNamespace(factory=f"_x1_{ext_id}:{factory}", requires_extensions=needs,
                                   version="1.0.0", setup_tools=setup, runs=None)
        return registry.Found(ext_id, folder, registry.DOWNLOADABLE, manifest)

    def assert_restored(self, path):
        self.assertIs(sys.modules.get("_x1_prior"), self.prior)
        self.assertIs(sys.modules.get("_x1_existing"), self.existing)
        self.assertIs(self.prior.child, self.child)
        self.assertFalse(hasattr(self.prior, "helper"))
        self.assertFalse(hasattr(self.prior, "late"))
        for name in ("_x1_probe", "_x1_prior.helper", "_x1_prior.child", "_x1_prior.late", "_x1_wheel"):
            self.assertNotIn(name, sys.modules)
        self.assertIs(sys.modules["_x1_host"], self.prior.attempts[-1][2])
        self.assertEqual(sys.path, path)

    def test_invalid_factory_then_retry_and_success_alongside_another_extension(self):
        item = self.folder()
        other = self.folder("other", OTHER, "Other")
        _, selection, loaded = registry.load_code((other,), NO_EXTENSIONS)
        healthy = loaded["other"].extension
        path = sys.path.copy()
        self.prior.invalid = True
        for attempt in (1, 2):
            found, chosen, refused = registry.load_code((item,), selection)
            self.assertEqual(found[0].findings, (registry.load_finding("not_the_extension", "probe"),))
            self.assertIs(chosen, selection)
            self.assertEqual(refused, {})
            self.assertEqual(len(self.prior.attempts), attempt)
            self.assert_restored(path)
            self.assertEqual(healthy.setup_handler(), (self.prior, self.existing))

        self.prior.invalid = False
        _, chosen, loaded = registry.load_code((item,), selection)
        self.assertEqual(chosen.ids, ("other", "probe"))
        self.assertIsInstance(loaded["probe"].extension, sys.modules["_x1_probe"].Probe)
        self.assertIs(sys.modules["_x1_prior"], self.prior)
        for index, name in enumerate(("_x1_prior.helper", "_x1_wheel")):
            imports = [attempt[index] for attempt in self.prior.attempts]
            self.assertEqual(len(set(imports)), 3)
            self.assertIs(sys.modules[name], imports[-1])
        path.insert(next(i for i, entry in enumerate(path) if registry.extension_deps.is_site(entry)), str(self.code))
        self.assertEqual(sys.path, [*path, str(self.site)])

    def test_cleanup_resolves_each_root_once_with_multiple_imports_and_duplicate_paths(self):
        counts = {self.code: 0, self.site: 0}
        resolve = Path.resolve

        def counted(path, *args, **kwargs):
            if path in counts:
                counts[path] += 1
            return resolve(path, *args, **kwargs)

        self.prior.invalid = True
        item = self.folder()
        with mock.patch.object(Path, "resolve", counted):
            made, problem = registry._loaded(item)
        self.assertEqual((made, problem), (None, ("not_the_extension", None)))
        self.assertEqual((counts[self.code], counts[self.site]), (1, 1))
        self.assert_restored(self.before)

    def test_unknown_setup_tool_restores_the_exact_path(self):
        found, _, loaded = registry.load_code((self.folder(setup=("probe_unknown",)),), NO_EXTENSIONS)
        self.assertEqual((found[0].findings, loaded), ((registry.load_finding("setup_tools", "probe"),), {}))
        self.assertEqual(sys.path, self.before)
        self.assert_restored(self.before)

    def test_table_refusal_also_removes_the_import_made_by_tables(self):
        item = self.folder(source=PROBE + """
def tables(self):
    import _x1_prior.late
    raise ValueError
Probe.tables = tables
""")
        found, _, loaded = registry.load_code((item,), NO_EXTENSIONS)
        self.assertEqual((found[0].findings, loaded), ((registry.NOT_LOADED.format("ValueError"),), {}))
        self.assert_restored(self.before)

    def test_duplicate_owner_routes_refused_by_selection(self):
        item = self.folder(source=PROBE + """
route = OwnerRoute("GET", ("root", "extensions", "probe"), lambda: None)
Probe.owner_routes = lambda self: (route, route)
""")
        found, _, loaded = registry.load_code((item,), NO_EXTENSIONS)
        self.assertEqual((found[0].findings, loaded), ((registry.NOT_LOADED.format("DomainError"),), {}))
        self.assert_restored(self.before)

    def test_dependent_unloaded_when_its_provider_is_refused(self):
        item = self.folder(needs=("other",))
        provider = self.folder("other", OTHER + "\ndef create(): return object()\n")
        found, chosen, loaded = registry.load_code((item, provider), NO_EXTENSIONS)
        self.assertEqual(found[0].findings, (registry.NEEDS_FAILED.format("other"),))
        self.assertEqual((chosen.ids, loaded), ((), {}))
        self.assertNotIn("_x1_other", sys.modules)
        self.assert_restored(self.before)

    def test_install_refusal_keeps_independent_imports_and_replacements(self):
        item = self.folder(source=PROBE + """
def __getattr__(name):
    raise AssertionError(name)

def install(self, runtime):
    import _x1_prior.late
    raise RuntimeError
Probe.install = install
""")
        other = self.folder("other", OTHER, "Other")
        found, _, loaded = registry.load_code((item, other), NO_EXTENSIONS)
        extensions = registry.ExtensionRegistry(found, code=loaded)
        independent = importlib.import_module("_x1_prior.separate")
        # Only the module cache changes for child. A fresh import of helper changes both bindings.
        sys.modules["_x1_prior.child"] = independent
        del sys.modules["_x1_prior.helper"]
        replacement = importlib.import_module("_x1_prior.helper")
        registry.install_code(SimpleNamespace(), extensions, OperationRegistry())
        self.assertEqual(set(extensions.code), {"other"})
        self.assertEqual(extensions.setup_handler("other"), (self.prior, self.existing))
        self.assertIs(sys.modules.get("_x1_prior.separate"), independent)
        self.assertIs(sys.modules.get("_x1_prior.child"), independent)
        self.assertIs(self.prior.child, self.child)
        self.assertIs(sys.modules.get("_x1_prior.helper"), replacement)
        self.assertIs(self.prior.helper, replacement)
        self.assertNotIn("_x1_prior.late", sys.modules)
        self.assertFalse(hasattr(self.prior, "late"))
        self.assertNotIn("_x1_probe", sys.modules)
        self.assertNotIn("_x1_wheel", sys.modules)
        expected = self.before.copy()
        expected.insert(next(i for i, entry in enumerate(expected) if registry.extension_deps.is_site(entry)),
                        str(other.folder / "code"))
        self.assertEqual(sys.path, expected)

    def optional_import(self, *, required):
        package = self.site / "_x1_optional"
        nested = package / "parts" / "nested"
        nested.mkdir(parents=True)
        (nested / "leaf.py").write_text("import _x1_prior\n_x1_prior.ran_leaf = True\n")
        (package / "__init__.py").write_text("from .parts.nested import leaf\nraise ImportError('unavailable')\n")
        self.prior.required = required
        return self.folder(factory="with_optional", source=PROBE + """
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import OperationDescriptor

operation = OperationDescriptor("probe_read", {"type": "object"}, effect_kind="read", supports_signoff=False,
                                read=lambda *_: prior)
Probe.catalog = lambda self: (CatalogContribution(self.id, entries=(operation.metadata,)),)
Probe.install = lambda self, runtime: runtime.registry.register(operation)

def with_optional():
    probe = create()
    try:
        import _x1_optional
    except ImportError:
        if prior.required:
            raise
    return probe
""")

    def assert_optional_removed(self):
        self.assertTrue(self.prior.ran_leaf)
        self.assertFalse(any(name.startswith("_x1_optional") for name in sys.modules))
        self.assert_restored(self.before)
        self.assertEqual(list(map(id, sys.path)), list(map(id, self.before)))

    def test_failed_initializer_leaves_no_namespace_children_and_keeps_import_error(self):
        item = self.optional_import(required=True)
        found, chosen, loaded = registry.load_code((item,), NO_EXTENSIONS)
        self.assertEqual(found[0].findings, (registry.NOT_LOADED.format("ImportError"),))
        self.assertIs(chosen, NO_EXTENSIONS)
        self.assertEqual(loaded, {})
        self.assert_optional_removed()

    def test_handled_import_error_allows_registration_then_namespace_cleanup(self):
        item = self.optional_import(required=False)
        found, chosen, loaded = registry.load_code((item,), NO_EXTENSIONS)
        self.assertEqual(chosen.ids, ("probe",))
        self.assertNotIn("_x1_optional", sys.modules)
        for suffix in ("parts", "parts.nested", "parts.nested.leaf"):
            self.assertIn(f"_x1_optional.{suffix}", sys.modules)
        extensions = registry.ExtensionRegistry(found, code=loaded)
        operations = OperationRegistry()
        registry.install_code(SimpleNamespace(), extensions, operations)
        self.assertIs(operations.get("probe_read").read(), self.prior)
        extensions.refuse_code("probe", "late refusal")
        self.assert_optional_removed()

    def reimport_during_install(self, *, interim=None):
        item = self.folder(source=PROBE + """
import importlib

def install(self, runtime):
    self.again = importlib.import_module("_x1_prior.child")
    raise RuntimeError
Probe.install = install
""")
        found, _, loaded = registry.load_code((item,), NO_EXTENSIONS)
        extensions = registry.ExtensionRegistry(found, code=loaded)
        probe = loaded["probe"].extension
        first = sys.modules.pop("_x1_prior.child")
        self.assertIs(self.prior.child, first)
        if interim is not None:
            self.prior.child = interim
        registry.install_code(SimpleNamespace(), extensions, OperationRegistry())
        self.assertEqual(extensions._unloaded, {"probe": registry.NOT_LOADED.format("RuntimeError")})
        self.assertIsNot(probe.again, first)
        self.assertNotIn("_x1_prior.child", sys.modules)
        self.assertIs(sys.modules["_x1_prior"], self.prior)
        self.assertEqual(sys.path, self.before)

    def test_install_reimport_restores_original_binding(self):
        self.reimport_during_install()
        self.assert_restored(self.before)

    def test_install_reimport_restores_missing_binding(self):
        del self.prior.child
        self.reimport_during_install()
        self.assertNotIn("child", vars(self.prior))

    def test_install_reimport_keeps_newer_binding(self):
        newer = object()
        self.reimport_during_install(interim=newer)
        self.assertIs(self.prior.child, newer)

    def test_unload_preserves_an_attribute_replaced_without_changing_the_cache(self):
        found, chosen, loaded = registry.load_code((self.folder(),), NO_EXTENSIONS)
        self.prior.child = newer = object()
        registry.unload(found, chosen, loaded, "probe", "late refusal")
        self.assertIs(self.prior.child, newer)
        self.assertNotIn("_x1_prior.child", sys.modules)
        self.assertEqual(sys.path, self.before)

    def namespace_part(self, key):
        item = self.folder(key, f"""
import _x1_mesh.group.{key}
from qorqut.extensions import Extension
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import OperationDescriptor

def read(*args):
    import _x1_mesh.group.{key}
    return _x1_mesh.group.{key}

op = OperationDescriptor("{key}_read", {{"type": "object"}}, effect_kind="read", supports_signoff=False, read=read)

class Part(Extension):
    id = "{key}"
    def catalog(self):
        return (CatalogContribution(self.id, entries=(op.metadata,)),)
    def install(self, runtime):
        if runtime.refuse:
            raise LookupError
        runtime.registry.register(op)
""", "Part")
        group = item.folder / "deps" / "site" / "_x1_mesh" / "group"
        group.mkdir(parents=True)
        (group / f"{key}.py").touch()
        return item

    def load_part(self, item):
        found, chosen, loaded = registry.load_code((item,), NO_EXTENSIONS)
        self.assertEqual(chosen.ids, (item.id,))
        return registry.ExtensionRegistry(found, code=loaded)

    def check_namespace_retry(self, refused, healthy):
        parts = {key: self.namespace_part(key) for key in ("alpha", "beta")}
        active = {key: self.load_part(item) for key, item in parts.items()}
        root = sys.modules["_x1_mesh"]
        group = root.group
        first = sys.modules[f"_x1_mesh.group.{refused}"]
        leaf = sys.modules[f"_x1_mesh.group.{healthy}"]
        operations = OperationRegistry()
        registry.install_code(SimpleNamespace(refuse=False), active[healthy], operations)
        action = operations.get(f"{healthy}_read")

        def check(*keys):
            self.assertIs(action.read(), leaf)
            self.assertIs(sys.modules["_x1_mesh"], root)
            self.assertIs(sys.modules["_x1_mesh.group"], group)
            self.assertIs(root.group, group)
            self.assertIs(sys.modules[f"_x1_mesh.group.{healthy}"], leaf)
            self.assertIs(vars(group)[healthy], leaf)
            expected = self.before.copy()
            sites = [parts[key].folder / "deps" / "site" for key in keys]
            for key in keys:
                index = next(i for i, entry in enumerate(expected) if registry.extension_deps.is_site(entry))
                expected.insert(index, str(parts[key].folder / "code"))
            self.assertEqual(sys.path, [*expected, *map(str, sites)])
            self.assertEqual(list(map(Path, group.__path__)), [site / "_x1_mesh" / "group" for site in sites])
            if refused not in keys:
                self.assertNotIn(f"_x1_mesh.group.{refused}", sys.modules)
                self.assertNotIn(refused, vars(group))

        check("alpha", "beta")
        registry.install_code(SimpleNamespace(refuse=True), active[refused], operations)
        self.assertEqual(active[refused]._unloaded, {refused: registry.NOT_LOADED.format("LookupError")})
        check(healthy)
        retry = self.load_part(parts[refused])
        registry.install_code(SimpleNamespace(refuse=False), retry, operations)
        self.assertIsNot(vars(group)[refused], first)
        self.assertIs(operations.get(f"{refused}_read").read(), vars(group)[refused])
        check(healthy, refused)
        retry.refuse_code(refused, "done")
        check(healthy)
        active[healthy].refuse_code(healthy, "done")
        self.assertNotIn(healthy, vars(group))
        self.assertFalse(any(name.startswith("_x1_mesh") for name in sys.modules))
        self.assertEqual(list(map(id, sys.path)), list(map(id, self.before)))

    def test_namespace_creator_refused_before_sibling(self):
        self.check_namespace_retry("alpha", "beta")

    def test_namespace_creator_unloaded_last(self):
        self.check_namespace_retry("beta", "alpha")

    def test_independent_namespace_child_keeps_its_parents(self):
        host = self.root / "_x1_mesh" / "group"
        host.mkdir(parents=True)
        (host / "watch.py").touch()
        importlib.invalidate_caches()
        active = self.load_part(self.namespace_part("alpha"))
        root = sys.modules["_x1_mesh"]
        group = root.group
        watch = importlib.import_module("_x1_mesh.group.watch")
        active.refuse_code("alpha", "done")
        self.assertIs(sys.modules["_x1_mesh"], root)
        self.assertIs(sys.modules["_x1_mesh.group"], group)
        self.assertIs(root.group.watch, watch)
        self.assertIs(sys.modules["_x1_mesh.group.watch"], watch)
        self.assertNotIn("alpha", vars(group))
        self.assertNotIn("_x1_mesh.group.alpha", sys.modules)
        self.assertEqual(sys.path, self.before)

    def test_preexisting_empty_namespace_and_leaf_binding_survive(self):
        (self.root / "_x1_mesh" / "group").mkdir(parents=True)
        importlib.invalidate_caches()
        group = importlib.import_module("_x1_mesh.group")
        root = sys.modules["_x1_mesh"]
        group.alpha = prior = object()
        active = self.load_part(self.namespace_part("alpha"))
        self.assertIs(group.alpha, sys.modules["_x1_mesh.group.alpha"])
        active.refuse_code("alpha", "done")
        self.assertIs(sys.modules["_x1_mesh"], root)
        self.assertIs(sys.modules["_x1_mesh.group"], group)
        self.assertIs(root.group.alpha, prior)
        self.assertNotIn("_x1_mesh.group.alpha", sys.modules)
        self.assertEqual(sys.path, self.before)

    def test_prior_binding_of_shared_namespace_restored_after_last_child(self):
        (self.root / "_x1_mesh").mkdir()
        importlib.invalidate_caches()
        root = importlib.import_module("_x1_mesh")
        root.group = prior = object()
        alpha = self.load_part(self.namespace_part("alpha"))
        beta = self.load_part(self.namespace_part("beta"))
        group = root.group
        alpha.refuse_code("alpha", "done")
        self.assertIs(root.group, group)
        self.assertIs(root.group.beta, sys.modules["_x1_mesh.group.beta"])
        beta.refuse_code("beta", "done")
        self.assertIs(sys.modules["_x1_mesh"], root)
        self.assertIs(root.group, prior)
        self.assertNotIn("_x1_mesh.group", sys.modules)
        self.assertEqual(sys.path, self.before)

    def test_reading_cached_namespace_leaf_does_not_keep_it_loaded(self):
        alpha = self.load_part(self.namespace_part("alpha"))
        reader = self.folder("other", "import _x1_mesh.group.alpha\n" + OTHER, "Other")
        other = self.load_part(reader)
        alpha.refuse_code("alpha", "done")
        self.assertFalse(any(name.startswith("_x1_mesh") for name in sys.modules))
        self.assertEqual(other.setup_handler("other"), (self.prior, self.existing))
        other.refuse_code("other", "done")
        self.assertEqual(sys.path, self.before)

    # A package can replace its own module object with one that has no __path__: CPython then raises while refreshing
    # a child's namespace path. One such module must not stop a load, an install, a refusal or an unload.
    FACE = """
import sys
from .parts import leaf
class Face:
    def __init__(self):
        self.value = leaf.value
{extra}sys.modules[__name__] = Face()
"""
    RAISES = "    def __getattr__(self, name):\n        raise RuntimeError('no ' + name)\n"

    def replaced(self, root=None, extra=""):
        """A package under ``root`` (code/ when None) that imports a child from a folder with no __init__.py, then puts
        its own object in sys.modules[__name__]. Its child's namespace path can no longer refresh."""
        root = self.code if root is None else root
        parts = root / "_x1_face" / "parts"
        parts.mkdir(parents=True)
        (parts / "leaf.py").write_text("def value(): return 42\n")
        (root / "_x1_face" / "__init__.py").write_text(self.FACE.format(extra=extra))
        importlib.invalidate_caches()

    def assert_replaced_gone(self):
        self.assertFalse(any(name.startswith("_x1_face.") for name in sys.modules))

    def test_replaced_package_in_code_loads_and_unloads(self):
        self.replaced()
        item = self.folder(source=PROBE + "import _x1_face\nassert _x1_face.value() == 42\n")
        found, chosen, loaded = registry.load_code((item,), NO_EXTENSIONS)
        self.assertEqual((found[0].findings, chosen.ids), ((), ("probe",)))
        extensions = registry.ExtensionRegistry(found, code=loaded)
        extensions.refuse_code("probe", "done")
        self.assert_replaced_gone()
        self.assertEqual(sys.path, self.before)
        self.assert_restored(self.before)

    def test_replaced_package_in_extension_site_loads(self):
        self.replaced(self.site)
        item = self.folder(source=PROBE + "import _x1_face\nassert _x1_face.value() == 42\n")
        found, _, loaded = registry.load_code((item,), NO_EXTENSIONS)
        self.assertEqual((found[0].findings, set(loaded)), ((), {"probe"}))
        self.assertIs(loaded["probe"].extension.__class__, sys.modules["_x1_probe"].Probe)

    def test_replaced_package_imported_first_by_the_host_loads(self):
        # The package lives in a host folder, not in the extension's own: the extension is only the first importer.
        self.replaced(self.root)
        item = self.folder(source=PROBE + "import _x1_face\nassert _x1_face.value() == 42\n")
        found, _, loaded = registry.load_code((item,), NO_EXTENSIONS)
        self.assertEqual((found[0].findings, set(loaded)), ((), {"probe"}))
        extensions = registry.ExtensionRegistry(found, code=loaded)
        extensions.refuse_code("probe", "done")
        # A module outside the extension's folders is not the extension's to remove, refused or not.
        self.assertIn("_x1_face", sys.modules)
        self.assertIn("_x1_face.parts.leaf", sys.modules)

    def test_replaced_package_imported_during_install_loads(self):
        self.replaced()
        item = self.folder(source=PROBE + """
def install(self, runtime):
    import _x1_face
    assert _x1_face.value() == 42
Probe.install = install
""")
        found, _, loaded = registry.load_code((item,), NO_EXTENSIONS)
        extensions = registry.ExtensionRegistry(found, code=loaded)
        registry.install_code(SimpleNamespace(), extensions, OperationRegistry())
        self.assertEqual((set(extensions.code), extensions._unloaded), ({"probe"}, {}))

    def test_replaced_package_in_refused_factory_keeps_finding_path_and_sibling(self):
        self.replaced()
        self.prior.invalid = True
        item = self.folder(source=PROBE + "import _x1_face\n")
        other = self.folder("other", OTHER, "Other")
        found, chosen, loaded = registry.load_code((item, other), NO_EXTENSIONS)
        self.assertEqual(found[0].findings, (registry.load_finding("not_the_extension", "probe"),))
        self.assertEqual((chosen.ids, set(loaded)), (("other",), {"other"}))
        self.assert_replaced_gone()
        expected = self.before.copy()
        expected.insert(next(i for i, entry in enumerate(expected) if registry.extension_deps.is_site(entry)),
                        str(other.folder / "code"))
        self.assertEqual(sys.path, expected)
        self.assert_restored(expected)

    def test_replaced_package_in_folder_only_cleanup(self):
        self.replaced()
        self.assertIs(importlib.import_module("_x1_face").value(), 42)
        registry._forget(self.code)
        self.assert_replaced_gone()
        self.assertNotIn("_x1_probe", sys.modules)

    def test_replaced_parent_lookup_raises_another_error(self):
        self.replaced(extra=self.RAISES)
        item = self.folder(source=PROBE + "import _x1_face\nassert _x1_face.value() == 42\n")
        found, _, loaded = registry.load_code((item,), NO_EXTENSIONS)
        self.assertEqual((found[0].findings, set(loaded)), ((), {"probe"}))

    def test_unreadable_spec_and_path_still_read_the_file(self):
        # Reading origin raises, and the path object raises and keeps no last known locations, but __file__ is a real
        # file in the extension's code folder: the module is still the extension's to remove.
        (self.code / "_x1_plain.py").write_text("""
import sys, types
module = types.ModuleType("_x1_plain")

class Spec:
    def __getattr__(self, name):
        if name == "origin":
            raise RuntimeError("no origin")
        raise AttributeError(name)

class Paths:
    def __iter__(self):
        raise RuntimeError("no paths")

module.__spec__ = Spec()
module.__path__ = Paths()
module.__file__ = __file__
sys.modules["_x1_plain"] = module
""")
        item = self.folder(source=PROBE + "import _x1_plain\n")
        found, _, loaded = registry.load_code((item,), NO_EXTENSIONS)
        self.assertEqual((found[0].findings, set(loaded)), ((), {"probe"}))
        extensions = registry.ExtensionRegistry(found, code=loaded)
        extensions.refuse_code("probe", "done")
        self.assertNotIn("_x1_plain", sys.modules)
        self.assertEqual(sys.path, self.before)

    def test_replaced_location_is_not_a_path(self):
        (self.code / "_x1_odd.py").write_text(
            "import sys, types\nodd = types.ModuleType('_x1_odd')\nodd.__file__ = 7\nsys.modules['_x1_odd'] = odd\n")
        item = self.folder(source=PROBE + "import _x1_odd\n")
        found, _, loaded = registry.load_code((item,), NO_EXTENSIONS)
        self.assertEqual((found[0].findings, set(loaded)), ((), {"probe"}))
        odd = sys.modules["_x1_odd"]
        extensions = registry.ExtensionRegistry(found, code=loaded)
        extensions.refuse_code("probe", "done")
        # A module with no usable location is not the extension's to remove: an accepted limit.
        self.assertIs(sys.modules.get("_x1_odd"), odd)
        self.assertEqual(sys.path, self.before)
