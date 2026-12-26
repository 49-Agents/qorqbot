"""The dashboard's own service worker route. The real ``create_app`` is built with a stub runtime and a temporary dashboard
root, so this covers the route, its media type and its revalidation header (and the 404 that makes a first registration
fail) without a database, an API, an agent or a browser. Needs the service extras (Starlette); otherwise it is skipped."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

try:
    from starlette.testclient import TestClient
    SERVICE = True
except ImportError:                                            # the service extras are not installed
    SERVICE = False

WORKER = "// The dashboard's service worker.\nself.SHELL_VERSION = 1;\n"


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class ServiceWorkerRouteTest(unittest.TestCase):
    def dashboard(self, *, worker=True):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "js").mkdir()
        (root / "css").mkdir()
        if worker:
            (root / "sw.js").write_text(WORKER)
        return root

    def client(self, root):
        from qorqut.service import web
        runtime = mock.MagicMock()
        runtime.selection.extensions = []
        transport = SimpleNamespace(manager=SimpleNamespace(run=mock.Mock()))
        with mock.patch.object(web, "HTTPAPI"), mock.patch.object(web, "MCPTransport", return_value=transport), \
                mock.patch.object(web, "OriginPolicy"):
            app = web.create_app(runtime, origins=[], dashboard_root=root, authentication=mock.Mock())
        client = TestClient(app)
        self.addCleanup(client.close)
        return client

    def test_the_worker_is_served_revalidated(self):
        response = self.client(self.dashboard()).get("/sw.js")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "text/javascript; charset=utf-8")
        self.assertEqual(response.headers["cache-control"], "no-cache")
        self.assertEqual(response.text, WORKER)

    def test_a_missing_worker_is_a_404(self):
        response = self.client(self.dashboard(worker=False)).get("/sw.js")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")


if __name__ == "__main__":
    unittest.main()