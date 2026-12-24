"""The OpenRouter folder as Qorqbot loads it: found as a built-in extension and passing the checker, set up by a pasted key or
a sign-in on the real registry, its one owner route through the real owner dispatch, the key and model of an installation
made before the contract carried over and started, and the agents' tool list. Nothing is contacted: the client is a stand-in."""
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace as NS
import unittest
from urllib.parse import parse_qs, urlsplit

import no_real_clients  # noqa: F401 - before every product import
from qorqut import extension_connections, extension_contract as contract, extension_registry as registry
from qorqut.agentic.installation import IDENTITY
from qorqut.agents.resolver import contract_tools_in_effect
from qorqut.bootstrap.openrouter_carry_over import OPENROUTER_FACTORY, carry_over
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import ExtensionSetups
from qorqut.extensions import NO_EXTENSIONS
from qorqut_agentic import AgenticLayer
from qorqut_operations.contracts import DomainError

from private_thread_runtime import build_runtime
from test_extension_registry import Case
from test_openrouter_extension import CODE, FOLDER, KEY, MODEL, OTHER_KEY, FakeClient

ORIGIN = "https://dashboard.example.test:1096"
ROUTE = "/api/root/extensions/openrouter/transcribe"
CARD = "/api/root/connections/openrouter"
CALENDAR = {"factory": "qorqut_google_calendar.extension:create", "config": {}}


def folder_first(case, code):
    """What a runtime prepared now looks like to a start: no OpenRouter wheel stands in for the folder's code, so ``code``
    is where ``qorqut_openrouter`` comes from. (The interpreter a test runs in may still hold a wheel of an older release,
    which a start puts before a folder's code; ``code`` is put first here, and the path and the modules are put back after.)
    The repository's own folder, which another test module imported from, is taken off the path meanwhile."""
    path, modules = list(sys.path), {name: module for name, module in sys.modules.items()
                                     if name.split(".")[0] == "qorqut_openrouter"}
    for name in modules:
        del sys.modules[name]
    sys.path[:] = [str(code), *(entry for entry in sys.path if entry != str(FOLDER / "code"))]

    def restore():
        sys.path[:] = path
        for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_openrouter"]:
            del sys.modules[name]
        sys.modules.update(modules)
    case.addCleanup(restore)
    importlib.invalidate_caches()


class Folder(Case):
    def test_the_folder_passes_the_checker_with_its_code_loaded(self):
        # A copy: the repository's own folder may hold compiled files from another test that loaded it in this process.
        copy = self.root / "copied" / "openrouter"
        shutil.copytree(FOLDER, copy, ignore=shutil.ignore_patterns("__pycache__"))
        folder_first(self, copy / "code")
        # The check loads the code in a process of its own, which takes every extension's code/ folder off the path and puts the
        # folder's own after the installed packages. An older release's OpenRouter wheel in this interpreter would win there, so
        # the package is also reachable by a folder that is not a code/ folder, which resolves to the same files.
        shadow = self.root / "shadow"
        shadow.mkdir()
        try:
            (shadow / "qorqut_openrouter").symlink_to(copy / "code" / "qorqut_openrouter", target_is_directory=True)
        except OSError:
            self.skipTest("this system makes no symbolic link here")
        sys.path.insert(0, str(shadow))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = contract.main(["--load", str(copy)])
        lines = [line for line in output.getvalue().splitlines() if line != contract.NAMES_NOT_CHECKED]
        self.assertEqual((status, len(lines)), (0, 1), lines)
        self.assertEqual(contract.check_folder(copy), [])

    def test_the_manifest_says_what_the_handoff_decided(self):
        manifest = contract.load_manifest(FOLDER)
        self.assertEqual((manifest.id, manifest.delivery, manifest.platforms), ("openrouter", "built-in", ("linux", "mac", "windows")))
        self.assertEqual(manifest.requires_qorqbot, contract.load_manifest(FOLDER.parent / "treg").requires_qorqbot)
        self.assertEqual(manifest.factory, "qorqut_openrouter.extension:create")
        self.assertEqual((manifest.setup_kind, manifest.setup_sign_in), ("key", True))
        self.assertEqual([(field.id, field.label, field.secret) for field in manifest.setup_fields],
                         [("key", "OpenRouter key", True)])
        self.assertEqual((manifest.agents_allowed, manifest.agents_on_after_setup), (("ordubashy",), ("ordubashy",)))
        self.assertTrue((FOLDER / "plugin" / manifest.setup_guide).is_file())
        for name in ("README.md", "LICENSE", "code/pyproject.toml", "plugin/skills/openrouter/SKILL.md"):
            self.assertTrue((FOLDER / name).is_file(), name)
        self.assertTrue((FOLDER / "code" / "qorqut_openrouter" / "extension.py").is_file())
        self.assertFalse((FOLDER / "qorqut_openrouter").exists())
        self.assertFalse((FOLDER / "pyproject.toml").exists())

    def test_the_plugin_skill_covers_the_status_tool(self):
        text = (FOLDER / "plugin" / "skills" / "openrouter" / "SKILL.md").read_text()
        front = text.split("---")[1]
        self.assertIn("name: qorqut-plugin-openrouter", front)
        self.assertIn("description:", front)
        self.assertIn("read_for:", front)
        self.assertIn("openrouter_status", front)


