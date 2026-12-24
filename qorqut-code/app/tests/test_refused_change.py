"""What the server answers to a change it refuses during a pause: it says "nothing was done" only when that is true.

``dashboard/tests/fixtures/refused-change.json`` holds the answers, with the text the owner reads for each. This file compares
the real server with it, and ``dashboard/tests/failure-explanations.test.js`` gives the same answers to the real function."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

import anyio

from qorqut.extensions import Extension, OwnerRoute
from qorqut_operations.contracts import DomainError, OperationResult
from qorqut_operations.storage.admission import RecoveryAdmission

from test_extension_owner_routes import OwnerCase

FIXTURE = Path(__file__).parents[2] / "dashboard" / "tests" / "fixtures" / "refused-change.json"
CASES = {item["case"]: item for item in json.loads(FIXTURE.read_text())}
TRY = "/api/root/extensions/keyed/"


class RefusedChange(OwnerCase):
    def setUp(self):
        self.done = []
        super().setUp()
        self.become_ready()                                         # the routes of an extension answer only then
        self.admission = self.base.application.writer_admission = RecoveryAdmission()
        self.quiescer = self.api.runtime.recovery_quiescer = SimpleNamespace(paused=None, paused_by=None)
        self.api.runtime.extension_gates = {"keyed": [SimpleNamespace(declaration=lambda: SimpleNamespace(name="keyed_listener"))]}

    def routed(self):
        def write():
            with self.base.application.writer_admission.writer():
                self.done.append("change")

        def begun():
            """One change was made and the pause came before the next."""
            write()
            self.admission.refuse_new()
            write()

        def stored():
            """The same for a path that writes to the database outside admission."""
            with self.base.database.transaction():
                self.done.append("row")
            write()

        def switch():
            """The real switch of how agents run: its journal is written, then a stop refuses the worker that would do the rest."""
            import test_runtime_switch as switches
            from qorqut.native_chat.session_work import SessionWork
            work = SessionWork()
            work.hold("test")
            world = switches.World(self, spawn=work.spawner("runtime-switch"))
            begin = switches.mode.begin
            with mock.patch.object(switches.mode, "begin", side_effect=lambda *a, **o: (self.done.append("journal"), begin(*a, **o))[1]):
                world.switch.start(switches.OWNER, switches.mode.TERMINAL)

        def route(name, work):
            async def handle(api, request, actor, request_id):
                from qorqut.transport.results import response
                await anyio.to_thread.run_sync(work)
                return response(OperationResult.ok({}, request_id=request_id))
            return OwnerRoute("POST", ("root", "extensions", "keyed", name), handle)

        class Routed(Extension):
            id = "keyed"

            def owner_routes(self):
                return tuple(route(name, work) for name, work in (("write", write), ("begun", begun), ("stored", stored), ("switch", switch)))
        return Routed()

    def refused(self, path, case, body=None):
        answer = self.post(path, body or {})
        expected = CASES[case]
        error = answer.json()["error"]
        self.assertEqual((answer.status_code, error), (expected["status"], expected["error"]))

    def test_a_change_refused_at_the_door_says_so_and_why(self):
        self.assertEqual(self.post(TRY + "write", {}).status_code, 200)
        self.admission.refuse_new()
        self.refused(TRY + "write", "backup")
        self.refused("/api/root/backup-notices", "backup", {"close": "x"})          # a route of Qorqbot itself
        self.quiescer.paused_by = "keyed_listener"
        for reason in ("waiting", "not_started"):
            self.quiescer.paused = reason
            answer = self.post(TRY + "write", {}).json()["error"]["details"]
            self.assertEqual(answer["pause"], {"reason": reason, "part": self.found.get("keyed").name})
        self.quiescer.paused_by = "Slack"                                           # a name no service has stays as it is
        for reason in ("waiting", "not_started"):
            self.quiescer.paused = reason
            self.refused(TRY + "write", reason)
        self.quiescer.paused_by = None
        for reason in ("unwritable", "replaced", "closed"):
            self.quiescer.paused = reason
            self.refused(TRY + "write", reason)
        self.assertEqual(self.done, ["change"])

    def test_the_reason_can_be_read_while_the_saved_gate_is_closed(self):
        """It refuses every other request of the dashboard, and then the card is all the owner has."""
        def closed():
            raise DomainError("maintenance", "Writes are unavailable during recovery", retryable=True)
        self.api.runtime.require_authority, self.api.runtime.paths = closed, self.paths
        self.admission.refuse_new()
        self.quiescer.paused = "unwritable"
        answer = self.client.get("/api/root/backup-notices")
        self.assertEqual((answer.status_code, [item["kind"] for item in answer.json()["data"]["notices"]]), (200, ["paused"]))
        self.assertEqual(self.client.get("/api/root/extensions").status_code, 503)
        self.assertEqual(self.client.get("/api/root/backup-notices", headers={"Authorization": "Bearer x"}).status_code, 403)
        self.quiescer.paused = None                                 # closed by something else: nothing is answered, as before
        self.assertEqual(self.client.get("/api/root/backup-notices").status_code, 503)
        self.quiescer.paused = "unwritable"
        self.refused("/api/root/backup-notices", "unwritable", {"close": "x"})
        self.refused(TRY + "write", "unwritable")
        self.assertEqual(self.done, [])

    def test_a_change_that_had_begun_does_not_claim_that_nothing_was_done(self):
        self.refused(TRY + "begun", "begun")
        self.admission.open()
        self.admission.refuse_new()
        self.refused(TRY + "stored", "begun")
        for reason in ("replaced", "closed"):                       # their texts say "Nothing was changed."
            self.quiescer.paused = reason
            for path in ("begun", "stored"):
                self.admission.open()
                if path == "stored":
                    self.admission.refuse_new()
                self.refused(TRY + path, "begun")
        self.quiescer.paused = None
        self.admission.open()
        answer = self.post(TRY + "switch", {})
        self.assertEqual((answer.status_code, answer.json()["error"]["code"], "details" in answer.json()["error"]), (503, "maintenance", False))
        self.assertEqual(self.done, ["change", "row"] * 3 + ["journal"])

    def test_another_refusal_is_not_a_pause(self):
        error = self.post("/api/root/backup-notices", {"close": "x"}).json()["error"]
        self.assertEqual((error["code"], "details" in error), ("not_found", False))


if __name__ == "__main__":
    unittest.main()
