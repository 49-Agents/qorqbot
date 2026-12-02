"""Which client and model file into shared Context (``shared_context/filing_client.py``) and the owner-only route
``GET/POST /api/root/context-filing`` (``shared_context/filing_settings.py``).

Automatic is the default and follows the client Ordubashy uses; the owner may choose Claude Code or Codex and a model, with
``claude-sonnet-5-5`` and ``gpt-6.1-terra`` as the defaults. The choice is read again at every filing attempt. Nothing here
starts a CLI: the runner returned for an attempt is inspected, not run. The route runs through the real ``HTTPAPI`` dispatch
with a stub runtime; without the service extras it is skipped.
"""
import isolated_cli_environment  # noqa: F401  before any Qorqbot import

from contextlib import contextmanager
import json
import stat
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_context.claude_runner import ClaudeRunner
from qorqut_context.runner import AppServerRunner, RunnerConfig, RunnerError

from qorqut.managed_runtime import options
from qorqut.shared_context import filing_client, filing_settings

try:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    SERVICE = True
except ImportError:  # the service extras are not installed
    SERVICE = False

import test_managed_manager as base

OWNER = "owner-principal"


def ready_of(**values):
    return lambda client: bool(values.get(client))


class SettingsFile(base.Fixture):
    def test_no_file_is_automatic_with_the_default_model(self):
        self.assertEqual(filing_client.read(self.paths), filing_client.Choice())
        self.assertEqual(filing_client.read(None), filing_client.Choice())
        self.assertFalse(filing_client.settings_file(self.paths).exists(), "reading creates nothing")

    def test_a_write_is_private_and_read_back_and_an_empty_value_clears(self):
        written = filing_client.write(self.paths, client="codex", model="gpt-6-astra")
        self.assertEqual(written, filing_client.Choice("codex", "gpt-6-astra"))
        path = self.paths.runtime / "context-filing.json"
        self.assertEqual(path, filing_client.settings_file(self.paths))
        self.assertEqual(json.loads(path.read_text()), {"schema_version": 1, "client": "codex", "model": "gpt-6-astra"})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(filing_client.write(self.paths, model=""), filing_client.Choice("codex", None))
        self.assertEqual(filing_client.write(self.paths, client=None), filing_client.Choice())

    def test_invalid_values_and_unknown_fields_are_refused_and_nothing_is_written(self):
        for changes in ({"client": "gemini"}, {"model": "-x"}, {"model": "has space"}, {"effort": "max"}, {"client": 3}):
            with self.assertRaises(options.OptionsError):
                filing_client.write(self.paths, **changes)
        self.assertFalse(filing_client.settings_file(self.paths).exists())

    def test_a_foreign_or_damaged_file_reads_as_automatic(self):
        path = filing_client.settings_file(self.paths)
        path.write_text(json.dumps({"schema_version": 9, "client": "codex"}))
        path.chmod(0o600)
        self.assertEqual(filing_client.read(self.paths), filing_client.Choice())
        path.write_text(json.dumps({"schema_version": 1, "client": "gemini", "model": "gpt-6-luna"}))
        self.assertEqual(filing_client.read(self.paths), filing_client.Choice(None, "gpt-6-luna"))