class OpenRouterCase(Case):
    """A real store, agentic layer and registry with the real OpenRouter folder as a built-in extension, and the owner's
    dispatch over them. ``start`` is one start of the installation."""

    def setUp(self):
        super().setUp()
        shutil.copytree(FOLDER, self.built_in / "openrouter", ignore=shutil.ignore_patterns("__pycache__"))
        # The folder's own module must be the one the start imports, from the copy placed here.
        folder_first(self, self.built_in / "openrouter" / "code")
        self.instance = self.paths.instance_root
        self.origin, self.client, self.now = ORIGIN, FakeClient(), [1000.0]

    def old_installation(self, key=KEY, settings=None):
        """An installation made before the contract: its key in config/openrouter-key, its entry in the selection."""
        (self.instance / "config").mkdir(parents=True, mode=0o700)
        os.chmod(self.instance, 0o700)
        entry = {"factory": OPENROUTER_FACTORY, "config": {} if settings is None else dict(settings)}
        (self.instance / "config/extensions.json").write_text(json.dumps({"extensions": [CALENDAR, entry]}))
        (self.instance / "config/openrouter-key").write_bytes((key + "\n").encode())
        os.chmod(self.instance / "config/openrouter-key", 0o600)

    def selected_ids(self):
        path = self.instance / "config/extensions.json"
        if not path.is_file():
            return ()
        entries = json.loads(path.read_text())["extensions"]
        return tuple(sorted({"openrouter" for item in entries if item.get("factory") == OPENROUTER_FACTORY}))

    def start(self):
        try:
            from starlette.applications import Starlette
            from starlette.routing import Route
            from starlette.testclient import TestClient
        except ImportError:
            self.skipTest("Starlette is not installed")
        from qorqut.transport.http import HTTPAPI
        self.base = build_runtime(self.root)
        self.addCleanup(self.base.database.close)
        layer = AgenticLayer.initialize(self.root / "agentic", self.root / "agentic-state", git_user=IDENTITY,
                                        attribution_source="host_authenticated")
        found = self.discover(selected=self.selected_ids())
        self.assertEqual([(item.id, item.delivery, item.findings) for item in found], [("openrouter", "built-in", ())])
        found, selection, loaded = registry.load_code(found, NO_EXTENSIONS)
        self.extension = loaded["openrouter"].extension
        self.extension.client, self.extension.clock = self.client, lambda: self.now[0]
        self.found = registry.ExtensionRegistry(found, changes=self.base.database.assembly.change_publisher, code=loaded)
        self.found.sync(self.base.database, layer)
        self.profile = NS(data={"role": {"id": "ordubashy"}, "status": "active"}, scope=NS(kind="ecosystem"))
        runtime = NS(paths=NS(instance_root=self.instance), resolver=NS(profile=lambda principal, connection=None: (self.profile, None)),
                     extension_private=lambda ext_id: PrivateFolder(self.instance, ext_id))
        registry.install_code(runtime, self.found, self.base.application.registry)
        self.setups = ExtensionSetups(self.found, self.found.setup_handler)
        self.setups.kept_new()                  # what the runtime does after it recorded the extensions at start
        self.context = self.base.owner
        api_runtime = NS(database=self.base.database, application=self.base.application, registry=self.base.application.registry,
                         require_authority=lambda: None, selection=selection, extension_registry=self.found,
                         extension_setups=self.setups, policy=NS(context_for=lambda *args, **options: self.context))
        owner = self.base.owner.principal_id
        authentication = NS(installation_owner=lambda: (NS(id=owner, display_name="Owner"),))
        origins = NS(validate=lambda request, mutation=False: None, request_origin=lambda request: self.origin)
        self.api = HTTPAPI(api_runtime, authentication, origins)

        async def handler(request):
            return await self.api(request)
        self.web = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])]))
        self.addCleanup(self.web.close)

    def card(self, body, **headers):
        return self.web.post(CARD, content=json.dumps(body), headers={"Content-Type": "application/json", **headers})

    def record(self, body=b"audio-bytes", content_type="audio/webm", **headers):
        return self.web.post(ROUTE, content=body, headers={"Content-Type": content_type, **headers})

    def status(self):
        return self.found.get("openrouter").status

    def saved(self):
        path = self.instance / "private/extensions/openrouter/setup.json"
        return json.loads(path.read_bytes()) if path.exists() else None


