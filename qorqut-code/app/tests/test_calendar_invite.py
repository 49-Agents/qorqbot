"""The invite Signoff (owner ruling 7): an agent's calendar change that tells other people waits for the owner.

Fakes only: no test here contacts Google, Fastmail or any network. The adapters below are the calendar provider seam
(``calendars``/``events``/``get``/``mutate``) and record every call, so a test can prove nothing was sent to a provider
before the owner decided.
"""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, PolicyDecision, new_id, plain

from qorqut.calendar import invite
from qorqut.calendar.operations import CAPABILITY, CalendarOperations

from private_thread_runtime import build_runtime, report_task

OWNER = "owner@example.com"
ALIAS = "alias@example.com"
GUEST = "guest@example.com"
CONNECTIONS = {
    "main": {"provider": "google", "email": OWNER},
    "plain": {"provider": "other", "email": OWNER},
    # Fastmail-shaped: the account address is ``username`` and the owner's other addresses are ``identities``, no ``email``.
    "fastmail": {"provider": "fastmail", "username": OWNER, "identities": [ALIAS]},
    # A connection entry with no config at all: nothing holds a change for it.
    "empty": {},
    # A provider that keeps the base ``guest_changes``: it is asked nothing and never opened.
    "askless": {"provider": "askless"},
}
START, END = "2026-12-01T10:00:00+00:00", "2026-12-01T11:00:00+00:00"
WHEN = "2026-12-01 10:00 UTC – 2026-12-01 11:00 UTC"      # as the card shows them in the owner's zone
# What a provider says about a calendar whose guests another provider invites (Fastmail syncing a Google calendar).
ELSEWHERE = ("This calendar syncs its events from Google, which sends the invitations invisibly to us: make the "
             "change through the account's own Google connection")


class Policy:
    """The held tool is staged for an agent; every other operation is allowed, so the calendar code is judged alone.

    The shipped host rules are checked separately (``test_the_shipped_rule_holds_the_tool_for_an_agent``).
    """

    def __init__(self, coordinator):
        self.coordinator = coordinator

    def resolve(self, ctx, descriptor, targets, uow):
        held = descriptor.name == invite.INVITE and ctx.principal_kind == "agent"
        # The capability evidence the shipped resolver binds, so the owner's Global read of the proposal can see it.
        return PolicyDecision("signoff" if held else "allow", "test",
                              descriptor.global_capability_evidence(ctx.global_capabilities))

    def context_for(self, principal_id, *, project_id=None, review_project_id=None, uow,
                    initiated_by_principal_id=None, job_id=None):
        return self.coordinator


class InviteSignoffTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        runtime = self.runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        report_task(runtime)
        runtime.registry = runtime.application.registry
        self.record = SimpleNamespace(calls=[], events={})

        def profile(principal, *, connection):
            row = connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?",
                                     (principal.id,)).fetchone()
            return SimpleNamespace(data=json.loads(row[0])), None
        runtime.resolver = SimpleNamespace(profile=profile)
        granted = {"read_global_context", CAPABILITY}
        for agent in (runtime.coordinator, runtime.worker):
            self.grant(agent.principal_id, granted)
        self.owner = replace(runtime.owner, global_capabilities=frozenset(granted))
        self.coordinator = replace(runtime.coordinator, global_capabilities=frozenset(granted))
        self.worker = replace(runtime.worker, global_capabilities=frozenset(granted))
        runtime.application.policy = Policy(self.coordinator)
        self.calendar = CalendarOperations(runtime, config=CONNECTIONS,
                                           providers=self.adapters()).register()

    def grant(self, agent_id, capabilities):
        with self.runtime.database.transaction() as uow:
            row = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
            data = json.loads(row[0])
            data["scope"]["global_capabilities"] = sorted(capabilities)
            uow.connection.execute("UPDATE agent_profiles SET profile_json=? WHERE agent_id=?",
                                   (json.dumps(data), agent_id))

    def adapters(self):
        """One fake for every provider name: the host's rule is judged, not the adapter class."""
        record = self.record

        class Fake:
            def __init__(self, identity, config, *, transport=None):
                self.identity, self.config = identity, config

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def calendars(self):
                return [{"connection_id": self.identity, "id": "primary", "name": "Calendar",
                         "provider": self.config["provider"], "provider_name": "Fake", "timezone": "UTC",
                         "organizers": [OWNER], "writable": True}]

            def get(self, calendar_id, event_id):
                event = record.events.get(event_id)
                if event is None:
                    raise DomainError("not_found", "No such event")
                return {**event, "connection_id": self.identity, "calendar_id": calendar_id}

            def guest_changes(self, calendar_id):
                return ELSEWHERE if calendar_id == "synced" else None

            def mutate(self, operation, arguments):
                record.calls.append((operation, arguments))
                if operation == "calendar_event_delete":
                    return {"deleted": True, "event_id": arguments["event_id"]}
                return {"event": {"event_id": arguments.get("event_id") or arguments["request_key"], "revision": "3"}}

        class Askless:
            """No ``guest_changes`` of its own, like Google: it cannot refuse, so nothing may be asked of it."""

            def __init__(self, identity, config, *, transport=None):
                self.identity, self.config = identity, config

            def __enter__(self):
                raise AssertionError("a provider that cannot refuse must not be opened")

            def __exit__(self, *exc):
                return False
        return {"google": Fake, "other": Fake, "fastmail": Fake, "askless": Askless}

    # -- helpers ---------------------------------------------------------------------------------------------------
    def event(self, event_id="evt-1", title="Planning", attendees=(OWNER, GUEST), **fields):
        value = {"event_id": event_id, "revision": "2", "title": title, "start": START, "end": END, "timezone": "UTC",
                 "attendees": [{"email": address, "status": "needsAction"} for address in attendees]}
        value.update(fields)
        self.record.events[event_id] = value
        return value

    def invite(self, attendees=(OWNER, GUEST), **extra):
        return {"connection_id": "main", "calendar_id": "primary", "title": "Planning", "start": START,
                "end": END, "timezone": "UTC", "attendees": list(attendees), "task": "report-work", **extra}

    def call(self, ctx, operation, arguments):
        return self.runtime.application.invoke(ctx, operation, arguments,
                                               InvocationOptions(idempotency_key=new_id()))

    def invoke(self, ctx, operation, arguments, key):
        return self.runtime.application.invoke(ctx, operation, arguments, InvocationOptions(idempotency_key=key))

    def refused(self, ctx, operation, arguments):
        result = self.call(ctx, operation, arguments)
        self.assertEqual("error", result.status, plain(result.data))
        return result.error["code"], result.error["message"]

    def staged(self, arguments, *, ctx=None, key=None):
        key = key or new_id()
        result = self.invoke(ctx or self.coordinator, invite.INVITE, arguments, key)
        self.assertEqual("signoff_required", result.status, plain(result.error))
        return plain(result.signoff), key

    def detail(self, signoff):
        result = self.runtime.signoffs.get(self.owner, signoff["id"])
        self.assertEqual("ok", result.status, plain(result.error))
        return plain(result.data)["signoff"]

    def card(self, signoff):
        fields = {field["path"]: field for change in self.detail(signoff)["preview"]["changes"]
                  if change["kind"] == "structured" for field in change["fields"]}
        return {name: (field["before"], field["after"]) for name, field in fields.items()}

    def approve(self, signoff):
        result = self.runtime.signoffs.review(
            self.owner, signoff["id"], decision="approve", proposal_revision=signoff["proposal_revision"],
            payload_hash=signoff["payload_hash"], expected_status_revision=signoff["status_revision"],
            idempotency_key=new_id())
        self.assertEqual("accepted", result.status, plain(result.error))
        self.assertIsNotNone(self.runtime.signoffs.run_one(signoff["id"]))
        return self.detail(signoff)

    # -- the direct tools refuse the change that tells other people -------------------------------------------------
    def test_an_agent_invitation_is_refused_and_names_the_held_tool(self):
        code, message = self.refused(self.coordinator, "calendar_event_create", self.invite())
        self.assertEqual(("invite_signoff_required", invite.HELD), (code, message))
        self.assertIn(invite.INVITE, message)
        self.assertEqual([], self.record.calls)

    def test_an_agent_edit_or_cancel_of_an_event_with_other_people_is_refused(self):
        self.event()
        change = {"connection_id": "main", "calendar_id": "primary", "event_id": "evt-1", "revision": "2",
                  "changes": {"title": "Planning v2"}}
        self.assertEqual("invite_signoff_required", self.refused(self.coordinator, "calendar_event_update", change)[0])
        cancel = {"connection_id": "main", "calendar_id": "primary", "event_id": "evt-1", "revision": "2"}
        self.assertEqual("invite_signoff_required", self.refused(self.coordinator, "calendar_event_delete", cancel)[0])
        self.assertEqual([], self.record.calls)

    def test_the_owner_s_own_dashboard_change_with_guests_runs_at_once(self):
        result = self.call(self.owner, "calendar_event_create", self.invite())
        self.assertEqual("ok", result.status, plain(result.error))
        self.assertEqual(["calendar_event_create"], [operation for operation, _ in self.record.calls])
        self.assertEqual(64, len(self.record.calls[0][1]["request_key"]))

    def test_a_change_that_names_only_the_owner_s_own_address_is_not_held(self):
        for attendees in ((OWNER,), ()):
            result = self.call(self.coordinator, "calendar_event_create", self.invite(attendees=attendees))
            self.assertEqual("ok", result.status, plain(result.error))
        self.event("evt-2", attendees=(OWNER,))
        result = self.call(self.coordinator, "calendar_event_update",
                           {"connection_id": "main", "calendar_id": "primary", "event_id": "evt-2",
                            "revision": "2", "changes": {"title": "Alone"}})
        self.assertEqual("ok", result.status, plain(result.error))
        self.assertEqual(3, len(self.record.calls))

    def test_an_agent_change_with_a_guest_on_a_non_google_connection_is_refused(self):
        code, message = self.refused(self.coordinator, "calendar_event_create",
                                     {**self.invite(), "connection_id": "plain"})
        self.assertEqual(("invite_signoff_required", invite.HELD), (code, message))
        self.event()
        change = {"connection_id": "plain", "calendar_id": "primary", "event_id": "evt-1", "revision": "2",
                  "changes": {"title": "Planning v2"}}
        self.assertEqual("invite_signoff_required", self.refused(self.coordinator, "calendar_event_update", change)[0])
        cancel = {"connection_id": "plain", "calendar_id": "primary", "event_id": "evt-1", "revision": "2"}
        self.assertEqual("invite_signoff_required", self.refused(self.coordinator, "calendar_event_delete", cancel)[0])
        self.assertEqual([], self.record.calls)

    def test_a_change_on_a_non_google_connection_that_names_only_the_owner_runs_directly(self):
        result = self.call(self.coordinator, "calendar_event_create",
                           {**self.invite(attendees=(OWNER,)), "connection_id": "plain"})
        self.assertEqual("ok", result.status, plain(result.error))
        self.assertEqual(["calendar_event_create"], [operation for operation, _ in self.record.calls])

    def test_a_fastmail_connection_s_own_identities_are_not_guests(self):
        own = (OWNER, ALIAS)
        result = self.call(self.coordinator, "calendar_event_create",
                           {**self.invite(attendees=own), "connection_id": "fastmail"})
        self.assertEqual("ok", result.status, plain(result.error))
        self.assertEqual(["calendar_event_create"], [operation for operation, _ in self.record.calls])
        with_guest = (*own, GUEST)
        self.assertEqual("invite_signoff_required",
                         self.refused(self.coordinator, "calendar_event_create",
                                      {**self.invite(attendees=with_guest), "connection_id": "fastmail"})[0])
        signoff, _ = self.staged({**self.invite(attendees=with_guest), "connection_id": "fastmail",
                                  "organizer": ALIAS, "action": "create"})
        self.assertEqual({"title": (None, "Planning"), "time": (None, WHEN),
                          "people_invited": (None, GUEST), "what_changes": (None, "New event")}, self.card(signoff))
        self.approve(signoff)
        operation, mutation = self.record.calls[-1]
        self.assertEqual("calendar_event_create", operation)
        self.assertEqual(ALIAS, mutation["organizer"])
        self.assertEqual(sorted(with_guest), sorted(mutation["attendees"]))

    def test_responding_to_an_invitation_is_never_held(self):
        self.event(attendees=(OWNER, GUEST))
        result = self.call(self.coordinator, "calendar_event_respond",
                           {"connection_id": "main", "calendar_id": "primary", "event_id": "evt-1",
                            "revision": "2", "response": "accepted", "attendee": GUEST})
        self.assertEqual("ok", result.status, plain(result.error))
        self.assertEqual(["calendar_event_respond"], [operation for operation, _ in self.record.calls])

    # -- the held tool ----------------------------------------------------------------------------------------------
    def test_the_held_tool_stages_one_proposal_with_the_card_the_owner_decides_from(self):
        signoff, _ = self.staged({**self.invite(), "action": "create"})
        self.assertEqual([], self.record.calls)
        detail = self.detail(signoff)
        self.assertEqual(("pending", "Invite people to a calendar event"), (detail["state"], detail["title"]))
        self.assertEqual({"title": (None, "Planning"),
                          "time": (None, WHEN),
                          "people_invited": (None, GUEST),
                          "what_changes": (None, "New event")}, self.card(signoff))

    def test_the_owner_s_approval_makes_the_provider_call_once_with_the_frozen_request_key(self):
        signoff, key = self.staged({**self.invite(), "action": "create"})
        frozen = {resource["resource_type"]: resource["resource_id"]
                  for resource in self.detail(signoff)["preview"]["resources"]}
        applied = self.approve(signoff)
        self.assertEqual("applied", applied["state"])
        self.assertEqual(1, len(self.record.calls))
        operation, mutation = self.record.calls[0]
        self.assertEqual("calendar_event_create", operation)
        self.assertEqual(frozen["calendar_request"], mutation["request_key"])
        self.assertEqual(hashlib.sha256(f"{self.coordinator.principal_id}:{key}".encode()).hexdigest(),
                         mutation["request_key"])
        self.assertEqual(["owner@example.com", "guest@example.com"], mutation["attendees"])
        self.assertNotIn("action", mutation)
        self.assertNotIn("connection_id", mutation)

    def test_the_held_tool_edits_an_event_and_shows_what_changes(self):
        self.event()
        signoff, _ = self.staged({"connection_id": "main", "calendar_id": "primary", "action": "edit",
                                  "event_id": "evt-1", "revision": "2", "changes": {"title": "Planning v2"}})
        self.assertEqual({"title": ("Planning", "Planning v2"),
                          "people_invited": (None, GUEST),
                          "what_changes": (None, "Changed: title")}, self.card(signoff))
        self.approve(signoff)
        self.assertEqual(("calendar_event_update", "evt-1", {"title": "Planning v2"}),
                         (self.record.calls[0][0], self.record.calls[0][1]["event_id"],
                          self.record.calls[0][1]["changes"]))

    def test_the_held_tool_cancels_an_event_with_guests(self):
        self.event()
        signoff, _ = self.staged({"connection_id": "main", "calendar_id": "primary", "action": "cancel",
                                  "event_id": "evt-1", "revision": "2"})
        self.assertEqual({"title": ("Planning", None), "time": (WHEN, None),
                          "people_invited": (None, GUEST),
                          "what_changes": (None, "Cancelled: the invited people are told")}, self.card(signoff))
        self.approve(signoff)
        self.assertEqual("calendar_event_delete", self.record.calls[0][0])

    def test_the_held_tool_stages_and_applies_a_creation_on_a_non_google_connection(self):
        signoff, _ = self.staged({**self.invite(), "connection_id": "plain", "action": "create"})
        self.assertEqual([], self.record.calls)
        self.assertEqual((None, GUEST), self.card(signoff)["people_invited"])
        self.assertEqual("applied", self.approve(signoff)["state"])
        operation, mutation = self.record.calls[0]
        self.assertEqual("calendar_event_create", operation)
        self.assertEqual([OWNER, GUEST], mutation["attendees"])
        self.assertNotIn("action", mutation)
        self.assertEqual(64, len(mutation["request_key"]))

    def test_the_held_tool_edits_an_event_on_a_non_google_connection(self):
        self.event()
        signoff, _ = self.staged({"connection_id": "plain", "calendar_id": "primary", "action": "edit",
                                  "event_id": "evt-1", "revision": "2", "changes": {"title": "Planning v2"}})
        self.assertEqual({"title": ("Planning", "Planning v2"), "people_invited": (None, GUEST),
                          "what_changes": (None, "Changed: title")}, self.card(signoff))
        self.approve(signoff)
        operation, mutation = self.record.calls[0]
        self.assertEqual(("calendar_event_update", "evt-1", "2", {"title": "Planning v2"}),
                         (operation, mutation["event_id"], mutation["revision"], mutation["changes"]))

    def test_the_held_tool_cancels_an_event_on_a_non_google_connection(self):
        self.event()
        signoff, _ = self.staged({"connection_id": "plain", "calendar_id": "primary", "action": "cancel",
                                  "event_id": "evt-1", "revision": "2"})
        self.assertEqual("applied", self.approve(signoff)["state"])
        self.assertEqual(("calendar_event_delete", "evt-1", "2"),
                         (self.record.calls[0][0], self.record.calls[0][1]["event_id"],
                          self.record.calls[0][1]["revision"]))

    def test_the_held_tool_refuses_what_tells_nobody_else(self):
        code, message = self.refused(self.coordinator, invite.INVITE,
                                     {**self.invite(attendees=(OWNER,)), "action": "create"})
        self.assertEqual(("no_invitation", invite.ALONE.format(tool="calendar_event_create")), (code, message))
        self.assertEqual([], self.record.calls)

    def test_the_held_tool_refuses_a_connection_with_no_provider(self):
        code, message = self.refused(self.coordinator, invite.INVITE,
                                     {**self.invite(), "connection_id": "empty", "action": "create"})
        self.assertEqual(("no_invitation", invite.NOT_HELD.format(tool="calendar_event_create")), (code, message))
        self.assertEqual([], self.record.calls)

    def test_the_held_tool_takes_one_shape_at_a_time(self):
        self.assertEqual(("validation_error", "A calendar_event_invite create needs start, end"),
                         self.refused(self.coordinator, invite.INVITE,
                                      {"connection_id": "main", "calendar_id": "primary", "action": "create",
                                       "title": "Planning", "task": "report-work"})[0:2])
        self.assertEqual("validation_error",
                         self.refused(self.coordinator, invite.INVITE,
                                      {**self.invite(), "action": "create", "event_id": "evt-1"})[0])

    # -- a calendar whose guests another provider invites -------------------------------------------------------------
    def test_a_synced_calendar_refuses_the_direct_change_with_the_provider_s_text(self):
        self.assertEqual(("calendar_guests_elsewhere", ELSEWHERE),
                         self.refused(self.coordinator, "calendar_event_create",
                                      {**self.invite(), "connection_id": "fastmail", "calendar_id": "synced"}))
        self.event()
        change = {"connection_id": "fastmail", "calendar_id": "synced", "event_id": "evt-1", "revision": "2",
                  "changes": {"title": "Planning v2"}}
        self.assertEqual(("calendar_guests_elsewhere", ELSEWHERE),
                         self.refused(self.coordinator, "calendar_event_update", change))
        cancel = {"connection_id": "fastmail", "calendar_id": "synced", "event_id": "evt-1", "revision": "2"}
        self.assertEqual(("calendar_guests_elsewhere", ELSEWHERE),
                         self.refused(self.coordinator, "calendar_event_delete", cancel))
        self.assertEqual([], self.record.calls)

    def test_a_synced_calendar_refuses_the_held_tool_before_any_signoff(self):
        self.assertEqual(("calendar_guests_elsewhere", ELSEWHERE),
                         self.refused(self.coordinator, invite.INVITE,
                                      {**self.invite(), "connection_id": "fastmail", "calendar_id": "synced",
                                       "action": "create"}))
        self.event()
        self.assertEqual(("calendar_guests_elsewhere", ELSEWHERE),
                         self.refused(self.coordinator, invite.INVITE,
                                      {"connection_id": "fastmail", "calendar_id": "synced", "action": "edit",
                                       "event_id": "evt-1", "revision": "2", "changes": {"title": "Planning v2"}}))
        self.assertEqual(("calendar_guests_elsewhere", ELSEWHERE),
                         self.refused(self.coordinator, invite.INVITE,
                                      {"connection_id": "fastmail", "calendar_id": "synced", "action": "cancel",
                                       "event_id": "evt-1", "revision": "2"}))
        with self.runtime.database.read() as uow:
            self.assertEqual(0, uow.connection.execute("SELECT COUNT(*) FROM signoffs").fetchone()[0])
        self.assertEqual([], self.record.calls)

    def test_another_calendar_of_that_connection_is_held_as_before(self):
        guest = {**self.invite(), "connection_id": "fastmail"}
        self.assertEqual("invite_signoff_required",
                         self.refused(self.coordinator, "calendar_event_create", guest)[0])
        signoff, _ = self.staged({**guest, "action": "create"})
        self.assertEqual("pending", self.detail(signoff)["state"])
        self.assertEqual([], self.record.calls)

    def test_an_owner_only_change_on_a_synced_calendar_runs_directly(self):
        result = self.call(self.coordinator, "calendar_event_create",
                           {**self.invite(attendees=(OWNER,)), "connection_id": "fastmail",
                            "calendar_id": "synced"})
        self.assertEqual("ok", result.status, plain(result.error))
        self.assertEqual(["calendar_event_create"], [operation for operation, _ in self.record.calls])

    def test_the_owner_s_own_change_on_a_synced_calendar_is_not_refused(self):
        result = self.call(self.owner, "calendar_event_create",
                           {**self.invite(), "connection_id": "fastmail", "calendar_id": "synced"})
        self.assertEqual("ok", result.status, plain(result.error))
        self.assertEqual(["calendar_event_create"], [operation for operation, _ in self.record.calls])

    def test_a_provider_that_cannot_refuse_is_never_asked_or_opened(self):
        self.assertEqual(("invite_signoff_required", invite.HELD),
                         self.refused(self.coordinator, "calendar_event_create",
                                      {**self.invite(), "connection_id": "askless"}))
        signoff, _ = self.staged({**self.invite(), "connection_id": "askless", "action": "create"})
        self.assertEqual("pending", self.detail(signoff)["state"])
        self.assertEqual([], self.record.calls)

    # -- the shipped rule -------------------------------------------------------------------------------------------
    def test_the_rule_is_on_for_every_configured_connection(self):
        for config in ({"provider": "google", "email": OWNER}, {"provider": "fastmail"}, {"provider": "other"},
                       {"provider": "fastmail", "username": OWNER, "identities": [ALIAS]}):
            self.assertTrue(invite.held(config), config)
        for config in (None, {}, {"email": OWNER}):
            self.assertFalse(invite.held(config), config)

    def test_the_shipped_rule_holds_the_tool_for_an_agent(self):
        from qorqut.composition.policy import resolve_operation_policy
        descriptor = self.runtime.registry.get(invite.INVITE)
        self.assertEqual((True, "signoff", "compound", {"mcp"}),
                         (descriptor.supports_signoff, descriptor.default_mode, descriptor.effect_kind,
                          set(descriptor.exposure)))
        self.assertEqual(("signoff", "core_default"), (
            lambda decision: (decision.mode, decision.provenance))(
            resolve_operation_policy(invite.INVITE, {}, {}, self.runtime.registry, role_id="ordubashy",
                                     scope="global")))
        for tool in invite.TOOLS.values():
            self.assertFalse(self.runtime.registry.metadata(tool).supports_signoff)

    def test_only_ordubashy_proposes_an_invitation(self):
        # A worker sends Ordubashy the request; no setting of its own gives it the tool.
        from qorqut.composition.policy import resolve_operation_policy
        for role in ("session", "learning-applier"):
            for overrides in ({}, {invite.INVITE: "allow"}, {invite.INVITE: "signoff"}):
                decision = resolve_operation_policy(invite.INVITE, {}, overrides, self.runtime.registry, role_id=role,
                                                    scope="global")
                self.assertEqual((decision.mode, decision.provenance), ("deny", "owner_sends_ordubashy_only"), role)


if __name__ == "__main__":
    unittest.main()