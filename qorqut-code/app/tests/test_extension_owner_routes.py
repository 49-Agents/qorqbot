"""Owner routes of a contract extension (docs/EXTENSION-CONTRACT.md, section 10): an extension under the contract may
mount GET and POST routes under ``root/extensions/<id>``. Qorqbot refuses a folder whose routes are not of that form, and
runs every such route only for the human installation owner, with no ``Authorization`` header, once the extension is
``ready``. Also the card's sign-in actions through the real owner dispatch."""
from dataclasses import replace
import json
import logging
import shutil
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut import extension_registry as registry
from qorqut.agentic.installation import IDENTITY
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import ExtensionSetups, KeySetup
from qorqut.extensions import ExtensionSet, Extension, OwnerRoute
from qorqut_agentic import AgenticLayer
from qorqut_operations.contracts import InvocationContext, OperationResult, Principal, new_id

from test_extension_registry import Case
from test_extension_setups import FreshModuleCase, KEYED, keyed
from test_extension_sign_in import Adapter, check

STATE = ("root", "extensions", "keyed", "state")
ROUTES = ("\nfrom qorqut.extensions import OwnerRoute\n"
          "async def _answer(api, request, actor, request_id):\n    return None\n"
          "Keyed.owner_routes = lambda self: {value}\n")
ROUTE = "OwnerRoute({method!r}, {path!r}, _answer)"


class LoadRoutesTest(FreshModuleCase):
    """``load_code`` on a folder whose code part declares owner routes."""

    @staticmethod
    def fresh():
        for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_keyed"]:
            del sys.modules[name]

    def declared(self, *routes):
        self.fresh()
        folder = self.place_keyed()
        code = folder / "code" / "qorqut_keyed" / "extension.py"
        value = "(" + ", ".join(ROUTE.format(method=method, path=path) for method, path in routes) + ",)"
        code.write_text(code.read_text() + ROUTES.format(value=value))
        return self.load()

    def refused(self, *routes):
        with self.assertLogs("qorqut.extension_registry", logging.WARNING):
            found, selection, loaded = self.declared(*routes)
        self.assertEqual((selection.ids, loaded), ((), {}))
        return found[0].findings

    def test_get_and_post_routes_under_its_own_id_are_taken(self):
        found, selection, loaded = self.declared(("GET", STATE), ("POST", STATE), ("GET", ("root", "extensions", "keyed")),
                                                 ("POST", STATE + ("more", "segments")))
        self.assertEqual((selection.ids, list(loaded), found[0].findings), (("keyed",), ["keyed"], ()))
        owner, integration, agent = selection.routes()
        self.assertEqual(sorted(owner), sorted([("GET", STATE), ("POST", STATE), ("GET", ("root", "extensions", "keyed")),
                                                ("POST", STATE + ("more", "segments"))]))
        self.assertEqual((dict(integration), dict(agent)), ({}, {}))

    def test_a_route_that_is_malformed_or_outside_its_own_namespace_refuses_the_folder(self):
        finding = registry.load_finding("routes", "keyed")
        self.assertIn("owner routes", finding)
        for route in (("PUT", STATE), ("DELETE", STATE), ("get", STATE), (None, STATE),
                      ("GET", ("root", "integrations", "keyed", "state")), ("GET", ("root", "extensions", "other", "state")),
                      ("GET", ("root", "extensions")), ("GET", ("agent", "keyed", "state")), ("GET", ()),
                      ("GET", STATE + ("",)), ("GET", STATE + (5,)), ("GET", STATE + (None,)), ("GET", "root/extensions/keyed/state"),
                      ("GET", 5)):
            with self.subTest(route=route):
                self.assertEqual(self.refused(route), (finding,))
                shutil.rmtree(self.downloaded / "keyed")

    def test_a_routes_part_that_is_not_a_list_of_owner_routes_refuses_the_folder(self):
        finding = registry.load_finding("routes", "keyed")
        path = "('root', 'extensions', 'keyed', 'state')"
        for value in ("{('GET', " + path + "): _answer}", "('GET',)", "5", "[('GET', " + path + ", _answer)]",
                      "(OwnerRoute('GET', " + path + ", 5),)"):
            with self.subTest(value=value):
                self.fresh()
                folder = self.place_keyed()
                code = folder / "code" / "qorqut_keyed" / "extension.py"
                code.write_text(code.read_text() + ROUTES.format(value=value))
                with self.assertLogs("qorqut.extension_registry", logging.WARNING):
                    found, selection, loaded = self.load()
                self.assertEqual((selection.ids, loaded, found[0].findings), ((), {}, (finding,)))
                shutil.rmtree(folder)

    def test_one_route_declared_twice_refuses_the_folder(self):
        findings = self.refused(("GET", STATE), ("GET", STATE))
        self.assertEqual(findings, ("Its code could not be loaded: DomainError.",))

    def test_declaring_routes_runs_nothing_of_the_extension(self):
        # A GET and a POST on one path are two routes, and loading them runs no handler and no install.
        found, selection, loaded = self.declared(("GET", STATE), ("POST", STATE))
        self.assertIsNone(loaded["keyed"].extension.handler)