class FreshTest(OpenRouterCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_the_folder_is_found_as_built_in_and_is_not_set_up(self):
        entry = self.found.get("openrouter")
        self.assertEqual((entry.delivery, entry.status, entry.name, entry.refused_findings), ("built-in", "not_set_up", "OpenRouter", ()))
        self.assertEqual(self.found.extension_of("openrouter_status"), "openrouter")
        self.assertEqual(self.found.loaded, frozenset({"openrouter"}))
        # Nothing was read or written for it: no private folder until the owner sets it up.
        self.assertFalse((self.instance / "private/extensions/openrouter").exists())
        self.assertEqual(self.client.checked, [])

    def test_the_card_is_drawn_from_the_manifest_with_both_ways_in(self):
        with self.base.database.read() as uow:
            [card] = extension_connections.items(self.found, uow.connection)
        self.assertEqual((card["id"], card["kind"], card["status"]), ("openrouter", "contract", "not_set_up"))
        self.assertEqual(card["setup"], {"kind": "key", "fields": [{"id": "key", "label": "OpenRouter key", "secret": True}],
                                         "sign_in": True})
        self.assertEqual(self.web.get(CARD).json()["data"]["setup"]["sign_in"], True)

    def test_pasting_a_key_makes_it_ready_and_on_for_ordubashy_only(self):
        answer = self.card({"action": "accept", "values": {"key": KEY}}).json()["data"]
        self.assertEqual(answer["status"], "ready")
        self.assertEqual(self.client.checked, [KEY])
        self.assertEqual(self.saved(), {"key": KEY})
        self.assertTrue(self.found.is_on("openrouter", self.base.coordinator.principal_id))
        self.assertFalse(self.found.is_on("openrouter", self.base.worker.principal_id))
        self.assertNotIn(KEY, json.dumps(answer))

    def test_a_refused_key_is_not_saved_and_the_card_says_so(self):
        self.client.refuse_key = True
        answer = self.card({"action": "accept", "values": {"key": KEY}}).json()["data"]
        self.assertEqual((answer["status"], answer["note"]), ("needs_attention", "OpenRouter did not accept this key"))
        self.assertIsNone(self.saved())

    def test_signing_in_through_the_card_makes_it_ready(self):
        started = self.card({"action": "sign_in"}).json()["data"]
        self.assertEqual(started["status"], "setting_up")
        url = urlsplit(started["open_url"])
        query = parse_qs(url.query)
        self.assertEqual((url.netloc, url.path), ("openrouter.ai", "/auth"))
        self.assertEqual(query["callback_url"], [ORIGIN + "/"])
        self.assertEqual(query["key_label"], ["Qorqbot"])
        self.assertNotIn("open_url", self.web.get(CARD).json()["data"])
        finished = self.card({"action": "sign_in_finish", "values": {"code": CODE}}).json()["data"]
        self.assertEqual(finished["status"], "ready")
        self.assertEqual(self.saved(), {"key": KEY})
        (code, verifier), = self.client.exchanges
        challenge = sys.modules[type(self.extension).__module__].challenge
        self.assertEqual((code, query["code_challenge"]), (CODE, [challenge(verifier)]))

    def test_signing_in_from_a_dashboard_openrouter_cannot_return_to_is_refused_with_the_way_out(self):
        self.origin = "http://192.168.1.20:8090"
        refused = self.card({"action": "sign_in"}).json()["error"]
        self.assertEqual(refused["code"], "operation_unavailable")
        self.assertIn("Paste an OpenRouter key", refused["message"])
        self.assertEqual(self.status(), "not_set_up")

    def test_a_sign_in_left_for_fifteen_minutes_is_refused(self):
        self.card({"action": "sign_in"})
        self.now[0] += 15 * 60 + 1
        refused = self.card({"action": "sign_in_finish", "values": {"code": CODE}}).json()["error"]
        self.assertEqual(refused["message"], "This sign-in has expired. Start it again.")
        self.assertIsNone(self.saved())

    def test_a_sign_in_started_then_a_key_pasted_then_the_old_sign_in_finished_is_refused_and_the_pasted_key_stays(self):
        self.card({"action": "sign_in"})
        self.assertEqual(self.card({"action": "accept", "values": {"key": OTHER_KEY}}).json()["data"]["status"], "ready")
        self.client.issued = KEY
        refused = self.card({"action": "sign_in_finish", "values": {"code": CODE}}).json()["error"]
        self.assertEqual(refused["message"], "This sign-in has expired. Start it again.")
        self.assertEqual(self.saved(), {"key": OTHER_KEY})
        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.client.exchanges, [])                    # the old sign-in's code was never traded

    def test_the_status_tool_is_registered_by_the_start_and_is_ordubashys_alone(self):
        from qorqut_operations.contracts import InvocationOptions, new_id, plain

        def status(context):
            return self.base.application.invoke(context, "openrouter_status", {},
                                                InvocationOptions(idempotency_key=new_id()))
        answer = status(self.base.coordinator)
        self.assertEqual(answer.status, "ok", plain(answer.error) if answer.error else None)
        self.assertEqual(plain(answer.data)["status"], "not_set_up")
        self.assertIn("Sign in", plain(answer.data)["how_to_connect"])
        self.card({"action": "accept", "values": {"key": KEY}})
        data = plain(status(self.base.coordinator).data)
        self.assertEqual((data["status"], data["key"]["remaining_usd"]), ("connected", 7.5))
        self.assertNotIn(KEY, json.dumps(data))
        self.profile.data["role"]["id"] = "global-worker"          # the profile the tool reads for the caller
        refused = status(self.base.worker)
        self.assertEqual((refused.status, plain(refused.error)["code"]), ("error", "forbidden"))

    def test_the_old_key_and_connect_routes_are_gone(self):
        self.card({"action": "accept", "values": {"key": KEY}})
        for name in ("key", "connect"):
            answer = self.web.post(f"/api/root/extensions/openrouter/{name}", content=b"{}",
                                   headers={"Content-Type": "application/json"})
            self.assertEqual(answer.status_code, 404, name)

    def test_switching_ordubashy_off_removes_the_status_tool_from_his_list(self):
        ordubashy, worker = self.base.coordinator.principal_id, self.base.worker.principal_id

        def listed(agent, role):
            profile = NS(agent_id=agent, data={"role": {"id": role}})
            with self.base.database.read() as uow:
                return contract_tools_in_effect(self.found, profile, connection=uow.connection)("openrouter_status")
        self.assertFalse(listed(ordubashy, "ordubashy"))               # not set up: nobody has it
        self.card({"action": "accept", "values": {"key": KEY}})
        self.assertTrue(listed(ordubashy, "ordubashy"))                # on for him as soon as it is ready
        self.assertFalse(listed(worker, "global-worker"))

        def switch(agent, on):
            with self.base.database.transaction() as uow:
                self.found.switch("openrouter", agent, on, uow=uow)
        switch(ordubashy, False)
        self.assertFalse(listed(ordubashy, "ordubashy"))
        self.assertEqual(self.status(), "ready")                       # only his switch changed
        switch(ordubashy, True)
        self.assertTrue(listed(ordubashy, "ordubashy"))
        with self.assertRaises(DomainError) as refused:                # a general worker may not have it
            switch(worker, True)
        self.assertEqual(refused.exception.code, "forbidden")
        self.assertFalse(listed(worker, "global-worker"))