class Choosing(unittest.TestCase):
    def test_the_owners_choice_wins_even_when_it_is_not_ready(self):
        self.assertEqual(filing_client.choose("codex", "claude", ready_of(claude=True)), "codex")

    def test_automatic_follows_ordubashys_client_and_falls_back_to_the_ready_one(self):
        both = ready_of(claude=True, codex=True)
        self.assertEqual(filing_client.choose(None, "codex", both), "codex")
        self.assertEqual(filing_client.choose(None, "claude", both), "claude")
        self.assertEqual(filing_client.choose(None, "claude", ready_of(codex=True)), "codex")
        self.assertEqual(filing_client.choose(None, None, ready_of(codex=True)), "codex")
        self.assertEqual(filing_client.choose(None, None, both), "claude")

    def test_with_nothing_ready_automatic_names_ordubashys_client_so_the_attempt_says_what_is_missing(self):
        self.assertEqual(filing_client.choose(None, "codex", ready_of()), "codex")
        self.assertEqual(filing_client.choose(None, None, ready_of()), "claude")

        def broken(client):
            raise OSError("status unreadable")
        self.assertEqual(filing_client.choose(None, "codex", broken), "codex")

    def test_the_default_models_are_sonnet_5_5_and_gpt_6_1_terra(self):
        self.assertEqual(filing_client.DEFAULT_MODELS, {"claude": "claude-sonnet-5-5", "codex": "gpt-6.1-terra"})
        self.assertEqual(filing_client.model_for("claude", None), ("claude-sonnet-5-5", True))
        self.assertEqual(filing_client.model_for("codex", None), ("gpt-6.1-terra", True))
        self.assertEqual(filing_client.model_for("claude", "claude-opus-5-5"), ("claude-opus-5-5", False))
        self.assertEqual(filing_client.model_for("claude", "gpt-6-luna"), ("claude-sonnet-5-5", True), "the other family is not used")
        self.assertEqual(filing_client.model_for("codex", "sonnet"), ("gpt-6.1-terra", True))


class Attempts(base.Fixture):
    def runner(self, coordinator="claude", **ready):
        self.ready = dict(ready)
        self.located = {"claude": "/opt/qorqbot/claude-current/claude", "codex": "/opt/qorqbot/codex-current/bin/codex"}
        return filing_client.FollowingRunner(
            self.paths, RunnerConfig(effort="max", propagation_timeout=600),
            coordinator=lambda ready: coordinator,
            ready_function=lambda: (lambda client: bool(self.ready.get(client))),
            locate=lambda client: self.located.get(client),
            launch=lambda client, path: {"env": {"DISABLE_UPDATES": "1"}, "args": []} if client == "claude"
            else {"env": {}, "args": ["-c", "check_for_update_on_startup=false"]},
            environment=lambda: {"HOME": "/Users/owner", "CLAUDE_CONFIG_DIR": "/q/instance/home/claude", "PATH": "/q/bin:/usr/bin"})

    def test_automatic_files_with_ordubashys_client_on_its_default_model_keeping_the_effort_and_limits(self):
        runner = self.runner("claude", claude=True, codex=True)
        chosen = runner.for_attempt()
        self.assertIsInstance(chosen, ClaudeRunner)
        self.assertEqual((chosen.config.executable, chosen.config.model, chosen.config.effort, chosen.config.propagation_timeout),
                         ("/opt/qorqbot/claude-current/claude", "claude-sonnet-5-5", "max", 600))
        self.assertEqual(chosen.environment, {"HOME": "/Users/owner", "CLAUDE_CONFIG_DIR": "/q/instance/home/claude",
                                              "PATH": "/q/bin:/usr/bin", "DISABLE_UPDATES": "1"})
        self.assertEqual(self.runner("codex", claude=True, codex=True).for_attempt().config.model, "gpt-6.1-terra")

    def test_codex_runs_on_the_app_server_with_its_own_copys_arguments(self):
        chosen = self.runner("codex", codex=True).for_attempt()
        self.assertIsInstance(chosen, AppServerRunner)
        self.assertEqual((chosen.config.executable, chosen.config.model), ("/opt/qorqbot/codex-current/bin/codex", "gpt-6.1-terra"))
        self.assertEqual(chosen.arguments, ("-c", "check_for_update_on_startup=false"))

    def test_a_claude_only_installation_files_with_claude_when_ordubashy_was_set_to_codex(self):
        chosen = self.runner("codex", claude=True).for_attempt()
        self.assertIsInstance(chosen, ClaudeRunner)
        self.assertEqual(chosen.config.model, "claude-sonnet-5-5")

    def test_the_owners_choice_and_model_apply_from_the_next_attempt(self):
        runner = self.runner("claude", claude=True, codex=True)
        self.assertIsInstance(runner.for_attempt(), ClaudeRunner)
        filing_client.write(self.paths, client="codex", model="gpt-6-astra")
        chosen = runner.for_attempt()
        self.assertIsInstance(chosen, AppServerRunner)
        self.assertEqual(chosen.config.model, "gpt-6-astra")

    def test_a_client_that_cannot_run_fails_the_attempt_naming_it_and_where_to_fix_it(self):
        runner = self.runner("codex")
        with self.assertRaisesRegex(RunnerError, r"^Context filing uses Codex, which is not signed in for Qorqbot\. Sign in under "
                                                 r"Settings > Model/Provider"):
            runner.for_attempt()
        self.located.pop("codex")
        with self.assertRaisesRegex(RunnerError, r"^Context filing uses Codex, which is not installed for Qorqbot\. Download it"):
            runner.for_attempt()

    def test_run_without_for_attempt_still_uses_the_choice_of_now(self):
        runner = self.runner("claude", claude=True)
        with mock.patch.object(ClaudeRunner, "run", autospec=True, side_effect=lambda chosen, **kw: chosen.config.model):
            self.assertEqual(runner.run(stage="bootstrap", instructions="", payload={}, directory="."), "claude-sonnet-5-5")