class OwnerCase(Case):
    """The owner's dispatch over a real store, with an extension that has owner routes and the ``keyed`` example's
    sign-in card. Nothing is contacted: the sign-in adapter and the routes are stand-ins."""

    def setUp(self):
        super().setUp()
        from private_thread_runtime import build_runtime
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
        folder = self.downloaded / "keyed"
        shutil.copytree(KEYED, folder)
        self.manifest(folder, lambda data: data["setup"].update(sign_in=True))
        self.calls, self.context = [], self.base.owner
        self.extension = self.routed()
        found = registry.ExtensionRegistry(self.discover(), changes=self.base.database.assembly.change_publisher,
                                           code={"keyed": registry.Loaded(self.extension, (), folder / "code")})
        found.sync(self.base.database, layer)
        self.adapter = Adapter()
        self.handler = KeySetup(PrivateFolder(self.paths.instance_root, "keyed"), keyed.FIELDS, check, sign_in=self.adapter)
        self.setups = ExtensionSetups(found, {"keyed": self.handler}.get)
        self.found = found
        self.legacy = Legacy()
        self.origin = "https://dashboard.example.test:1096"
        runtime = SimpleNamespace(
            database=self.base.database, application=self.base.application, registry=self.base.application.registry,
            require_authority=lambda: None, selection=ExtensionSet((self.extension, self.legacy)), extension_registry=found,
            extension_setups=self.setups, policy=SimpleNamespace(context_for=lambda *args, **options: self.context))
        owner = self.base.owner.principal_id
        authentication = SimpleNamespace(installation_owner=lambda: (SimpleNamespace(id=owner, display_name="Owner"),))
        origins = SimpleNamespace(validate=lambda request, mutation=False: None, request_origin=lambda request: self.origin)
        self.api = HTTPAPI(runtime, authentication, origins)

        async def handler(request):
            return await self.api(request)
        self.client = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])]))
        self.addCleanup(self.client.close)

    def routed(self):
        calls = self.calls

        class Routed(Extension):
            id = "keyed"

            def owner_routes(self):
                from qorqut.transport.results import response

                async def read(api, request, actor, request_id):
                    calls.append(("GET", request.url.path))
                    return response(OperationResult.ok({"seen": "get"}, request_id=request_id))

                async def write(api, request, actor, request_id):
                    calls.append(("POST", request.url.path))
                    return response(OperationResult.ok({"seen": "post", "body": await request.json()}, request_id=request_id))
                return (OwnerRoute("GET", STATE, read), OwnerRoute("POST", STATE, write))
        return Routed()

    def become_ready(self):
        self.setups.accept("keyed", {"token": "good-pasted"})
        self.assertEqual(self.found.get("keyed").status, "ready")

    def human(self):
        other = new_id()
        with self.base.database.transaction() as uow:
            uow.repository("principals").insert({"id": other, "kind": "human", "display_name": "human"})
        return InvocationContext(Principal(other, "human"), source="dashboard", global_capabilities={"read_global_context"})

    def get(self, path="/api/root/extensions/keyed/state", **headers):
        return self.client.get(path, headers=headers)

    def post(self, path, body, **headers):
        return self.client.post(path, content=json.dumps(body), headers={"Content-Type": "application/json", **headers})


