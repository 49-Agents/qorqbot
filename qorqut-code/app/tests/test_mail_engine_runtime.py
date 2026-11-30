"""The built-in email engine and the new-mail note writer in a real runtime: both start with the service, with no mail
account and no extension that uses mail, and both stop with it.

Built like ``test_extension_runtime`` (an instance seeded from an export of this checkout's last commit; the code that runs is
the code being tested). The engine is the real ``python -m engine_email``; nothing outside this machine is contacted."""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from test_extension_runtime import EXAMPLE, RuntimeCase  # noqa: E402

from qorqut.mail_engine.client import ENDPOINT_FILE, Engine, engine_directory  # noqa: E402


class EngineInTheService(RuntimeCase):
    FOLDER = EXAMPLE

    def endpoint(self):
        try:
            return json.loads((engine_directory(self.paths) / ENDPOINT_FILE).read_text())
        except (OSError, ValueError):
            return None

    def start_service(self):
        """The runtime as the service assembles it (``assemble``): the narrower ``build_runtime`` composes no engine."""
        from qorqut.service.main import assemble
        app = assemble(self.export, paths=self.paths, origins=["http://127.0.0.1:1"], endpoint="http://127.0.0.1:1/mcp",
                       nightly_maintenance=None)
        runtime = app.state.runtime
        runtime.start()
        self.addCleanup(runtime.stop)
        return runtime

    def test_the_service_runs_the_engine_and_the_note_writer_with_no_mail_account_and_stops_them(self):
        runtime = self.start_service()
        self.assertTrue(runtime.mail_engine.running())
        self.assertTrue(runtime.mail_arrivals.running())
        end, data = time.monotonic() + 30, None
        while data is None and time.monotonic() < end:
            data = self.endpoint()
            time.sleep(0.1)
        self.assertIsNotNone(data, "the engine did not become healthy")
        self.assertEqual(Engine(self.paths).accounts(), [])
        self.assertEqual(Engine(self.paths).arrivals(0, 1), {"items": [], "latest": 0})
        process = runtime.mail_engine.process
        runtime.stop()
        self.assertFalse(runtime.mail_engine.running())
        self.assertFalse(runtime.mail_arrivals.running())
        self.assertIsNotNone(process.poll())
        self.assertIsNone(self.endpoint())


if __name__ == "__main__":
    unittest.main()
