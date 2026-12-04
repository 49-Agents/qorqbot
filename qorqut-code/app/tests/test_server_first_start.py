"""The server starts from a copy of this checkout and answers over a real socket.

This test prepares an installation the way a first start does — exporting the repository,
initialising an instance from that export, and building the runtime from it — and then serves
it on ``127.0.0.1`` with uvicorn, exactly as ``qorqut service`` does. Nothing here replaces an
installed product: step 6 owns the check that an installed layout starts, and this one starts
from an export copy so it can run on every platform the suite runs on.

What it proves, in order:

* the dashboard answers on the port it was given;
* ``GET /api/root/agents`` answers as the owner and names both default agents;
* a request carrying a foreign ``Origin`` is refused;
* an agent's folder can be prepared while the service runs, and the preparation writes the
  client's own ``.mcp.json``;
* the tools bridge started from that file's command answers ``initialize`` and ``tools/list``
  over its pipes.

The whole run is bounded and its temporary folder is removed afterwards.
"""
from __future__ import annotations

import json
import queue
import shutil
import socket
import subprocess
import tempfile
import threading
import traceback
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import uvicorn

from qorqut.agentic.installation import initialize_installation, prepare_installation
from qorqut.bootstrap.preparation import MINIMUM_CLAUDE_VERSION
from qorqut.bootstrap.initialize import COMPONENT_SOURCES, seed_instance
from qorqut.extensions import NO_EXTENSIONS
from qorqut.instance_paths import InstancePaths
from qorqut.service.main import assemble
from qorqut.source_snapshot import validate_export
from qorqut.transport.auth import AuthenticatedPrincipal

REPOSITORY = Path(__file__).resolve().parents[3]
EXPORTOR = REPOSITORY / "qorqut-code" / "tools" / "export-unified.py"
AGENT = "ordubashy"