class Legacy(Extension):
    """An extension of today's kind: its route is its own and is run as it always was."""
    id = "legacyx"

    def __init__(self):
        self.calls = []

    def owner_routes(self):
        from qorqut.transport.results import response

        async def ping(api, request, actor, request_id):
            self.calls.append(request.headers.get("authorization"))
            return response(OperationResult.ok({"pong": True}, request_id=request_id))
        return (OwnerRoute("GET", ("root", "extensions", "legacyx", "ping"), ping),)


class StatusTest(OwnerCase):
    """``GET root/connectors?fields=status``: whether each extension is ready, and nothing more."""
    PATH = "/api/root/connectors"

    def test_it_gives_the_ids_and_statuses_of_the_full_answer_and_reads_no_plugin_file(self):
        self.found.offered = (replace(self.found.get("keyed"), id="offered", status="not_installed", manifest=None),)
        for ready in (False, True):
            if ready:
                self.become_ready()
            full = self.get(self.PATH).json()["data"]["connectors"]
            with mock.patch.object(registry.ExtensionRegistry, "plugin_file", side_effect=AssertionError("a plugin file is read")):
                answer = self.get(self.PATH + "?fields=status")
            self.assertEqual((answer.status_code, answer.headers["cache-control"]), (200, "private, no-store"))
            self.assertEqual(answer.json()["data"],
                             {"connectors": [{"id": item["id"], "status": item["status"]} for item in full]})
            self.assertEqual([item["id"] for item in full], ["keyed", "offered"])

    def test_another_selection_and_another_reader_are_refused(self):
        for query in ("?fields=", "?fields=agents", "?fields=status,agents", "?fields=status&fields=status"):
            answer = self.get(self.PATH + query)
            self.assertEqual((query, answer.json()["error"]["code"]), (query, "validation_error"))
        self.assertEqual(self.get(self.PATH + "?fields=status", Authorization="Bearer anything").status_code, 403)
        for context in (self.base.worker, self.base.coordinator, self.human()):
            self.context = context
            answer = self.get(self.PATH + "?fields=status")
            self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (403, "forbidden"))


