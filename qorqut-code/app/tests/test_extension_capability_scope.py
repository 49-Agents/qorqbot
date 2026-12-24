"""The global capabilities of a contract extension and the tools that write an agent's scope, in a real runtime
(``test_extension_runtime.RuntimeCase``): ``agents_update`` accepts a capability that a loaded contract extension declares,
refuses one nobody declares, and still accepts today's. An extension whose install is refused has declared a capability
too, so the tool's schema offers it, but the profile check at call time reads the operation registry and refuses it."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from qorqut_operations.contracts import InvocationOptions, new_id, plain

import test_extension_runtime as runtime_tests

KEYED = runtime_tests.KEYED

# Each extension declares a capability of its own; the second one's install fails, so the extension is refused at start.
CAPABILITY = "\nKeyed.global_capabilities = lambda self: ('manage_{}',)\n"
FAILING_INSTALL = "\ndef _fail(self, runtime):\n    raise RuntimeError('boom')\n\n\nKeyed.install = _fail\n"


def place(parent, ext_id, addition):
    """The ``keyed`` example under ``ext_id``, its code carrying ``addition``."""
    folder = parent / ext_id
    shutil.copytree(KEYED, folder)
    if ext_id != "keyed":
        (folder / "code" / "qorqut_keyed").rename(folder / "code" / f"qorqut_{ext_id}")
        (folder / "plugin" / "skills" / "keyed").rename(folder / "plugin" / "skills" / ext_id)
        for path in folder.rglob("*"):
            if path.is_file():
                path.write_text(path.read_text().replace("keyed", ext_id))
    code = folder / "code" / f"qorqut_{ext_id}" / "extension.py"
    code.write_text(code.read_text() + CAPABILITY.format(ext_id) + addition)
    return folder


class CapabilityScopeTest(runtime_tests.RuntimeCase):
    @classmethod
    def setUpClass(cls):
        parent = Path(tempfile.mkdtemp()).resolve()
        cls.addClassCleanup(runtime_tests.remove_tree, parent)
        cls.FOLDER = place(parent, "keyed", "")
        second = place(parent, "second", FAILING_INSTALL)
        super().setUpClass()
        shutil.copytree(second, cls.paths.installed_extensions / "second")

    def setUp(self):
        super().setUp()
        path = list(sys.path)
        modules = {name: module for name, module in sys.modules.items() if name.split(".")[0] in ("qorqut_keyed", "qorqut_second")}
        for name in modules:
            del sys.modules[name]
        sys.path[:] = [entry for entry in sys.path if entry != str(KEYED / "code")]

        def restore():
            sys.path[:] = path
            for name in [name for name in sys.modules if name.split(".")[0] in ("qorqut_keyed", "qorqut_second")]:
                del sys.modules[name]
            sys.modules.update(modules)
        self.addCleanup(restore)

    def update(self, runtime, capabilities):
        """The owner's ``agents_update`` of Ordubashy's scope, at the profile's revision."""
        from qorqut.bootstrap.initialize import owner_context
        agent = self.created["agents"]["ordubashy"]
        with runtime.database.read() as uow:
            row = uow.connection.execute("SELECT revision FROM agent_profiles WHERE agent_id=?", (agent,)).fetchone()
        return runtime.application.invoke(
            owner_context(self.created["owner_principal_id"]), "agents_update",
            {"agent_id": agent, "changes": {"scope": {"kind": "ecosystem", "global_capabilities": capabilities}}},
            InvocationOptions(expected_revision=row["revision"], idempotency_key=new_id()))

    def held(self, runtime):
        import json
        with runtime.database.read() as uow:
            row = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?",
                                         (self.created["agents"]["ordubashy"],)).fetchone()
        return json.loads(row["profile_json"])["scope"]["global_capabilities"]

    def offered(self, runtime):
        scope = runtime.application.registry.schema_for("agents_update")["properties"]["changes"]["properties"]["scope"]
        return scope["properties"]["global_capabilities"]["items"]["enum"]

    def test_the_scope_takes_what_a_loaded_extension_declares_and_the_profile_check_decides(self):
        runtime = self.start()
        registry = runtime.application.registry
        self.assertEqual(runtime.extension_registry.get("keyed").status, "not_set_up")
        self.assertEqual(runtime.extension_registry.get("second").status, "needs_attention")
        # The registry took the capability of the extension whose install succeeded, and nothing of the other.
        self.assertEqual(registry.extension_global_capabilities, frozenset({"manage_keyed"}))
        # The tool's schema offers both, as both are declared by a loaded code part, and not a name nobody declares.
        offered = self.offered(runtime)
        self.assertIn("manage_keyed", offered)
        self.assertIn("manage_second", offered)
        self.assertNotIn("manage_nothing", offered)
        held = list(self.held(runtime))

        # Today's capability is still accepted.
        result = self.update(runtime, sorted({*held, "manage_calendar"}))
        self.assertEqual(result.status, "ok", plain(result.error))
        held = self.held(runtime)
        self.assertIn("manage_calendar", held)
        # So is the capability of an extension whose install succeeded.
        result = self.update(runtime, sorted({*held, "manage_keyed"}))
        self.assertEqual(result.status, "ok", plain(result.error))
        held = self.held(runtime)
        self.assertIn("manage_keyed", held)
        # A name nobody declares is refused by the tool's schema.
        refused = self.update(runtime, sorted({*held, "manage_nothing"}))
        self.assertEqual((refused.status, plain(refused.error)["code"]), ("error", "validation_error"))
        # The capability of an extension refused at install passes the schema and is refused by the profile check, which
        # reads the registry.
        refused = self.update(runtime, sorted({*held, "manage_second"}))
        self.assertEqual((refused.status, plain(refused.error)["code"]), ("error", "invalid_profile"))
        self.assertEqual(self.held(runtime), held)


if __name__ == "__main__":
    unittest.main()