class TranscribeRouteTest(OpenRouterCase):
    def setUp(self):
        super().setUp()
        self.start()

    def become_ready(self):
        self.assertEqual(self.card({"action": "accept", "values": {"key": KEY}}).json()["data"]["status"], "ready")

    def test_the_owner_gets_the_text_and_nothing_is_cached(self):
        self.become_ready()
        answer = self.record(b"hello-audio")
        self.assertEqual((answer.status_code, answer.json()["data"]), (200, {"text": "hello there", "cost_usd": 0.0004}))
        self.assertEqual(answer.headers["cache-control"], "private, no-store")
        sent, = self.client.recordings
        self.assertEqual((sent.key, sent.audio, sent.media_type, sent.model, sent.provider),
                         (KEY, b"hello-audio", "audio/webm", "openai/whisper-large-v3-turbo", "groq"))

    def test_a_request_with_an_authorization_header_is_refused_and_nothing_is_sent(self):
        self.become_ready()
        answer = self.record(Authorization="Bearer anything")
        self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (403, "forbidden"))
        self.assertEqual(self.client.recordings, [])

    def test_a_principal_that_is_not_the_human_installation_owner_is_refused(self):
        self.become_ready()
        for context in (self.base.worker, self.base.coordinator):
            with self.subTest(kind=context.principal_kind, id=context.principal_id):
                self.context = context
                answer = self.record()
                self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (403, "forbidden"))
        self.assertEqual(self.client.recordings, [])

    def test_an_extension_that_is_not_set_up_answers_operation_unavailable_and_nothing_is_sent(self):
        answer = self.record()
        self.assertEqual(answer.status_code, 503)
        self.assertEqual(answer.json()["error"], {"code": "operation_unavailable", "message": "This extension is not set up.",
                                                  "retryable": False})
        self.assertEqual(self.client.recordings, [])
        self.become_ready()
        self.web.post(CARD, content=json.dumps({"action": "disconnect"}), headers={"Content-Type": "application/json"})
        self.assertEqual(self.record().json()["error"]["code"], "operation_unavailable")

    def test_an_unsupported_or_empty_recording_is_refused_before_openrouter(self):
        self.become_ready()
        self.assertEqual(self.record(content_type="video/mp4").json()["error"]["code"], "validation_error")
        self.assertEqual(self.record(b"").json()["error"]["code"], "validation_error")
        self.assertEqual(self.client.recordings, [])

    def test_a_recording_over_twenty_mebibytes_is_refused(self):
        self.become_ready()
        answer = self.record(b"x" * (20 * 1024 * 1024 + 1))
        self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (413, "payload_too_large"))
        self.assertEqual(self.client.recordings, [])

    def test_the_settings_beside_the_key_choose_the_model(self):
        self.become_ready()
        PrivateFolder(self.instance, "openrouter").write(
            "settings.json", json.dumps({"transcription_model": MODEL, "transcription_provider": ""}).encode())
        self.record()
        sent, = self.client.recordings
        self.assertEqual((sent.model, sent.provider), (MODEL, ""))


