"""Managed session preparation without starting a host or client."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError

from qorqut.native_chat.contracts import (InputResult, NativeChatError, RESULT_DEFERRED, STATE_FAILED, STATE_SUBMITTED,
                                          STATE_UNCERTAIN)
from qorqut.transport import managed_launch
from qorqut.transport.managed_launch import ManagedLaunch

AGENT = "11111111-1111-4111-8111-111111111111"


class Arbiter:
    def __init__(self, result):
        self.result, self.requests = result, []

    def submit(self, request):
        self.requests.append(request)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class Case(unittest.TestCase):
    def setUp(self):
        self.row = {"agent_id": AGENT, "status": "active"}
        self.arbiter = Arbiter(InputResult(state=STATE_SUBMITTED, evidence={"transport": "managed"}))

        @contextmanager
        def read():
            yield SimpleNamespace(connection=SimpleNamespace(execute=lambda *a: SimpleNamespace(fetchone=lambda: self.row)))
        self.runtime = SimpleNamespace(database=SimpleNamespace(read=read), native_chat=SimpleNamespace(arbiter=self.arbiter),
                                       paths=SimpleNamespace(runtime="/r"), application=SimpleNamespace(writer_admission=None),
                                       resolver=SimpleNamespace(profile=lambda principal, connection=None: (SimpleNamespace(agent_id=AGENT), {})))
        self.launch = ManagedLaunch(self.runtime, service_url="http://x/mcp")
        patch = mock.patch.object(managed_launch, "active_global", lambda connection, agent: {"role": {"id": "x"}})
        patch.start()
        self.addCleanup(patch.stop)


class PreparationTests(Case):
    def test_versions_are_probed_once_per_service_even_for_concurrent_starts(self):
        provider = mock.Mock(return_value={"claude-code": "2.1.0", "codex": "codex-cli 1.0.0"})
        seen = []
        launch = ManagedLaunch(self.runtime, service_url="u", version_provider=provider,
                               preparation=lambda resolver, principal, **kw: seen.append(kw["versions"]))
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(launch.prepare, [AGENT] * 8))
        provider.assert_called_once_with()
        self.assertEqual(seen, [{"claude-code": "2.1.0", "codex": "codex-cli 1.0.0"}] * 8)
        seen[0]["claude-code"] = "changed"
        launch.prepare(AGENT)
        self.assertEqual(seen[-1]["claude-code"], "2.1.0")

    def test_explicit_versions_do_not_replace_the_service_cache(self):
        provider = mock.Mock(return_value={"claude-code": "installed"})
        seen = []
        launch = ManagedLaunch(self.runtime, service_url="u", version_provider=provider,
                               preparation=lambda resolver, principal, **kw: seen.append(kw["versions"]))
        launch.prepare(AGENT, {"claude-code": "explicit"})
        launch.prepare(AGENT)
        self.assertEqual(seen, [{"claude-code": "explicit"}, {"claude-code": "installed"}])
        provider.assert_called_once_with()

    def test_prepare_managed_prepares_the_agent_and_returns_its_workspace_and_environment(self):
        calls = []
        self.launch.preparation = lambda resolver, principal, **kw: calls.append((principal.id, kw)) or {"ok": True}
        self.launch.version_provider = lambda: "2.1.0"
        self.launch.agent_environment = lambda project, profile: {"TOKEN": "t"}
        with mock.patch.object(managed_launch, "agent_workspace", lambda paths, agent_id: "/w/" + agent_id), \
                mock.patch.object(managed_launch.agent_cli_launch, "session_environment", lambda env: {**env, "PATH": "/ours"}):
            result = self.launch.prepare_managed(AGENT)
        self.assertEqual(result, {"workspace": "/w/" + AGENT, "env": {"TOKEN": "t", "PATH": "/ours"}})
        self.assertEqual(calls, [(AGENT, {"endpoint": "http://x/mcp", "versions": {"claude-code": "2.1.0"}, "capture_transcripts": True})])

    def test_an_agent_that_is_not_an_active_global_is_not_prepared(self):
        self.row = None
        self.launch.preparation = lambda *a, **k: self.fail("prepared")
        with self.assertRaises(DomainError) as refused:
            self.launch.prepare_managed(AGENT)
        self.assertEqual(refused.exception.code, "not_found")

    def test_the_capture_selection_must_be_a_boolean(self):
        with self.assertRaises(ValueError):
            ManagedLaunch(self.runtime, service_url="u", capture_transcripts="yes")


if __name__ == "__main__":
    unittest.main()
