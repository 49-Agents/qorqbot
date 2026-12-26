"""The Project page of ``project_briefing``: every open Task in order, what recurs, what no Task row shows, one line per
subproject, what did not fit, and only what the caller may read. Invented data only."""
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import InvocationOptions, PolicyDecision, new_id, plain
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.tasks import TaskOperations

from qorqut.domains import project_briefing
from qorqut.domains.project_briefing import ProjectBriefing
from qorqut.domains.timeline import Timeline
from qorqut.schedules.operations import ScheduleOperations
from qorqut.signoffs.ports import HostInputSources

sys.path.insert(0, str(Path(__file__).resolve().parent))
from private_thread_runtime import build_runtime, invoke  # noqa: E402
from test_task_change_records import ports  # noqa: E402

NOW = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
# A Task is parked against the real clock of the Task reads, so "later" is far off.
STAMP, LATER = "2026-11-10T12:00:00.000000Z", "2099-12-05T12:00:00.000000Z"


class PageCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = runtime = build_runtime(Path(temporary.name).resolve())
        self.addCleanup(runtime.database.close)
        app = self.app = runtime.application
        registry = runtime.registry = app.registry
        # A card can be what a Task waits on, as in the service.
        runtime.signoffs.ports = replace(runtime.signoffs.ports, sources=HostInputSources())
        # The fixture's stand-in gives way to the real Task reads.
        registry._descriptors.pop("tasks_get")
        noop = lambda *a, **k: None
        items = ItemResolver(app, [ItemContribution("test", ("task",), NS(
            resource=noop, resolve=noop, relationship_item=noop, fingerprint=noop))], candidates=NS(candidates=lambda *a: ()))
        for descriptor in TaskOperations(app, items, ports=ports()).descriptors():
            registry.register(descriptor)
        Timeline(NS(application=app, registry=registry)).register()
        runtime.script_service = NS(view=lambda *a: {})
        ScheduleOperations(runtime, runs=NS(engine=None, zone="UTC")).register()
        self.sessions = []
        registry.register(OperationDescriptor("sessions_list", schema({"state": {"type": "string"}}), effect_kind="read",
            scope_kinds=frozenset({"global"}), global_capability="read_global_context", supports_signoff=False,
            resolve_namespace=lambda ctx, args: "global", read=lambda ctx, args, options, uow: {"sessions": self.sessions}))
        registry.register(OperationDescriptor("jobs_get", schema({"job_id": {"type": "string"}}), effect_kind="read",
            supports_signoff=False, read=lambda ctx, args, options, uow: {}))
        ProjectBriefing(app, clock=lambda: NOW).register(registry)
        app.policy.agent_resolver = NS(require_agentic_view=lambda: NS(runtime_instructions=lambda: NS(render=lambda key: "Note")))
        self.denied = set()
        allow = app.policy.resolve
        app.policy.resolve = lambda ctx, descriptor, targets, uow: (
            PolicyDecision("deny", "test") if (descriptor.name, ctx.project_id) in self.denied
            else allow(ctx, descriptor, targets, uow))
        self.shop, self.web, self.other = new_id(), new_id(), new_id()
        with runtime.database.transaction() as uow:
            for identity, name, parent in ((self.shop, "Shop", None), (self.web, "Web", self.shop), (self.other, "Other", None)):
                uow.repository("projects").insert({"id": identity, "slug": name.lower(), "name": name, "parent_id": parent,
                                                   "workspace": name.lower()})
        everything = frozenset({self.shop, self.web, self.other})
        self.owner = runtime.owner.principal_id
        self.owner_ctx = replace(runtime.owner, allowed_project_ids=everything)
        self.ordubashy = replace(runtime.coordinator, allowed_project_ids=everything)

    # -- fixtures --------------------------------------------------------------------------------------------------

    def task(self, title, *, project=None, status="open", line=None, step=None, **columns):
        identity, project = new_id(), project or self.shop
        with self.runtime.database.transaction() as uow:
            uow.repository("tasks", project_id=project).insert({"id": identity, "title": title, "status": status,
                "created_by": self.owner, "created_at": STAMP, "updated_at": STAMP,
                "fields_json": {"$task": {"status_line": line, "next_step": step}}, **columns})
        return identity

    def sql(self, statement, *values):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(statement, values)

    def blocks(self, blocker, blocked):
        self.sql("INSERT INTO relationships(project_id,id,from_type,from_id,to_type,to_id,role,created_at,updated_at) "
                 "VALUES(?,?,'task',?,'task',?,'blocked_by',?,?)", self.shop, new_id(), blocked, blocker, STAMP, STAMP)

    def question(self, title, *, about=None):
        """A pending question card in the shop; ``about`` is the Task it makes wait for the owner."""
        result = self.app.invoke(self.owner_ctx.select_project(self.shop), "signoffs_input_create",
            {"scope": "project", "request_key": new_id(), "form": {"title": title, "explanation": "Which one?",
             "kind": "question", "selection_mode": "none"}}, InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(result.status, "ok", result.error)
        identity = result.data["signoff"]["id"]
        if about:
            self.sql("INSERT INTO signoff_source_links(id,signoff_id,source_type,source_id,source_project_id,source_namespace,"
                     "created_by,created_at) VALUES(?,?,'task',?,?,?,?,?)", new_id(), identity, about, self.shop,
                     "project:" + self.shop, self.owner, STAMP)
        return identity

    def schedule(self, name, kind="session", *, project=None, ref=None, status="active", reason=None, when=None):
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.repository("schedules", project_id=project).insert({
                "id": identity, "scope": "project" if project else "global", "project_id": project, "name": name,
                "created_by": self.owner, "created_at": STAMP, "updated_by": self.owner, "updated_at": STAMP,
                "when_json": when or {"kind": "cron", "cron": "0 8 * * *", "timezone": "UTC"}, "occurrence_count": 0,
                "next_at": None if status == "paused" else "2026-11-21T08:00:00.000000Z", "last_slot": None,
                "action_kind": kind, "action_ref_json": ref or {"title": name, "type": "general", "brief": "Do it."},
                "status": status, "paused_reason": reason, "paused_by": None, "approval_json": None, "legacy_ref": None})
        return identity

    def entry(self, sequence, kind, text):
        self.sql("INSERT INTO timeline_entries(id,item_type,item_id,project_id,sequence,action,kind,text,created_by,created_at) "
                 "VALUES(?,'project',?,?,?,'add',?,?,?,?)", new_id()[:8], self.shop, self.shop, sequence, kind, text, self.owner,
                 f"2026-11-{10 + sequence:02d}T12:00:00.000000Z")

    def page(self, *, ctx=None, project=None, **args):
        result = self.app.invoke((ctx or self.ordubashy).select_project(project or self.shop), "project_briefing", args,
                                 InvocationOptions())
        self.assertEqual(result.status, "ok", result.error)
        return plain(result.data)

    @staticmethod
    def titles(page, group):
        return [task["title"] for task in page["tasks"].get(group, [])]


class TaskListTests(PageCase):
    def test_every_open_task_is_listed_by_who_has_to_move(self):
        asked = self.task("Choose the price")
        card = self.question("Which price?", about=asked)
        loose = self.question("May I order labels?")
        self.task("Sign the lease", worker_ids_json=[self.owner])
        blocker = self.task("Print the labels", status="working", line="Printer chosen", step="Send the file",
                            due="2026-11-25")
        self.blocks(blocker, self.task("Ship the boxes"))
        self.task("Spring sale", snoozed_until=LATER, worker_ids_json=[self.owner])
        self.task("Supplier answer", status="waiting", due="2026-11-22")
        self.task("Old idea", status="cancelled")
        self.sessions = [{"title": "Label run", "task_ids": [blocker]}]

        page = self.page()

        self.assertEqual(page["tasks"]["open"], 6)
        self.assertEqual(sorted(self.titles(page, "needs_owner")), ["Choose the price", "Sign the lease"])
        self.assertEqual(self.titles(page, "blocked"), ["Ship the boxes"])
        self.assertEqual(self.titles(page, "active"), ["Print the labels"])
        # A parked Task waits even when it is the owner's, and the waiting ones stand by date.
        self.assertEqual(self.titles(page, "waiting"), ["Supplier answer", "Spring sale"])
        printing = page["tasks"]["active"][0]
        self.assertEqual((printing["status"], printing["status_line"], printing["next_step"], printing["due"],
                          printing["sessions"]), ("working", "Printer chosen", "Send the file", "2026-11-25", ["Label run"]))
        self.assertEqual(page["tasks"]["waiting"][1]["wake"], "2099-12-05")
        self.assertEqual([row["title"] for row in page["tasks"]["blocked"][0]["blocked_by"]], ["Print the labels"])
        # The card a Task row stands for is not listed again; the other one is nowhere else.
        self.assertEqual([row["id"] for row in page["cards"]], [loose])
        self.assertNotIn(card, json.dumps(page["cards"]))
        self.assertNotIn("Old idea", json.dumps(page))

    def test_what_does_not_fit_is_counted_and_can_be_read(self):
        for number in range(30):
            self.task(f"Task {number:02d}", line="x" * 190)
        whole = self.page()
        self.assertNotIn("not_shown", whole)
        with patch.object(project_briefing, "PAGE_CHARACTERS", 4000):
            first = self.page()
            shown = self.titles(first, "active")
            self.assertEqual(first["tasks"]["open"], 30)
            self.assertEqual(first["not_shown"]["open_tasks"], 30 - len(shown))
            self.assertIn(f"skip_tasks={len(shown)}", first["not_shown"]["how"])
            seen = list(shown)
            while len(seen) < 30:
                more = self.page(skip_tasks=len(seen))
                self.assertNotIn("holds", more)
                seen += self.titles(more, "active")
        self.assertEqual(seen, self.titles(whole, "active"))


class OtherSectionTests(PageCase):
    def test_what_holds_and_what_finished(self):
        self.entry(1, "goal", "Sell in two towns")
        self.entry(2, "progress", "Stall booked")
        self.entry(3, "decision", "Cash only")
        self.entry(4, "progress", "Labels printed")
        self.task("Buy the table", status="done", latest_completed_at="2026-11-18T12:00:00.000000Z")

        page = self.page()

        self.assertEqual(page["holds"], {"goal": {"date": "2026-11-11", "text": "Sell in two towns"},
            "decisions": [{"date": "2026-11-13", "text": "Cash only"}],
            "latest": {"date": "2026-11-14", "text": "Labels printed"}})
        self.assertEqual([(row["title"], row["date"]) for row in page["finished"]["latest"]], [("Buy the table", "2026-11-18")])
        self.assertNotIn("failed", page)

    def test_recurring_work_is_only_what_names_the_project_or_its_tasks(self):
        mine, theirs = self.task("Find partners"), self.task("Elsewhere", project=self.other)
        search = {"title": "Partner search", "type": "general", "brief": "Search."}
        self.schedule("Partner search", ref={**search, "task_ids": [mine]})
        self.schedule("Their search", ref={**search, "task_ids": [theirs]})
        self.schedule("Named nothing")
        nightly = self.schedule("Nightly count", "script", project=self.shop, ref={"program": "count"})
        self.schedule("Sent once", "message", project=self.shop, ref={"broadcast_id": new_id()}, status="paused",
                      reason="finished")
        for routine, namespace, state in ((nightly, self.shop, "failed"), (new_id(), "global", "failed"),
                                          (new_id(), "global", "succeeded")):
            self.sql("INSERT INTO routines(namespace,project_id,id,name,scope,target,job_kind,arguments_json,timeout_seconds,"
                     "created_at) VALUES(?,NULL,?,'Backup','global','','backup','{}',60,?)", namespace, routine, STAMP)
            self.sql("INSERT INTO routine_runs(id,namespace,routine_id,project_id,trigger,state,started_at,result_json,"
                     "created_at,updated_at) VALUES(?,?,?,?,'schedule',?,?,?,?,?)", new_id(), namespace, routine, self.shop, state,
                     "2026-11-19T06:00:00.000000Z", json.dumps({"definition": {"name": "Backup"}}), STAMP, STAMP)
        for identity in (new_id(), new_id()):
            self.sql("INSERT INTO jobs(id,project_id,target_namespace,kind,principal_id,arguments_json,dedupe_key,state,"
                     "error_json,created_at,updated_at) VALUES(?,?,?,'mail_sync',?,'{}',?,'failed',?,?,?)", identity, self.shop,
                     "project:" + self.shop, self.owner, identity, json.dumps({"code": "timeout"}), STAMP,
                     "2026-11-19T06:00:00.000000Z")

        page = self.page()

        items = {item["name"]: item for item in page["recurring"]["items"]}
        self.assertEqual(sorted(items), ["Nightly count", "Partner search"])
        self.assertEqual(items["Partner search"]["task_ids"], [mine])
        self.assertEqual(items["Partner search"]["when"], "cron 0 8 * * * UTC")
        self.assertEqual(items["Nightly count"]["last_run"], "failed 2026-11-19")
        self.assertTrue(page["recurring"]["unlinked"].startswith("1 other active schedules"), page["recurring"])
        self.assertEqual(page["failed"]["shared_routines"], [{"name": "Backup", "last_run": "2026-11-19"}])
        self.assertEqual([(row["kind"], row["error"], row["count"]) for row in page["failed"]["jobs"]],
                         [("mail_sync", "timeout", 2)])

    def test_a_subproject_is_one_line_of_counts(self):
        self.task("Draft the front page", project=self.web, worker_ids_json=[self.owner])
        self.task("Register the address", project=self.web, status="blocked")
        self.task("Pick colours", project=self.web, status="done", latest_completed_at="2026-11-17T12:00:00.000000Z")

        page = self.page()

        self.assertEqual(page["subprojects"], [{"id": self.web, "name": "Web", "open": 2, "blocked": 1, "needs_owner": 1,
            "latest_finished": {"title": "Pick colours", "date": "2026-11-17"}}])
        self.assertNotIn("Draft the front page", json.dumps(page))

    def test_the_page_shows_nothing_the_caller_may_not_read(self):
        self.task("Draft the front page", project=self.web)
        self.task("Count the stock")
        self.schedule("Stock count", ref={"title": "Stock count", "type": "general", "brief": "Count.", "task_ids": []})
        self.entry(1, "goal", "Sell in two towns")
        self.question("A card of the shop")
        self.denied = {("tasks_list", self.web), ("timeline_get", self.shop), ("signoffs_list", self.shop)}
        worker = replace(self.runtime.worker, allowed_project_ids=frozenset({self.shop, self.web}))

        page = self.page(ctx=worker)

        # Neither the unread subproject, the timeline, the cards nor the schedules of another role.
        self.assertEqual(page["unavailable"].keys() & {"holds", "cards", "recurring"}, {"holds", "cards", "recurring"})
        shown = json.dumps(page)
        for hidden in ("Web", "Draft the front page", "Sell in two towns", "A card of the shop", "Stock count"):
            self.assertNotIn(hidden, shown)
        self.assertEqual(self.titles(page, "active"), ["Count the stock"])
        self.denied = {("tasks_list", self.shop)}
        unread = self.page(ctx=worker)
        self.assertEqual(unread["unavailable"]["tasks"], "policy_denied")
        self.assertNotIn("Count the stock", json.dumps(unread))


if __name__ == "__main__":
    unittest.main()