class UpgradeTest(OpenRouterCase):
    """An installation made before the contract: its key in ``config/openrouter-key`` and its model in the legacy entry."""

    def test_after_carry_over_and_start_it_is_ready_and_transcribes_with_the_old_model_and_nothing_is_re_entered(self):
        self.old_installation(KEY, {"transcription_model": MODEL, "transcription_provider": "openai"})
        self.assertEqual(self.selected_ids(), ("openrouter",))
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.selected_ids(), ())
        self.start()
        self.assertEqual(self.status(), "ready")                       # a kept set-up is ready at the first start
        self.assertEqual(self.client.checked, [])                      # and nothing contacted OpenRouter for it
        answer = self.record(b"hello-audio")
        self.assertEqual(answer.json()["data"]["text"], "hello there")
        sent, = self.client.recordings
        self.assertEqual((sent.key, sent.model, sent.provider), (KEY, MODEL, "openai"))
        self.assertTrue(self.found.is_on("openrouter", self.base.coordinator.principal_id))
        self.assertFalse((self.instance / "config/openrouter-key").exists())

    def test_the_folder_is_refused_while_the_old_entry_is_still_selected_so_the_carry_over_comes_first(self):
        self.old_installation(KEY)
        found = self.discover(selected=self.selected_ids())
        self.assertEqual(len(found), 1)
        self.assertIn("also selected", found[0].findings[0])

    def test_an_installation_that_never_had_a_key_starts_not_set_up_and_reads_nothing(self):
        self.start()
        self.assertEqual(self.status(), "not_set_up")
        self.assertEqual(self.record().json()["error"]["code"], "operation_unavailable")
        self.assertEqual(self.client.recordings, [])


if __name__ == "__main__":
    unittest.main()
