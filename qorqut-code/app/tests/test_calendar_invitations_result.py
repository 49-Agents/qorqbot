"""The host reports whether a calendar provider tells guests, using fake adapters only."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain

from qorqut.calendar import invite
from qorqut.calendar.operations import CAPABILITY, CalendarOperations
from qorqut.extensions import CalendarProvider, Extension, ExtensionSet

from private_thread_runtime import build_runtime
from test_calendar_invite import Policy

OWNER = "owner@example.com"
ALIAS = "alias@example.com"
GUEST = "guest@example.com"
START, END = "2026-12-01T10:00:00+00:00", "2026-12-01T11:00:00+00:00"
NOTE = ("This calendar connection only saves guests on the event. It sent them nothing: "
        "give them the details yourself, with the owner's approval.")
CONNECTIONS = {
    "sending": {"provider": "google", "email": OWNER, "identities": [ALIAS]},
    "saving": {"provider": "other", "username": OWNER, "identities": [ALIAS]},
}


class InvitationResultsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        runtime.registry = runtime.application.registry
        self.events, self.calls = {}, []
        events, calls = self.events, self.calls

        class Fake:
            def __init__(self, identity, config, *, transport=None):
                self.identity = identity

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get(self, calendar_id, event_id):
                if event_id not in events:
                    raise DomainError("not_found", "No such event")
                return dict(events[event_id])

            def mutate(self, operation, args):
                calls.append((operation, dict(args)))
                if operation == "calendar_event_delete":
                    return {"deleted": True, "event_id": args["event_id"]}
                if operation == "calendar_event_create":
                    result = {"event_id": args["request_key"], "attendees": args.get("attendees", [])}
                else:
                    result = dict(events[args["event_id"]])
                    result.update(args.get("changes", {}))
                result["attendees"] = [{"email": value} if isinstance(value, str) else value
                                       for value in result.get("attendees", [])]
                result["revision"] = "3"
                return {"event": result}

        self.fake = Fake
        def profile(principal, *, connection):
            row = connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?",
                                     (principal.id,)).fetchone()
            return SimpleNamespace(data=json.loads(row[0])), None
        runtime.resolver = SimpleNamespace(profile=profile)
        granted = {"read_global_context", CAPABILITY}
        for agent in (runtime.coordinator, runtime.worker):
            with runtime.database.transaction() as uow:
                row = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?",
                                             (agent.principal_id,)).fetchone()
                profile_data = json.loads(row[0])
                profile_data["scope"]["global_capabilities"] = sorted(granted)
                uow.connection.execute("UPDATE agent_profiles SET profile_json=? WHERE agent_id=?",
                                       (json.dumps(profile_data), agent.principal_id))
        self.owner = replace(runtime.owner, global_capabilities=frozenset(granted))
        self.coordinator = replace(runtime.coordinator, global_capabilities=frozenset(granted))
        runtime.application.policy = Policy(self.coordinator)
        self.calendar = CalendarOperations(runtime, config=CONNECTIONS,
                                           providers={"google": Fake, "other": Fake}).register()
        self.calendar.sends_invitations = {"google": True, "other": False}

    def event(self, event_id="event-1", attendees=(OWNER, GUEST)):
        self.events[event_id] = {"event_id": event_id, "revision": "2", "title": "Meeting",
                                 "start": START, "end": END,
                                 "attendees": [{"email": value} for value in attendees]}

    def create(self, connection, attendees):
        return {"connection_id": connection, "calendar_id": "primary", "title": "Meeting",
                "start": START, "end": END, "attendees": list(attendees)}

    def target(self, connection):
        return {"connection_id": connection, "calendar_id": "primary", "event_id": "event-1", "revision": "2"}

    def call(self, operation, args):
        result = self.runtime.application.invoke(self.owner, operation, args, InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(result.status, "ok", plain(result.error))
        return plain(result.data)

    def test_create_reports_only_other_people_and_each_provider(self):
        saved = self.call("calendar_event_create", self.create("saving", (OWNER, GUEST)))
        self.assertEqual(saved["invitations"], {"sent": False, "note": NOTE})
        sent = self.call("calendar_event_create", self.create("sending", (OWNER, GUEST)))
        self.assertEqual(sent["invitations"], {"sent": True})
        for addresses in ((OWNER,), (OWNER.upper(), ALIAS.upper()), ()):
            with self.subTest(attendees=addresses):
                result = self.call("calendar_event_create", self.create("saving", addresses))
                self.assertNotIn("invitations", result)

    def test_update_uses_attendees_on_the_resulting_event(self):
        self.event()
        unchanged = self.call("calendar_event_update", {**self.target("saving"), "changes": {"title": "Changed"}})
        self.assertEqual(unchanged["invitations"], {"sent": False, "note": NOTE})
        self.event(attendees=(OWNER,))
        added = self.call("calendar_event_update", {**self.target("sending"), "changes": {"attendees": [OWNER, GUEST]}})
        self.assertEqual(added["invitations"], {"sent": True})
        self.event()
        removed = self.call("calendar_event_update", {**self.target("sending"), "changes": {"attendees": [OWNER]}})
        self.assertNotIn("invitations", removed)

    def test_delete_always_reports_the_provider(self):
        self.event(attendees=(OWNER,))
        saved = self.call("calendar_event_delete", self.target("saving"))
        self.assertEqual(saved["invitations"], {"sent": False, "note": NOTE})
        sent = self.call("calendar_event_delete", self.target("sending"))
        self.assertEqual(sent["invitations"], {"sent": True})

    def test_approved_invite_reports_the_result(self):
        arguments = {**self.create("sending", (OWNER, GUEST)), "action": "create"}
        result = self.runtime.application.invoke(self.coordinator, invite.INVITE, arguments,
                                                 InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(result.status, "signoff_required", plain(result.error))
        signoff = plain(result.signoff)
        reviewed = self.runtime.signoffs.review(
            self.owner, signoff["id"], decision="approve", proposal_revision=signoff["proposal_revision"],
            payload_hash=signoff["payload_hash"], expected_status_revision=signoff["status_revision"],
            idempotency_key=new_id())
        self.assertEqual(reviewed.status, "accepted", plain(reviewed.error))
        self.assertIsNotNone(self.runtime.signoffs.run_one(signoff["id"]))
        detail = self.runtime.signoffs.get(self.owner, signoff["id"])
        self.assertEqual(detail.status, "ok", plain(detail.error))
        applied = plain(detail.data)["signoff"]
        self.assertEqual(applied["state"], "applied")
        self.assertEqual(applied["apply_result"]["data"]["invitations"], {"sent": True})

    def test_respond_is_unchanged(self):
        created = self.call("calendar_event_create", self.create("saving", (OWNER, GUEST)))
        self.assertEqual(created["invitations"], {"sent": False, "note": NOTE})
        self.event()
        response = self.call("calendar_event_respond", {**self.target("saving"), "response": "accepted",
                                                        "attendee": OWNER})
        self.assertNotIn("invitations", response)

    def test_provider_flag_reaches_the_extension_selection(self):
        class Holder(Extension):
            id = "calendar_test"

            def calendar_providers(inner):
                return (CalendarProvider("google", self.fake, sends_invitations=True),
                        CalendarProvider("other", self.fake, sends_invitations=False))

        selection = ExtensionSet((Holder(),))
        self.assertEqual(dict(selection.calendar_sends_invitations), {"google": True, "other": False})
        self.assertFalse(CalendarProvider("default", self.fake).sends_invitations)

    def test_write_descriptions_name_the_result_field(self):
        descriptions = {name: self.runtime.registry.get(name).description for name in
                        ("calendar_event_create", "calendar_event_update", "calendar_event_delete")}
        self.assertIn("Whether guests are told depends on the calendar connection: the result's invitations field says if this connection sent them.", descriptions["calendar_event_create"])
        self.assertIn("Guests hear of the change only when the result's invitations field says this connection sent it.", descriptions["calendar_event_update"])
        self.assertIn("Guests hear of the cancellation only when the result's invitations field says this connection sent it.", descriptions["calendar_event_delete"])


if __name__ == "__main__":
    unittest.main()
