"""The built-in email engine and the new-mail note writer in a real runtime: they are the two services of the built-in extension
``mail``, which runs whenever it is installed. Both start with the service with no mail account, no agent and no extension that
uses mail, in the old places of the service's order and as recovery writers, and both stop with it.

Built like ``test_extension_runtime`` (an instance seeded from an export of this checkout's last commit; the code that runs is
the code being tested). The engine is the real ``python -m engine_email``; nothing outside this machine is contacted."""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import no_real_clients  # noqa: E402,F401 - before every product import
from test_extension_runtime import EXAMPLE, RuntimeCase  # noqa: E402

from qorqut.mail_engine.client import ENDPOINT_FILE, Engine, engine_directory  # noqa: E402


class EngineInTheService(RuntimeCase):
    FOLDER = EXAMPLE
    KEEP = ("mail",)

    def setUp(self):
        super().setUp()
        # Another test file may have imported the package from this checkout's folder; the start loads the export's copy.
        path, modules = list(sys.path), {name: module for name, module in sys.modules.items() if name.split(".")[0] == "qorqut_mail"}
        for name in modules:
            del sys.modules[name]

        def restore():
            sys.path[:] = path
            for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_mail"]:
                del sys.modules[name]
            sys.modules.update(modules)
        self.addCleanup(restore)

    def endpoint(self):
        try:
            return json.loads((engine_directory(self.paths) / ENDPOINT_FILE).read_text())
        except (OSError, ValueError):
            return None

    def start_service(self):
        """The runtime as the service assembles it (``assemble``)."""
        from qorqut.service.main import assemble
        app = assemble(self.export, paths=self.paths, origins=["http://127.0.0.1:1"], endpoint="http://127.0.0.1:1/mcp",
                       nightly_maintenance=None)
        runtime = app.state.runtime
        runtime.start()
        self.addCleanup(runtime.stop)
        return runtime

    @staticmethod
    def services(runtime):
        """``{lifecycle name: the service itself}`` of the ``mail`` extension's two gated services."""
        return {gate.inner.name: gate.inner.service for gate in runtime.extension_gates["mail"]}

    def test_the_service_runs_the_engine_and_the_note_writer_with_no_agent_and_no_mail_account_and_stops_them(self):
        """One start, as each start of a real runtime takes most of the time one test run may take."""
        runtime = self.start_service()
        # The extension is ready at once and is on for no agent.
        self.assertEqual(runtime.extension_registry.get("mail").status, "ready")
        self.assertEqual(runtime.extension_registry.get("mail").agents, ())
        services = self.services(runtime)
        self.assertEqual(sorted(services), ["mail_arrivals", "mail_engine"])
        self.assertTrue(services["mail_engine"].running())
        self.assertTrue(services["mail_arrivals"].running())
        # The two services keep their places in the service's order and are recovery writers; the core has neither step.
        lifetime = runtime.lifetime()
        names = [step.name for step in lifetime.steps]
        self.assertEqual(names[names.index("broadcast_dispatcher") + 1:][:3], ["mail_engine", "mail_arrivals", "sandbox"])
        order = list(lifetime.stop_order)
        self.assertEqual(order[order.index("broadcast_dispatcher"):][:4],
                         ["broadcast_dispatcher", "mail_arrivals", "mail_engine", "activity"])
        self.assertEqual(sum(name in ("mail_engine", "mail_arrivals") for name in names), 2)
        self.assertEqual(runtime.extension_writers(), ("mail_engine", "mail_arrivals"))
        self.assertTrue({"mail_engine", "mail_arrivals"} <= set(runtime.recovery_quiescer.required))
        self.assertFalse(hasattr(runtime, "mail_engine") or hasattr(runtime, "mail_arrivals"))
        # The new-mail inbox source is the extension's own, and it is there once.
        self.assertIsNotNone(runtime.selection.sources.get("mail_arrivals"))
        self.assertEqual(runtime.selection.sources.sources.count("mail_arrivals"), 1)
        # The engine is the real one, in the extension's private folder.
        end, data = time.monotonic() + 30, None
        while data is None and time.monotonic() < end:
            data = self.endpoint()
            time.sleep(0.1)
        self.assertIsNotNone(data, "the engine did not become healthy")
        self.assertEqual(engine_directory(self.paths), self.paths.instance_root / "private" / "extensions" / "mail")
        self.assertEqual(Engine(self.paths).accounts(), [])
        self.assertEqual(Engine(self.paths).arrivals(0, 1), {"items": [], "latest": 0})
        process = services["mail_engine"].process
        runtime.stop()
        self.assertFalse(services["mail_engine"].running())
        self.assertFalse(services["mail_arrivals"].running())
        self.assertIsNotNone(process.poll())
        self.assertIsNone(self.endpoint())


if __name__ == "__main__":
    unittest.main()
