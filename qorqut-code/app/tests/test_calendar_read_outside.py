"""A calendar read's provider calls run with the database unit closed, and answer what the read handler answers.

The engine keeps its read unit open while a read handler runs, so a calendar read used to hold a pooled connection for
its provider calls. These tests wrap the real ``Database`` and count the units open at any moment; the fake provider
records how many were open when each of its methods ran. Nothing here contacts Google, Fastmail or any network.
"""
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, InvocationContext, InvocationOptions, Principal, new_id, plain

from qorqut.calendar.operations import CAPABILITY, CalendarOperations

from private_thread_runtime import build_runtime

# ``gone`` names a provider no extension supplies, so the list reports it per connection and goes on.
CONNECTIONS = {"main": {"provider": "test"}, "gone": {"provider": "absent"}}
START, END = "2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00"
LIST, EVENTS, GET = "calendar_calendars_list", "calendar_events_list", "calendar_event_get"


class CountedDatabase:
    """The real ``Database``, counting the units that are open at any moment.

    Every call goes to the real object: only the two ways a unit opens are wrapped, so a test can ask how many units
    were open while a provider call ran."""

    def __init__(self, database):
        self.database = database
        self.open_units = 0

    def __getattr__(self, name):
        return getattr(self.database, name)

    @contextmanager
    def _counted(self, unit):
        with unit as uow:
            self.open_units += 1
            try:
                yield uow
            finally:
                self.open_units -= 1

    def read(self, **options):
        return self._counted(self.database.read(**options))

    def transaction(self, **options):
        return self._counted(self.database.transaction(**options))


def provider(answer, counting):
    """A calendar provider answering from made-up data; each answer records the units open while it ran."""
    calls = answer

    class Fake:
        def __init__(self, connection_id, config, *, transport=None):
            self.connection_id = connection_id

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def calendars(self):
            calls.append(("calendars", counting.open_units))
            return [{"connection_id": self.connection_id, "id": "primary", "name": "Main", "provider": "test"}]

        def events(self, arguments):
            calls.append(("events", counting.open_units))
            return {"events": [{"id": "event-1", "calendar_id": arguments["calendar_id"]}], "next_cursor": "cursor-2"}

        def get(self, calendar_id, event_id):
            calls.append(("get", counting.open_units))
            return {"event_id": event_id, "calendar_id": calendar_id, "revision": "3"}
    return {"test": Fake}


class CalendarReadOutsideTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.database = runtime.database
        self.addCleanup(self.database.close)
        self.counting = counting = CountedDatabase(self.database)
        runtime.database = counting
        runtime.application.database = counting
        runtime.registry = runtime.application.registry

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
        self.arguments = {"connection_id": "main", "calendar_id": "primary", "start": START, "end": END}
        self.event = {"connection_id": "main", "calendar_id": "primary", "event_id": "event-1"}
        self.calls = []
        self.calendar = CalendarOperations(runtime, config=CONNECTIONS,
                                           providers=provider(self.calls, counting)).register()

    def grant(self, agent_id, capabilities):
        with self.database.transaction() as uow:
            row = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
            data = json.loads(row[0])
            data["scope"]["global_capabilities"] = sorted(capabilities)
            uow.connection.execute("UPDATE agent_profiles SET profile_json=? WHERE agent_id=?",
                                   (json.dumps(data), agent_id))

    def call(self, ctx, operation, arguments=None):
        return self.runtime.application.invoke(ctx, operation, arguments or {},
                                               InvocationOptions(idempotency_key=new_id()))

    def test_no_calendar_read_calls_its_provider_with_a_database_unit_open(self):
        listed = self.call(self.owner, LIST)
        self.assertEqual("ok", listed.status, plain(listed.error))
        events = self.call(self.owner, EVENTS, self.arguments)
        self.assertEqual("ok", events.status, plain(events.error))
        fetched = self.call(self.owner, GET, self.event)
        self.assertEqual("ok", fetched.status, plain(fetched.error))
        self.assertEqual([("calendars", 0), ("events", 0), ("get", 0)], self.calls)

    def test_the_outside_handler_answers_what_the_read_handler_answers(self):
        with self.database.read() as uow:
            before = self.calendar.read(self.owner, {}, uow, LIST)
        self.assertEqual(self.calendar.read_outside(self.owner, {}, LIST), before)
        self.assertEqual((before["configured"], [row["connection_id"] for row in before["calendars"]],
                          [(row["connection_id"], row["code"]) for row in before["errors"]]),
                         (True, ["main"], [("gone", "provider_unavailable")]))

        with self.database.read() as uow:
            before = self.calendar.read(self.owner, self.arguments, uow, EVENTS)
        self.assertEqual(self.calendar.read_outside(self.owner, self.arguments, EVENTS), before)
        self.assertEqual(([event["id"] for event in before["events"]], before["next_cursor"]), (["event-1"], "cursor-2"))

        fetched = self.event
        with self.database.read() as uow:
            before = self.calendar.read(self.owner, fetched, uow, GET)
        self.assertEqual(self.calendar.read_outside(self.owner, fetched, GET), before)
        self.assertEqual(before["event"]["event_id"], "event-1")

        empty = CalendarOperations(self.runtime, config={}, providers=provider(self.calls, self.counting))
        with self.database.read() as uow:
            before = empty.read(self.owner, {}, uow, LIST)
        self.assertEqual(empty.read_outside(self.owner, {}, LIST), before)
        self.assertEqual(before, {"calendars": [], "errors": [], "configured": False})

    def test_a_caller_who_may_not_use_the_calendar_is_refused_as_before(self):
        stranger_id = new_id()
        with self.database.transaction() as uow:
            uow.repository("principals").insert({"id": stranger_id, "kind": "human", "display_name": "stranger"})
            uow.connection.execute("UPDATE agent_profiles SET status='inactive', profile_json=json_set(profile_json,"
                                   "'$.status','inactive') WHERE agent_id=?", (self.worker.principal_id,))
        stranger = InvocationContext(Principal(stranger_id, "human"), source="dashboard",
                                     global_capabilities={CAPABILITY})
        no_grant = replace(self.coordinator, global_capabilities=frozenset())
        for ctx in (stranger, no_grant, self.worker):
            with self.database.read() as uow:
                with self.assertRaises(DomainError) as refused_read:
                    self.calendar.read(ctx, {}, uow, LIST)
            with self.assertRaises(DomainError) as refused_outside:
                self.calendar.read_outside(ctx, {}, LIST)
            self.assertEqual((refused_outside.exception.code, refused_outside.exception.message),
                             (refused_read.exception.code, refused_read.exception.message))
        # A caller who reaches the operation through the engine gets the same failure result.
        result = self.call(stranger, LIST)
        self.assertEqual((result.status, plain(result.error)["code"]), ("error", "forbidden"))
        self.assertEqual(self.calls, [])

    def test_a_read_without_the_outside_handler_still_runs_inside_the_unit(self):
        self.runtime.application.registry.register(OperationDescriptor(
            "unit_guard_read", schema(), effect_kind="read", supports_signoff=False, scope_kinds={"global"},
            global_capability=CAPABILITY, resolve_namespace=lambda context, arguments: "global",
            read=lambda context, arguments, options, uow: {"open_units": self.counting.open_units}))
        result = self.call(self.owner, "unit_guard_read")
        self.assertEqual("ok", result.status, plain(result.error))
        self.assertEqual(plain(result.data), {"open_units": 1})


if __name__ == "__main__":
    unittest.main()