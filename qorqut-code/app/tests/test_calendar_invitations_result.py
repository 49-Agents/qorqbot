"""The host reports whether a calendar provider tells guests, using fake adapters only."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain

from qorqut.calendar import invite
from qorqut.calendar.operations import (CANCELLATION, CAPABILITY, DELIVERY_FAILED, DELIVERY_PENDING, UNCONFIRMED,
                                        CalendarOperations)
from qorqut.extensions import CalendarProvider, Extension, ExtensionSet

from private_thread_runtime import build_runtime, report_task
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
    "unsure": {"provider": "unsure", "username": OWNER, "identities": [ALIAS]},
    "silent": {"provider": "silent", "username": OWNER, "identities": [ALIAS]},
    "reporting": {"provider": "reporting", "username": OWNER, "identities": [ALIAS]},
}


class InvitationResultsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        report_task(runtime)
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
                                           providers={"google": Fake, "other": Fake, "unsure": Fake,
                                                      "silent": Fake, "reporting": Fake}).register()
        self.calendar.sends_invitations = {"google": True, "other": False, "unsure": None}

    def event(self, event_id="event-1", attendees=(OWNER, GUEST)):
        self.events[event_id] = {"event_id": event_id, "revision": "2", "title": "Meeting",
                                 "start": START, "end": END,
                                 "attendees": [{"email": value} for value in attendees]}

    def create(self, connection, attendees):
        return {"connection_id": connection, "calendar_id": "primary", "title": "Meeting",
                "start": START, "end": END, "attendees": list(attendees), "task": "report-work"}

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

    def test_a_provider_that_cannot_say_reports_not_confirmed(self):
        created = self.call("calendar_event_create", self.create("unsure", (OWNER, GUEST)))
        self.assertEqual(created["invitations"], {"sent": None, "note": UNCONFIRMED})
        self.event()
        updated = self.call("calendar_event_update", {**self.target("unsure"), "changes": {"title": "Changed"}})
        self.assertEqual(updated["invitations"], {"sent": None, "note": UNCONFIRMED})
        deleted = self.call("calendar_event_delete", self.target("unsure"))
        self.assertEqual(deleted["invitations"], {"sent": None, "note": CANCELLATION})

    def test_a_provider_that_cannot_say_says_nothing_about_the_owner_alone(self):
        for addresses in ((OWNER,), (OWNER.upper(), ALIAS.upper()), ()):
            with self.subTest(attendees=addresses):
                result = self.call("calendar_event_create", self.create("unsure", addresses))
                self.assertNotIn("invitations", result)
        self.event(attendees=(OWNER,))
        unchanged = self.call("calendar_event_update", {**self.target("unsure"), "changes": {"title": "Changed"}})
        self.assertNotIn("invitations", unchanged)

    def test_a_provider_absent_from_the_flag_map_is_not_confirmed(self):
        created = self.call("calendar_event_create", self.create("silent", (OWNER, GUEST)))
        self.assertEqual(created["invitations"], {"sent": None, "note": UNCONFIRMED})
        self.event()
        deleted = self.call("calendar_event_delete", self.target("silent"))
        self.assertEqual(deleted["invitations"], {"sent": None, "note": CANCELLATION})

    def test_a_provider_that_reports_each_delivery_is_believed(self):
        self.event(attendees=(OWNER, GUEST))
        guest = self.events["event-1"]["attendees"][1]
        guest["delivery"] = "sent"
        sent = self.call("calendar_event_update", {**self.target("reporting"), "changes": {"title": "Changed"}})
        self.assertEqual(sent["invitations"], {"sent": True})
        guest["delivery"] = "failed"
        failed = self.call("calendar_event_update", {**self.target("reporting"), "changes": {"title": "Changed"}})
        self.assertEqual(failed["invitations"], {"sent": False, "guests": {GUEST: "failed"}, "note": DELIVERY_FAILED})
        guest["delivery"] = "pending"
        pending = self.call("calendar_event_update", {**self.target("reporting"), "changes": {"title": "Changed"}})
        self.assertEqual(pending["invitations"], {"sent": None, "guests": {GUEST: "pending"}, "note": DELIVERY_PENDING})

    def test_a_delete_a_provider_cannot_report_says_so(self):
        self.event()
        deleted = self.call("calendar_event_delete", self.target("reporting"))
        self.assertEqual(deleted["invitations"], {"sent": None, "note": CANCELLATION})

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
                        CalendarProvider("other", self.fake, sends_invitations=False),
                        CalendarProvider("unsure", self.fake))

        selection = ExtensionSet((Holder(),))
        self.assertEqual(dict(selection.calendar_sends_invitations), {"google": True, "other": False, "unsure": None})
        self.assertIsNone(CalendarProvider("default", self.fake).sends_invitations)

    def test_write_descriptions_say_which_changes_are_held(self):
        descriptions = {name: self.runtime.registry.get(name).description for name in
                        ("calendar_event_create", "calendar_event_update", "calendar_event_delete", invite.INVITE)}
        self.assertEqual(
            descriptions["calendar_event_create"],
            "Create an event immediately. The required task is the Task id for this event: reading the event later "
            "shows its Task, so the Task's decisions and facts are at hand. Supports recurrence, popup reminders, and "
            "Google Meet on Google events. An event with guests other than the owner is held for the owner: call "
            "calendar_event_invite.")
        self.assertEqual(
            descriptions["calendar_event_update"],
            "Edit supplied fields immediately; other fields are preserved. Optional task replaces the linked Task; a "
            "task-only update reads the event but does not change it at the provider. Use a master ID to edit the whole "
            "series. A change to an event that has guests other than the owner is held for the owner: call "
            "calendar_event_invite.")
        self.assertEqual(
            descriptions["calendar_event_delete"],
            "Delete an event immediately. A master ID deletes the series. Deleting an event that has guests other than "
            "the owner is held for the owner: call calendar_event_invite.")
        self.assertEqual(
            descriptions[invite.INVITE],
            "Create, change or cancel an event that invites other people, on any calendar connection. The owner "
            "approves the exact event, time and people first; nothing is sent to anyone before that. After approval "
            "the result's invitations field says whether the guests were told: sent true means the provider sent it; "
            "sent null means it is not confirmed (read its note). A change that invites nobody else belongs to the "
            "direct calendar tools. On create, task is the required Task id: reading the event later shows its Task, so "
            "the Task's decisions and facts are at hand. On edit, optional task replaces the linked Task alongside event "
            "changes.")


if __name__ == "__main__":
    unittest.main()