class OwnerRouteTest(OwnerCase):
    def test_the_owner_is_answered_once_the_extension_is_ready(self):
        self.become_ready()
        answer = self.get()
        self.assertEqual((answer.status_code, answer.json()["data"]), (200, {"seen": "get"}))
        answer = self.post("/api/root/extensions/keyed/state", {"value": 1})
        self.assertEqual((answer.status_code, answer.json()["data"]), (200, {"seen": "post", "body": {"value": 1}}))
        self.assertEqual(self.calls, [("GET", "/api/root/extensions/keyed/state"), ("POST", "/api/root/extensions/keyed/state")])

    def test_a_request_with_an_authorization_header_is_refused_and_the_handler_does_not_run(self):
        self.become_ready()
        answer = self.get(Authorization="Bearer anything")
        self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (403, "forbidden"))
        answer = self.post("/api/root/extensions/keyed/state", {}, Authorization="Bearer anything")
        self.assertEqual(answer.json()["error"]["code"], "forbidden")
        self.assertEqual(self.calls, [])

    def test_a_principal_that_is_not_the_human_installation_owner_is_refused(self):
        self.become_ready()
        for context in (self.base.worker, self.base.coordinator, self.human()):
            with self.subTest(kind=context.principal_kind, id=context.principal_id):
                self.context = context
                answer = self.get()
                self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (403, "forbidden"))
        self.assertEqual(self.calls, [])

    def test_an_extension_that_is_not_set_up_answers_operation_unavailable(self):
        for status in ("not_set_up", "setting_up", "needs_attention"):
            with self.subTest(status=status):
                self.write(lambda uow: self.found.set_status("keyed", status, uow=uow))
                answer = self.get()
                self.assertEqual(answer.status_code, 503)
                self.assertEqual(answer.json()["error"], {"code": "operation_unavailable",
                                                          "message": "This extension is not set up.", "retryable": False})
        self.assertEqual(self.calls, [])

    def test_a_ready_status_that_is_lost_stops_the_routes_again(self):
        self.become_ready()
        self.assertEqual(self.get().status_code, 200)
        self.setups.disconnect("keyed")
        self.assertEqual(self.get().json()["error"]["code"], "operation_unavailable")

    def test_an_extension_of_todays_kind_is_not_wrapped(self):
        answer = self.get("/api/root/extensions/legacyx/ping", Authorization="Bearer anything")
        self.assertEqual((answer.status_code, answer.json()["data"]), (200, {"pong": True}))
        self.assertEqual(self.legacy.calls, ["Bearer anything"])

    def test_a_path_that_is_no_route_is_not_found(self):
        self.become_ready()
        self.assertEqual(self.get("/api/root/extensions/keyed/nothing").status_code, 404)

    def write(self, call):
        with self.base.database.transaction() as uow:
            return call(uow)


class SignInRouteTest(OwnerCase):
    """The card route passes the dashboard's own origin; the owner's sign-in goes through it end to end."""

    def card(self, body, **headers):
        return self.post("/api/root/connections/keyed", body, **headers)

    def test_sign_in_through_the_card_route_makes_the_extension_ready_and_its_routes_answer(self):
        self.assertEqual(self.get().json()["error"]["code"], "operation_unavailable")
        started = self.card({"action": "sign_in"}).json()["data"]
        self.assertEqual((started["status"], started["setup"]["sign_in"]), ("setting_up", True))
        self.assertEqual(started["open_url"], f"https://service.example.test/auth?back={self.origin}/&n=1")
        self.assertEqual(self.adapter.started, [self.origin + "/"])
        self.assertEqual(self.get().json()["error"]["code"], "operation_unavailable")
        finished = self.card({"action": "sign_in_finish", "values": {"code": "code-from-the-service-1"}}).json()["data"]
        self.assertEqual(finished["status"], "ready")
        self.assertNotIn("open_url", finished)
        self.assertEqual(self.get().json()["data"], {"seen": "get"})
        self.assertNotIn("open_url", self.client.get("/api/root/connections/keyed").json()["data"])

    def test_a_finish_that_came_back_to_another_origin_is_refused(self):
        self.card({"action": "sign_in"})
        self.origin = "https://other.example.test:1096"
        refused = self.card({"action": "sign_in_finish", "values": {"code": "code-from-the-service-1"}}).json()["error"]
        self.assertEqual(refused["message"], "This sign-in has expired. Start it again.")
        self.assertEqual(self.found.get("keyed").status, "setting_up")

    def test_only_the_owner_signs_in(self):
        refused = self.card({"action": "sign_in"}, Authorization="Bearer anything").json()["error"]
        self.assertEqual(refused["code"], "forbidden")
        self.context = self.base.worker
        self.assertEqual(self.card({"action": "sign_in"}).json()["error"]["code"], "forbidden")
        self.assertEqual(self.adapter.started, [])

    def test_the_answer_to_the_card_is_never_cached(self):
        answer = self.card({"action": "sign_in"})
        self.assertEqual(answer.headers["cache-control"], "private, no-store")


if __name__ == "__main__":
    unittest.main()