class Coordinator(base.Fixture):
    def database(self, agent_id):
        @contextmanager
        def read():
            yield SimpleNamespace(connection=None)
        self.agent_id = agent_id
        return SimpleNamespace(read=read)

    def test_ordubashys_stored_client_is_what_automatic_follows(self):
        agent = base.AGENT
        options.write(self.paths, agent, client="codex")
        with mock.patch("qorqut.management.identity.configured_ordubashy", return_value=agent), \
                mock.patch("qorqut.native_chat.store.active_profile", return_value={"agent_id": agent, "runtime": "claude-code"}):
            self.assertEqual(filing_client.coordinator_client(self.database(agent), self.paths, ready_of(claude=True)), "codex")
        with mock.patch("qorqut.management.identity.configured_ordubashy", return_value=None):
            self.assertIsNone(filing_client.coordinator_client(self.database(None), self.paths, ready_of(claude=True)))
        with mock.patch("qorqut.management.identity.configured_ordubashy", side_effect=RuntimeError("store unavailable")):
            self.assertIsNone(filing_client.coordinator_client(self.database(None), self.paths, ready_of(claude=True)))


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class Routes(base.Fixture):
    def setUp(self):
        super().setUp()
        from qorqut.transport.http import HTTPAPI
        self.principal, self.kind = OWNER, "human"
        self.ready = {"claude": True, "codex": True}
        self.coordinator = "claude"
        for target, value in ((options, "clients_ready"), (filing_client, "coordinator_client")):
            replacement = (lambda environ=None, run=None: {name: {"ready": value} for name, value in self.ready.items()}) \
                if value == "clients_ready" else (lambda database, paths, ready: self.coordinator)
            patcher = mock.patch.object(target, value, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

        @contextmanager
        def read():
            repository = SimpleNamespace(get=lambda name: {"owner_principal_id": OWNER})
            yield SimpleNamespace(repository=lambda name, **options_: repository)

        self.runtime = SimpleNamespace(database=SimpleNamespace(read=read), require_authority=lambda: None, paths=self.paths)
        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = self.runtime
        api.authentication = SimpleNamespace(installation_owner=lambda: (SimpleNamespace(id=OWNER, display_name="Owner"),))
        api.origins = SimpleNamespace(validate=lambda request, mutation=False: None)
        api.statuses, api.owner_routes = {}, {}
        api.route_counters = SimpleNamespace(record=lambda *args, **options_: None)
        api.context = lambda actor, slug=None, owner=False: (SimpleNamespace(principal_kind=self.kind, principal_id=self.principal), None)

        async def handler(request):
            return await api(request)
        self.client = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])]))
        self.addCleanup(self.client.close)

    def get(self, headers=None):
        return self.client.get("/api/root/context-filing", headers=headers or {})

    def post(self, body, headers=None):
        return self.client.post("/api/root/context-filing", content=body if isinstance(body, str) else json.dumps(body),
                                headers={"Content-Type": "application/json", **(headers or {})})

    def test_the_view_with_nothing_set_is_automatic_on_ordubashys_client(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertEqual(response.json()["data"], {
            "client": None, "model": None, "effective_client": "claude", "effective_model": "claude-sonnet-5-5",
            "model_default": True, "model_fits": True, "coordinator_client": "claude", "automatic_client": "claude",
            "clients": {"claude": {"ready": True}, "codex": {"ready": True}},
            "defaults": {"claude": "claude-sonnet-5-5", "codex": "gpt-6.1-terra"},
            "suggestions": {name: list(values) for name, values in filing_client.SUGGESTIONS.items()}, "fixed": None})
        self.assertFalse(filing_client.settings_file(self.paths).exists(), "a read writes nothing")

    def test_choosing_a_client_and_a_model(self):
        data = self.post({"client": "codex"}).json()["data"]
        self.assertEqual((data["client"], data["effective_client"], data["effective_model"]), ("codex", "codex", "gpt-6.1-terra"))
        data = self.post({"model": "gpt-6-astra"}).json()["data"]
        self.assertEqual((data["model"], data["effective_model"], data["model_default"]), ("gpt-6-astra", "gpt-6-astra", False))
        self.assertEqual(filing_client.read(self.paths), filing_client.Choice("codex", "gpt-6-astra"))

    def test_a_model_of_the_other_client_is_refused_and_a_client_change_clears_a_model_that_no_longer_fits(self):
        self.post({"client": "codex", "model": "gpt-6-astra"})
        refused = self.post({"client": "claude", "model": "gpt-6-luna"})
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (422, "validation_error"))
        self.assertIn("gpt-6-luna is a Codex model, and Context filing uses Claude Code", refused.json()["error"]["message"])
        data = self.post({"client": "claude"}).json()["data"]
        self.assertEqual((data["client"], data["model"], data["effective_model"]), ("claude", None, "claude-sonnet-5-5"))

    def test_bad_bodies_are_refused(self):
        for body in ({"effort": "max"}, {"client": "gemini"}, {"model": "-x"}):
            response = self.post(body)
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "validation_error"), body)
        self.assertEqual(self.post("[]").status_code, 400)
        self.assertFalse(filing_client.settings_file(self.paths).exists())

    def test_only_the_owners_dashboard_may_read_or_change_it(self):
        self.assertEqual(self.get({"Authorization": "Bearer agent"}).status_code, 403)
        self.assertEqual(self.post({"client": "codex"}, {"Authorization": "Bearer agent"}).status_code, 403)
        self.principal = "someone-else"
        self.assertEqual(self.get().status_code, 403)
        self.principal, self.kind = OWNER, "agent"
        self.assertEqual(self.post({"client": "codex"}).status_code, 403)
        self.assertFalse(filing_client.settings_file(self.paths).exists())

    def test_an_explicit_service_configuration_is_named_as_what_decides(self):
        pipeline = SimpleNamespace(runner=AppServerRunner(RunnerConfig()), config=RunnerConfig())
        self.runtime.context_services = SimpleNamespace(composition=SimpleNamespace(pipeline=pipeline))
        self.assertEqual(self.get().json()["data"]["fixed"], {"client": "codex", "model": "gpt-6-astra"})
        following = filing_client.FollowingRunner(self.paths)
        self.runtime.context_services.composition.pipeline = SimpleNamespace(runner=following, config=following.config)
        self.assertIsNone(self.get().json()["data"]["fixed"])


class ViewDirect(base.Fixture):
    def test_change_refuses_a_body_that_is_not_an_object(self):
        runtime = SimpleNamespace(paths=self.paths, database=None)
        with self.assertRaises(Exception):
            filing_settings.change(runtime, ["client"], ready=ready_of(claude=True))


if __name__ == "__main__":
    unittest.main()
