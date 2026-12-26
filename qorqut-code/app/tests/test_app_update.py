"""The owner's update service, using only a local release server."""

from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import stat
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError
from qorqut import account, app_update

try:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    SERVICE = True
except ImportError:
    SERVICE = False


VERSION = "1.8.0"
PLATFORM = "ubuntu24-x86_64"
ARCHIVE = f"qorqbot-{VERSION}-{PLATFORM}.tar.gz"
STEPS = ("stop", "unpack", "check", "switch", "setup", "backup", "database", "instructions", "agents", "verify", "start")


def package(payload):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        if payload is not None:
            content = json.dumps(payload).encode()
            member = tarfile.TarInfo("qorqbot/runtime/PAYLOAD.json")
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return output.getvalue()


class ReleaseServer:
    def __init__(self):
        self.routes, self.requests = {}, []
        self.started, self.release = threading.Event(), threading.Event()
        service = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                service.requests.append(self.path)
                row = service.routes.get(self.path, {"status": 404, "body": b""})
                body = row.get("body", b"")
                self.send_response(row.get("status", 200))
                for name, value in row.get("headers", {}).items():
                    self.send_header(name, str(value))
                if "length" not in row:
                    self.send_header("Content-Length", str(len(body)))
                elif row["length"] is not None:
                    self.send_header("Content-Length", str(row["length"]))
                self.end_headers()
                try:
                    if row.get("pause"):
                        middle = max(1, len(body) // 2)
                        self.wfile.write(body[:middle])
                        self.wfile.flush()
                        service.started.set()
                        service.release.wait(5)
                        self.wfile.write(body[middle:])
                    else:
                        self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(1)

    def set_package(self, data, *, checksum=None, checksum_name=ARCHIVE, pause=False, length="default"):
        digest = checksum or hashlib.sha256(data).hexdigest()
        self.routes[f"/v{VERSION}/SHA256SUMS"] = {"body": f"{digest}  {checksum_name}\n".encode()}
        row = {"body": data, "pause": pause}
        if length != "default":
            row["length"] = length
        self.routes[f"/v{VERSION}/{ARCHIVE}"] = row
        self.started.clear()
        self.release.clear()


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "runtime").mkdir(mode=0o700)
        (self.root / "runtime" / "PAYLOAD.json").write_text(json.dumps({"format": 1, "version": "1.7.0", "platform": PLATFORM}))
        (self.root / ".run").mkdir(mode=0o700)
        (self.root / ".run" / "port").write_text("24000\n")
        self.runtime = self.root / "instance" / "operations" / ".runtime"
        self.release = ReleaseServer()
        self.addCleanup(self.release.close)
        self.env = {"QORQUT_FOLDER_ROOT": str(self.root), "QORQBOT_IN_APP_UPDATE": "1",
                    "QORQBOT_UPDATE_BASE": self.release.url}
        self.cache = mock.patch.dict(account._release_cache, {"latest": {"version": VERSION, "notes_url": "https://example.invalid/notes"}}, clear=True)
        self.cache.start()
        self.addCleanup(self.cache.stop)
        with app_update._lock:
            app_update._job = None
            app_update._swept.clear()
        self.addCleanup(self.stop_job)
        create_connection = socket.create_connection

        def local_only(address, *args, **kwargs):
            if address[0] != "127.0.0.1":
                raise AssertionError("A test tried to connect outside 127.0.0.1")
            return create_connection(address, *args, **kwargs)

        guard = mock.patch.object(socket, "create_connection", side_effect=local_only)
        guard.start()
        self.addCleanup(guard.stop)

    def stop_job(self):
        self.release.release.set()
        job = app_update._job
        if job and "thread" in job:
            job["thread"].join(5)
            self.assertFalse(job["thread"].is_alive())

    def view(self):
        return app_update.view(self.runtime, self.env)

    def act(self, action):
        return app_update.act(self.runtime, action, self.env)

    def wait_for(self, predicate, description):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            result = self.view()
            if predicate(result):
                return result
            time.sleep(0.01)
        self.fail(f"Timed out waiting for {description}: {self.view()}")

    def finish(self, phase):
        result = self.wait_for(lambda row: row["phase"] == phase, phase)
        job = app_update._job
        if job and "thread" in job:
            job["thread"].join(5)
            self.assertFalse(job["thread"].is_alive())
        return result

    def ready_file(self):
        data = package({"format": 1, "version": VERSION, "platform": PLATFORM})
        directory = self.root / ".updates" / "downloads"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.parent.chmod(0o700)
        path = directory / ARCHIVE
        path.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        (directory / (ARCHIVE + ".json")).write_text(json.dumps({"format": 1, "version": VERSION,
                                                               "platform": PLATFORM, "sha256": digest}))
        return path, digest

    def assert_validation(self, action, message=None):
        with self.assertRaises(DomainError) as caught:
            self.act(action)
        self.assertEqual(caught.exception.code, "validation_error")
        if message is not None:
            self.assertEqual(str(caught.exception), message)

    def test_unsupported_without_launcher_or_released_install(self):
        for changes in ({"QORQBOT_IN_APP_UPDATE": "0"}, {"QORQUT_FOLDER_ROOT": ""}):
            with mock.patch.dict(self.env, changes):
                status = self.view()
                self.assertFalse(status["supported"])
                self.assertEqual((status["phase"], status["last"], status["progress"]), ("idle", None, None))
                for action in ("download", "cancel", "restart", "dismiss"):
                    self.assert_validation(action)
        (self.root / "runtime" / "PAYLOAD.json").unlink()
        self.assertFalse(self.view()["supported"])
        for action in ("download", "cancel", "restart", "dismiss"):
            self.assert_validation(action)
        self.assertEqual(self.release.requests, [])

    def test_download_progress_verification_and_ready_survive_process_state(self):
        data = package({"format": 1, "version": VERSION, "platform": PLATFORM})
        self.release.set_package(data, pause=True)
        original = app_update._verify
        verifying, release_verify = threading.Event(), threading.Event()
        self.addCleanup(release_verify.set)

        def checked(*args):
            verifying.set()
            if not release_verify.wait(5):
                raise AssertionError("Verification was not released")
            return original(*args)

        with mock.patch.object(app_update, "_verify", side_effect=checked):
            first = self.act("download")
            self.assertEqual(first["phase"], "downloading")
            self.assertTrue(self.release.started.wait(5))
            progress = self.wait_for(lambda row: row["received"] > 0, "download progress")
            self.assertEqual(progress["phase"], "downloading")
            self.assertEqual(progress["size"], len(data))
            self.assertEqual(progress["progress"], min(99, progress["received"] * 100 // len(data)))
            self.release.release.set()
            self.assertTrue(verifying.wait(5))
            self.assertEqual(self.view()["phase"], "verifying")
            release_verify.set()
            self.finish("ready")
        directory = self.root / ".updates" / "downloads"
        path, metadata = directory / ARCHIVE, directory / (ARCHIVE + ".json")
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(json.loads(metadata.read_text()), {"format": 1, "version": VERSION, "platform": PLATFORM,
                                                          "sha256": hashlib.sha256(data).hexdigest()})
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for file in (path, metadata):
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        app_update._job = None
        self.assertEqual(self.view()["phase"], "ready")

    def test_download_refuses_bad_checksum_missing_package_and_wrong_details(self):
        valid = {"format": 1, "version": VERSION, "platform": PLATFORM}
        cases = [
            (valid, {"checksum": "0" * 64}, "The download did not match its expected checksum."),
            (valid, {"checksum_name": "other.tar.gz"}, "This release has no package for this computer."),
            ({**valid, "version": "1.9.0"}, {}, "The download has a different version."),
            ({**valid, "platform": "macos14-arm64"}, {}, "The download is for a different computer."),
            (None, {}, "The download is missing its version details."),
        ]
        for payload, options, message in cases:
            with self.subTest(message=message):
                self.release.set_package(package(payload), **options)
                self.act("download")
                failed = self.finish("failed")
                self.assertEqual(failed["message"], message)
                directory = self.root / ".updates" / "downloads"
                for name in (ARCHIVE, ARCHIVE + ".json", ARCHIVE + ".part"):
                    self.assertFalse((directory / name).exists(), name)

    def test_redirect_rules(self):
        allowed = app_update._redirect_allowed
        for url in ("https://github.com/a", "https://release-assets.githubusercontent.com/a"):
            self.assertTrue(allowed(url), url)
        for url in ("http://github.com/a", "https://other.example/a", "https://github.com.other.example/a",
                    "https://githubusercontent.com/a", "https://github.com@other.example/a"):
            self.assertFalse(allowed(url), url)
        base = "http://127.0.0.1:43210/releases"
        self.assertTrue(allowed("http://127.0.0.1:43211/asset", base))
        self.assertTrue(allowed("https://127.0.0.1/asset", base))
        self.assertFalse(allowed("http://localhost/asset", base))
        self.assertFalse(allowed("https://github.com/a", base))
        self.assertFalse(allowed("http://example.invalid/a", "http://example.invalid/releases"))

    def test_proxies_are_used_except_for_local_test_overrides(self):
        proxies = {"https": "http://proxy.example.invalid:8080"}
        with mock.patch.object(app_update.urllib.request, "getproxies", return_value=proxies):
            self.assertEqual(app_update._proxy_handler(None).proxies, proxies)
            self.assertEqual(app_update._proxy_handler("https://example.invalid/releases").proxies, proxies)
            self.assertEqual(app_update._proxy_handler("http://127.0.0.1:45000/releases").proxies, {})
            self.assertEqual(app_update._proxy_handler("http://localhost:45000/releases").proxies, {})

    def test_cancel_stops_download_and_removes_part(self):
        self.release.set_package(package({"format": 1, "version": VERSION, "platform": PLATFORM}), pause=True)
        self.act("download")
        self.assertTrue(self.release.started.wait(5))
        self.wait_for(lambda row: row["received"] > 0, "part of the archive")
        part = self.root / ".updates" / "downloads" / (ARCHIVE + ".part")
        self.assertTrue(part.exists())
        self.assertEqual(self.act("cancel")["phase"], "idle")
        self.assertFalse(part.exists())
        self.release.release.set()

    def test_a_failed_job_finishes_removing_its_part_before_another_can_start(self):
        data = package({"format": 1, "version": VERSION, "platform": PLATFORM})
        self.release.set_package(data, checksum="0" * 64)
        deleting, proceed = threading.Event(), threading.Event()
        self.addCleanup(proceed.set)
        unlink = Path.unlink

        def delayed(path, *args, **kwargs):
            if path.name == ARCHIVE + ".part" and path.exists() and threading.current_thread().name == "qorqbot-update-download":
                deleting.set()
                if not proceed.wait(5):
                    raise AssertionError("Removal was not released")
            return unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", delayed):
            self.act("download")
            self.assertTrue(deleting.wait(5))
            self.assertEqual(self.view()["phase"], "verifying")
            self.assert_validation("download")
            proceed.set()
            self.finish("failed")
        self.release.set_package(data)
        self.act("download")
        self.finish("ready")

    def test_disk_checks_before_archive_and_before_reading_body(self):
        data = package({"format": 1, "version": VERSION, "platform": PLATFORM})
        self.release.set_package(data)
        with mock.patch.object(app_update.shutil, "disk_usage", return_value=SimpleNamespace(free=1024)):
            self.act("download")
            result = self.finish("failed")
        self.assertEqual(result["message"], "There is not enough free disk space for this update. It needs about 2 GB free.")
        self.assertIn(f"/v{VERSION}/SHA256SUMS", self.release.requests)
        self.assertNotIn(f"/v{VERSION}/{ARCHIVE}", self.release.requests)
        self.release.requests.clear()
        self.release.set_package(data, length=1024 ** 3)
        with mock.patch.object(app_update.shutil, "disk_usage", return_value=SimpleNamespace(free=3 * 1024 ** 3)):
            self.act("download")
            result = self.finish("failed")
        self.assertEqual(result["message"], "There is not enough free disk space for this update. It needs about 6 GB free.")
        self.assertIn(f"/v{VERSION}/{ARCHIVE}", self.release.requests)
        directory = self.root / ".updates" / "downloads"
        self.assertFalse((directory / (ARCHIVE + ".part")).exists())
        self.assertFalse((directory / ARCHIVE).exists())

    def test_network_and_missing_size_fail_without_files(self):
        data = package({"format": 1, "version": VERSION, "platform": PLATFORM})
        self.release.set_package(data, length=None)
        self.act("download")
        self.assertEqual(self.finish("failed")["message"], "The download size could not be checked.")
        self.release.set_package(data)
        self.release.routes[f"/v{VERSION}/SHA256SUMS"] = {"status": 500, "body": b""}
        self.act("download")
        self.assertEqual(self.finish("failed")["message"], app_update._NETWORK_ERROR)
        self.assertFalse((self.root / ".updates" / "downloads" / (ARCHIVE + ".part")).exists())

    def test_restart_writes_exact_request_and_asks_once(self):
        path, digest = self.ready_file()
        progress = self.root / ".run" / "update-progress.json"
        progress.write_text(json.dumps({"format": 1, "from": "1.6.0", "version": "1.7.0", "state": "done",
                                       "message": None, "started_at": "2026-12-03T10:00:00Z",
                                       "finished_at": "2026-12-03T10:04:00Z",
                                       "steps": [{"id": step, "state": "done"} for step in STEPS]}))
        self.assertEqual(self.view()["last"]["version"], "1.7.0")
        with mock.patch("qorqut.service.restart.request_restart", return_value=True) as restart:
            result = self.act("restart")
        self.assertEqual(result["phase"], "restarting")
        self.assertIsNone(result["last"])
        self.assertFalse(progress.exists())
        restart.assert_called_once_with("app update")
        request = self.root / ".run" / "update-request.json"
        self.assertEqual(json.loads(request.read_text()), {"format": 1, "version": VERSION, "archive": str(path.resolve()),
                                                          "sha256": digest, "port": 24000})
        self.assertEqual(stat.S_IMODE(request.stat().st_mode), 0o600)

    def test_restart_refuses_when_previous_result_cannot_be_removed(self):
        path, _ = self.ready_file()
        progress = self.root / ".run" / "update-progress.json"
        progress.write_text("{}")
        unlink = Path.unlink

        def refuse(path_to_remove, *args, **kwargs):
            if path_to_remove == progress:
                raise OSError("Cannot remove result")
            return unlink(path_to_remove, *args, **kwargs)

        with mock.patch.object(Path, "unlink", refuse), mock.patch("qorqut.service.restart.request_restart") as restart:
            self.assert_validation("restart", "Qorqbot cannot restart itself here.")
        restart.assert_not_called()
        self.assertTrue(path.exists())
        self.assertTrue(progress.exists())
        self.assertFalse((self.root / ".run" / "update-request.json").exists())
        self.assertEqual(self.view()["phase"], "ready")

    def test_restart_refused_in_other_phases_and_if_server_cannot_restart(self):
        request = self.root / ".run" / "update-request.json"
        for phase in ("idle", "failed", "downloading", "verifying", "restarting"):
            with self.subTest(phase=phase):
                app_update._job = {"root": self.root, "phase": phase, "progress": 0, "received": 0, "size": 1,
                                   "message": "Failed."}
                with mock.patch("qorqut.service.restart.request_restart") as restart:
                    self.assert_validation("restart")
                restart.assert_not_called()
                self.assertFalse(request.exists())
        app_update._job = None
        self.ready_file()
        with mock.patch("qorqut.service.restart.request_restart", return_value=False) as restart:
            self.assert_validation("restart", "Qorqbot cannot restart itself here.")
        restart.assert_called_once_with("app update")
        self.assertFalse(request.exists())
        self.assertEqual(self.view()["phase"], "ready")

    def test_restart_checks_port_before_hash_and_preserves_ready_on_bad_port(self):
        path, _ = self.ready_file()
        path.write_bytes(b"damaged")
        port_file = self.root / ".run" / "port"
        for value in (None, "not a number", "1023", "65536"):
            with self.subTest(value=value):
                if value is None:
                    port_file.unlink(missing_ok=True)
                else:
                    port_file.write_text(value)
                with mock.patch("qorqut.service.restart.request_restart") as restart:
                    self.assert_validation("restart", "Qorqbot cannot restart itself here.")
                restart.assert_not_called()
                self.assertTrue(path.exists())
                self.assertEqual(self.view()["phase"], "ready")
                self.assertFalse((self.root / ".run" / "update-request.json").exists())

    def test_restart_removes_damaged_download_and_allows_retry(self):
        path, _ = self.ready_file()
        path.write_bytes(b"damaged")
        message = "The downloaded update is damaged. Download it again."
        with mock.patch("qorqut.service.restart.request_restart") as restart:
            self.assert_validation("restart", message)
        restart.assert_not_called()
        self.assertFalse(path.exists())
        self.assertFalse(path.with_name(path.name + ".json").exists())
        self.assertFalse((self.root / ".run" / "update-request.json").exists())
        self.assertEqual((self.view()["phase"], self.view()["message"]), ("failed", message))
        self.release.set_package(package({"format": 1, "version": VERSION, "platform": PLATFORM}))
        self.act("download")
        self.finish("ready")

    def test_last_result_validation_and_dismiss(self):
        progress = self.root / ".run" / "update-progress.json"
        for state in ("done", "failed"):
            steps = [{"id": step, "state": "done"} for step in STEPS]
            record = {"format": 1, "from": "1.7.0", "version": VERSION, "state": state,
                      "message": None if state == "done" else "The update failed.",
                      "started_at": "2026-12-03T10:00:00Z", "finished_at": "2026-12-03T10:04:00Z", "steps": steps}
            progress.write_text(json.dumps(record))
            self.assertEqual(self.view()["last"], {"version": VERSION, "from": "1.7.0", "ok": state == "done",
                                                   "message": record["message"], "at": record["finished_at"], "steps": steps})
            self.assertIsNone(self.act("dismiss")["last"])
            self.assertFalse(progress.exists())
        for broken in ("{", json.dumps({"format": 1}), json.dumps({**record, "steps": []})):
            progress.write_text(broken)
            self.assertIsNone(self.view()["last"])

    def test_cleanup_removes_old_archives_and_parts_only_inside_downloads(self):
        directory = self.root / ".updates" / "downloads"
        directory.mkdir(mode=0o700, parents=True)
        directory.parent.chmod(0o700)
        old = directory / f"qorqbot-1.6.0-{PLATFORM}.tar.gz"
        old_meta = old.with_name(old.name + ".json")
        newer = directory / f"qorqbot-1.9.0-{PLATFORM}.tar.gz"
        part = directory / "unfinished.part"
        outside = self.root / "unfinished.part"
        for path in (old, old_meta, newer, part, outside):
            path.write_text("keep or remove")
        self.view()
        self.assertFalse(old.exists())
        self.assertFalse(old_meta.exists())
        self.assertFalse(part.exists())
        self.assertTrue(newer.exists())
        self.assertEqual(outside.read_text(), "keep or remove")

    @unittest.skipUnless(SERVICE, "Starlette is not installed")
    def test_owner_http_route(self):
        from qorqut.transport.http import HTTPAPI
        owner = "owner-principal"
        principal = {"kind": "human", "id": owner}

        @contextmanager
        def read():
            repo = SimpleNamespace(get=lambda name: {"owner_principal_id": owner})
            yield SimpleNamespace(repository=lambda name, **options: repo)

        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = SimpleNamespace(database=SimpleNamespace(read=read), require_authority=lambda: None,
                                      paths=SimpleNamespace(runtime=self.runtime))
        api.authentication = SimpleNamespace(installation_owner=lambda: (SimpleNamespace(id=owner, display_name="Owner"),))
        api.origins = SimpleNamespace(validate=lambda request, mutation=False: None)
        api.statuses, api.owner_routes = {}, {}
        api.route_counters = SimpleNamespace(record=lambda *args, **options: None)
        api.context = lambda actor, slug=None, owner=False: (SimpleNamespace(principal_kind=principal["kind"],
                                                                            principal_id=principal["id"]), None)

        async def handler(request):
            return await api(request)

        with mock.patch.dict(os.environ, self.env, clear=True), TestClient(
                Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])])) as client:
            get = client.get("/api/root/app-update")
            self.assertEqual((get.status_code, get.json()["data"]["phase"]), (200, "idle"))
            self.assertEqual(get.headers["cache-control"], "private, no-store")
            post = client.post("/api/root/app-update", json={"action": "dismiss"})
            self.assertEqual((post.status_code, post.json()["data"]["phase"]), (200, "idle"))
            self.assertEqual(post.headers["cache-control"], "private, no-store")
            for response in (client.get("/api/root/app-update", headers={"Authorization": "x"}),
                             client.post("/api/root/app-update", json={"action": "dismiss"}, headers={"Authorization": "x"})):
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "forbidden"))
            for body in ({"action": "unknown"}, {"action": "dismiss", "extra": True}, {"action": []}, {}):
                response = client.post("/api/root/app-update", json=body)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "validation_error"))
            principal.update(kind="agent")
            self.assertEqual(client.get("/api/root/app-update").status_code, 403)
            principal.update(kind="human", id="other")
            self.assertEqual(client.get("/api/root/app-update").status_code, 403)


    def test_check_now_asks_for_the_release_and_says_when_it_was_checked(self):
        account._release_cache.clear()
        self.assertEqual(self.view()["checked"], {"at": None, "failed": False})
        with mock.patch.object(account, "_call", return_value={"version": VERSION}):
            checked = self.act("check")
        self.assertEqual(checked["available"]["version"], VERSION)
        self.assertIsInstance(checked["checked"]["at"], float)
        self.assertFalse(checked["checked"]["failed"])


if __name__ == "__main__":
    unittest.main()
