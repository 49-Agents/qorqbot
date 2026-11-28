"""The owner-only ``/api/root/sign-ins`` routes, through the real ``HTTPAPI`` dispatch with a stub runtime and the real store on a
temporary instance folder. Needs the service extras (Starlette, anyio); without them the module is skipped."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

try:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    SERVICE = True
except ImportError:                                           # the service extras are not installed
    SERVICE = False

OWNER = "owner-principal"
CANARY = "Canary-route-pw-51e0!"
ROUTE = "/api/root/sign-ins"


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class RouteTest(unittest.TestCase):
    def setUp(self):
        from qorqut.transport.http import HTTPAPI
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.instance = Path(os.path.realpath(folder.name))
        self.kind, self.principal = "human", OWNER

        @contextmanager
        def read():
            repository = SimpleNamespace(get=lambda name: {"owner_principal_id": OWNER})
            yield SimpleNamespace(repository=lambda name, **options: repository)

        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = SimpleNamespace(database=SimpleNamespace(read=read), require_authority=lambda: None,
                                      paths=SimpleNamespace(runtime=self.instance / "runtime", instance_root=self.instance))
        api.authentication = SimpleNamespace(installation_owner=lambda: (SimpleNamespace(id=OWNER, display_name="Owner"),))
        api.origins = SimpleNamespace(validate=lambda request, mutation=False: None)
        api.statuses, api.owner_routes, api.compatibility = {}, {}, None
        api.route_counters = SimpleNamespace(record=lambda *args, **options: None)
        api.context = lambda actor, slug=None, owner=False: (
            SimpleNamespace(principal_kind=self.kind, principal_id=self.principal), None)
        async def handler(request):
            return await api(request)
        self.client = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST", "DELETE"])]))
        self.addCleanup(self.client.close)

    def post(self, body, headers=None):
        return self.client.post(ROUTE, content=body if isinstance(body, str) else json.dumps(body),
                                headers={"Content-Type": "application/json", **(headers or {})})

    def stored(self):
        folder = self.instance / "private" / "sign-ins"
        return [json.loads(path.read_text()) for path in sorted(folder.glob("*.json"))] if folder.exists() else []

    def test_add_list_edit_and_delete_and_no_reply_carries_the_password(self):
        added = self.post({"site": "https://accounts.google.com/signin", "username": "ada@example.com", "password": CANARY})
        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(added.headers["cache-control"], "private, no-store")
        entry = added.json()["data"]["sign_in"]
        self.assertEqual((entry["site"], entry["username"]), ("accounts.google.com", "ada@example.com"))
        listed = self.client.get(ROUTE)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.headers["cache-control"], "private, no-store")
        self.assertEqual(listed.json()["data"], {"sign_ins": [entry], "unreadable": 0})
        edited = self.post({"id": entry["id"], "site": "google.com", "username": "ada@example.com", "password": ""})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(self.stored()[0]["password"], CANARY)                 # blank keeps the saved password
        self.assertEqual(self.stored()[0]["site"], "google.com")
        for response in (added, listed, edited):
            self.assertNotIn(CANARY, response.text)
            self.assertNotIn("password", json.dumps(response.json()["data"]))
        deleted = self.client.delete(f"{ROUTE}/{entry['id']}")
        self.assertEqual((deleted.status_code, deleted.json()["data"]), (200, {"deleted": entry["id"]}))
        self.assertEqual(self.client.get(ROUTE).json()["data"]["sign_ins"], [])
        self.assertEqual(self.stored(), [])

    def test_bad_fields_are_validation_errors_that_name_the_field_and_never_echo_the_password(self):
        for body, field in (({"site": "not a site", "username": "ada", "password": CANARY}, "site"),
                            ({"site": "google.com", "username": "", "password": CANARY}, "username"),
                            ({"site": "google.com", "username": "ada"}, "password"),
                            ({"site": "google.com", "username": "ada", "password": CANARY + "\n"}, "password"),
                            ({"site": "google.com", "username": "ada", "password": 7}, "password"),
                            ({"site": "google.com", "username": "ada", "password": CANARY, "note": "x"}, "note"),
                            ({"username": "ada", "password": CANARY}, "site")):
            with self.subTest(field=field, body=sorted(body)):
                response = self.post(body)
                self.assertEqual(response.status_code, 422, response.text)
                error = response.json()["error"]
                self.assertEqual(error["code"], "validation_error")
                self.assertIn(field, error["field_errors"])
                self.assertNotIn(CANARY, response.text)
        self.assertEqual(self.stored(), [])

    def test_a_body_that_is_not_an_object_is_an_invalid_request(self):
        for body in ("[]", '"text"', "3"):
            response = self.post(body)
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"))

    def test_deleting_an_unknown_entry_is_not_found(self):
        for entry_id in ("0" * 32, "not-an-id"):
            response = self.client.delete(f"{ROUTE}/{entry_id}")
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (404, "not_found"))

    def test_any_authorization_header_is_refused_before_anything_runs(self):
        headers = {"Authorization": "Bearer x"}
        responses = [self.client.get(ROUTE, headers=headers),
                     self.post({"site": "google.com", "username": "ada", "password": CANARY}, headers=headers),
                     self.client.delete(f"{ROUTE}/{'0' * 32}", headers=headers)]
        for response in responses:
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "forbidden"))
        self.assertEqual(self.stored(), [])

    def test_anyone_but_the_installation_owner_is_refused(self):
        for kind, principal in (("agent", OWNER), ("human", "someone-else")):
            self.kind, self.principal = kind, principal
            responses = [self.client.get(ROUTE), self.post({"site": "google.com", "username": "ada", "password": CANARY}),
                         self.client.delete(f"{ROUTE}/{'0' * 32}")]
            for response in responses:
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "forbidden"), (kind, principal))
        self.assertEqual(self.stored(), [])

    def test_other_methods_and_deeper_paths_are_not_these_routes(self):
        for response in (self.client.delete(ROUTE), self.client.get(f"{ROUTE}/{'0' * 32}")):
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (404, "not_found"))


if __name__ == "__main__":
    unittest.main()