def export_checkout(destination: Path) -> str:
    """Write a copy of this checkout at ``destination``; return the commit it was made from."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("qorqut_export_unified", EXPORTOR)
    exporter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(exporter)
    commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"],
                            check=True, capture_output=True, text=True).stdout.strip()
    exporter.export(REPOSITORY, commit, destination)
    return commit


def install(destination: Path, export: Path) -> tuple[InstancePaths, dict]:
    """Initialise an instance from the export there, and seed its default agents."""
    manifest, _ = validate_export(export)
    sources = {item["name"]: item["destination"] for item in manifest["components"]}
    components = {name: (export / sources[source] / part).resolve()
                  for name, (source, part) in COMPONENT_SOURCES.items()}
    paths = InstancePaths(destination, components)
    initialize_installation(paths, prepare_installation(export, ()))
    return paths, seed_instance(paths, export, NO_EXTENSIONS, "Owner")


class Readable:
    """One bridge process the test talks to: a newline-delimited JSON-RPC conversation."""

    def __init__(self, command, args):
        self.process = subprocess.Popen([str(command), *[str(argument) for argument in args]],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL)
        self.lines = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line)

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def receive(self, timeout, what):
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError(f"The tools bridge did not answer {what}") from None
        return json.loads(line)

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        self.process.terminate()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=30)
        self.process.stdout.close()


class ServerFirstStartTest(unittest.TestCase):
    """One first start, on a real socket, from a copy of the checkout."""

    timeout = 600

    def setUp(self):
        # Resolved: a temporary folder under /var is a link to /private/var on Mac, and the export
        # check rightly refuses a linked component.
        self.workspace = Path(tempfile.mkdtemp(prefix="qorqut-first-start-")).resolve()
        self.addCleanup(lambda: shutil.rmtree(self.workspace, ignore_errors=True))

    def free_port(self) -> int:
        probe = socket.socket()
        try:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]
        finally:
            probe.close()

    def get(self, port, path, headers=None):
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def test_a_first_start_answers_the_dashboard_the_owner_and_one_agent_tools(self):
        export = self.workspace / "export"
        export_checkout(export)
        paths, seeded = install(self.workspace / "instance", export)
        self.assertEqual(sorted(seeded["agents"]), ["learning-applier", AGENT])

        port = self.free_port()
        origin = f"http://127.0.0.1:{port}"
        app = assemble(export, paths=paths, origins=[origin], endpoint=origin)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                               proxy_headers=False, server_header=False,
                                               access_log=False))
        serving = threading.Thread(target=server.run, daemon=True)
        serving.start()
        try:
            deadline = time.monotonic() + 60
            while not server.started:
                self.assertLess(time.monotonic(), deadline, "The server did not start on its port")
                time.sleep(0.05)
            self.assert_server_available(app, port)
            self.assert_agent_tools_available(app, export)
        finally:
            server.should_exit = True
            serving.join(60)
            self.assertFalse(serving.is_alive(), "The server did not stop when it was asked to")

    def assert_server_available(self, app, port):
        status, body = self.get(port, "/")
        self.assertEqual(status, 200, "The dashboard did not answer")
        self.assertTrue(body.lstrip().startswith(b"<!doctype html"), "The root did not serve the dashboard")

        status, body = self.get(port, "/api/root/agents")
        self.assertEqual(status, 200, f"The owner's agent list did not answer: {body[:200]!r}")
        agents = {agent["name"]: agent for agent in json.loads(body)["data"]["agents"]}
        self.assertIn("coordinate_projects", agents[AGENT]["scope"]["global_capabilities"])
        self.assertNotIn("coordinate_projects", agents["learning-applier"]["scope"]["global_capabilities"])

        status, body = self.get(port, "/api/root/agents", {"Origin": "http://refused.invalid"})
        self.assertEqual(status, 403, f"A foreign origin was not refused: {status} {body[:200]!r}")

    def assert_agent_tools_available(self, app, export):
        runtime = app.state.runtime
        prepared = {}

        def prepare():
            try:
                with runtime.database.read() as uow:
                    actor = app.state.authentication.installation_owner(connection=uow.connection)[0]
                context, _ = app.state.http_api.context(AuthenticatedPrincipal(actor))
                profile, _ = runtime.managed_launch.agent(context, AGENT)
                # A runner has no Claude or Codex installed; name the version a service's own
                # `--claude-version` would name, built from the baseline this build supports.
                runtime.managed_launch.prepare(profile.agent_id, versions={
                    "claude-code": ".".join(map(str, MINIMUM_CLAUDE_VERSION))})
                prepared["ok"] = True
            except BaseException:                           # reported, never swallowed
                prepared["error"] = traceback.format_exc()

        worker = threading.Thread(target=prepare, daemon=True)
        worker.start()
        worker.join(300)
        self.assertFalse(worker.is_alive(), "Preparing the agent's folder did not finish")
        if "error" in prepared:
            raise AssertionError(f"Preparing the agent's folder failed: {prepared['error']}")

        candidates = sorted([*export.rglob(".mcp.json"), *self.workspace.rglob(".mcp.json")])
        self.assertTrue(candidates, "Preparing the agent wrote no .mcp.json for its client")
        entries = [json.loads(path.read_text()).get("mcpServers", {}).get("qorqut")
                   for path in candidates]
        entries = [entry for entry in entries if isinstance(entry, dict)]
        self.assertTrue(entries, "No prepared .mcp.json names the qorqut bridge")
        entry = entries[0]
        self.assertEqual(entry["type"], "stdio")

        bridge = Readable(entry["command"], entry["args"])
        try:
            bridge.send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                         "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                    "clientInfo": {"name": "qorqut-first-start", "version": "1"}}})
            answer = bridge.receive(300, "initialize")
            self.assertIn("result", answer, f"The tools bridge refused initialize: {answer!r}")
            bridge.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            bridge.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            answer = bridge.receive(300, "tools/list")
            self.assertIn("tools", answer.get("result", {}), f"The tools bridge listed no tools: {answer!r}")
            self.assertTrue(answer["result"]["tools"], "The tools bridge listed an empty set of tools")
        finally:
            bridge.close()


if __name__ == "__main__":
    unittest.main()
