"""The live snapshot renderer (``expert_agents/snapshot.py``), checked with a fake ``call``.

The answers below match the real handlers:
- ``signoffs_list``: ``qorqut-code/qorqut-operations/qorqut_operations/signoffs/service.py:377`` (``_list_operation``), which
  answers ``{review_scope, review_project_id, items, counts, to_read, next_cursor, updated_cursor, has_more}`` (445-448) with
  rows built by ``_dto`` (256). The MCP route compacts every row to ``SIGNOFF_INDEX_FIELDS``
  (``qorqut-code/app/qorqut/transport/mcp_presentation.py:73``), so a row carries ``review_scope`` and not
  ``review_project_id``.
- ``timeline_get``: ``qorqut-code/app/qorqut/domains/timeline.py:251`` (``get``), which answers
  ``{item, revision, state, text}``; ``state`` is built by
  ``qorqut-code/qorqut-operations/qorqut_operations/timeline/state.py:76`` (``state``): ``goal`` and each ``decisions``
  entry carry ``{id, text, created_at, sequence}``.
- ``tasks_list``: ``qorqut-code/qorqut-operations/qorqut_operations/tasks/operations.py:565`` (``list_tasks``), which
  answers ``{tasks, next_cursor}`` and keeps only the statuses its ``statuses`` filter names (``schema.py:27``). The MCP
  route compacts every row to ``TASK_INDEX_FIELDS`` (``mcp_presentation.py:160``).
"""
import unittest
from datetime import datetime, timedelta, timezone

from qorqut.expert_agents import snapshot

NOW = datetime(2026, 12, 11, 12, 41, tzinfo=timezone.utc)
PROJECTS = [{"id": "alpha", "name": "Alpha"}, {"id": "beta", "name": "Beta"}]
FOOTER = 'Older or fuller: timeline_get(item={"type":"project"|"task","id":...}).'
WAITING_FOOTER = 'Full list: signoffs_list(states=["pending"]); details: signoffs_get(signoff_id).'
NOTHING_WAITING = "Nothing is waiting on you."
NOTHING_DECIDED = "No decision holds now."
OPEN_STATUSES = ["open", "working", "waiting", "blocked"]


def page(*rows, next_cursor=None):
    """One ``signoffs_list`` answer, as the MCP route returns it."""
    return {"review_scope": {"kind": "global"}, "review_project_id": None, "items": list(rows),
            "counts": {"pending": len(rows)}, "to_read": 0, "next_cursor": next_cursor,
            "updated_cursor": "updated-cursor", "has_more": bool(next_cursor)}


def signoff(identity, when, *, title="Review the offer page", category="internal_change", project="alpha",
            input_kind=None):
    """One compact ``signoffs_list`` row for a pending Signoff."""
    row = {"id": identity, "review_scope": {"kind": "project", "project_id": project} if project else {"kind": "global"},
           "state": "pending", "category": category, "title": title, "created_at": when, "actionable": True,
           "attention": {"notify": False, "urgent": False, "blocking": False}}
    if input_kind:
        row["input_kind"] = input_kind
    return row


def decision(identity, when, text):
    return {"id": identity, "text": text, "created_at": when, "sequence": 1}


def timeline(project, *, goal=None, decisions=()):
    """One ``timeline_get`` answer for a Project."""
    item = {"type": "project", "id": project, "project_id": project}
    return {"item": item, "revision": 7,
            "state": {"item": item, "revision": 7, "goal": goal, "decisions": list(decisions), "facts": [],
                      "progress": None, "questions": []},
            "text": f'Project "{project}" — what holds now (revision 7)'}


def task_timeline(project, identity, *, decisions=(), goal=None):
    """One ``timeline_get`` answer for a Task, which names its own project."""
    item = {"type": "task", "id": identity, "project_id": project}
    return {"item": item, "revision": 3,
            "state": {"item": item, "revision": 3, "goal": goal, "decisions": list(decisions), "facts": [],
                      "progress": None, "questions": []},
            "text": f'Task "{identity}" — what holds now (revision 3)'}


def task_page(*rows, next_cursor=None):
    """One ``tasks_list`` answer, as the MCP route presents it."""
    return {"tasks": list(rows), "next_cursor": next_cursor}


def open_task(identity, title, *, project="alpha", status="open", updated=None):
    """One compact ``tasks_list`` row for a Task its Project (or Global) holds."""
    row = {"id": identity, "project_id": project, "revision": 2, "title": title, "status": status, "kind": "task",
           "assignees": [], "workers": [], "unresolved_blockers": []}
    if updated:
        row["updated_at"] = updated
    return row


def asked_task_list(calls, project):
    """The ``tasks_list`` question one scope was read with."""
    return next(arguments for name, arguments in calls.asked
                if name == "tasks_list" and arguments.get("project_id") == project)


class Calls:
    """A fake ``call``: it records each question and answers Signoff pages in order, Task lists by scope and timelines by
    item id. As the real ``tasks_list`` does, it keeps only the statuses the question names."""

    def __init__(self, pages=(), timelines=None, tasks=None):
        self.pages, self.timelines, self.tasks, self.asked = list(pages), dict(timelines or {}), dict(tasks or {}), []

    def __call__(self, name, arguments):
        self.asked.append((name, arguments))
        if name == "signoffs_list":
            answer = self.pages.pop(0) if self.pages else page()
        elif name == "tasks_list":
            answers = self.tasks.get(arguments.get("project_id"))
            answer = answers.pop(0) if answers else task_page()
            if isinstance(answer, dict) and arguments.get("statuses"):
                statuses = set(arguments["statuses"])
                answer = {**answer, "tasks": [row for row in answer.get("tasks", []) if row.get("status") in statuses]}
        else:
            answer = self.timelines[arguments["item"]["id"]]
        if isinstance(answer, Exception):
            raise answer
        return answer


class Snapshot(unittest.TestCase):
    def sections(self, calls, *, projects=PROJECTS, now=NOW):
        return dict(snapshot.render(calls, projects, now))

    # -- section order and absence -------------------------------------------------------------------------------------

    def test_the_two_sections_come_in_order_with_their_titles(self):
        calls = Calls([page(signoff("s1", "2026-12-10T08:00:00Z"))],
                      {"alpha": timeline("alpha"), "beta": timeline("beta")})
        self.assertEqual([title for title, _ in snapshot.render(calls, PROJECTS, NOW)],
                         ["Waiting on you", "Decisions that hold now"])

    def test_a_failed_signoff_read_leaves_the_section_out(self):
        calls = Calls([RuntimeError("unavailable")],
                      {"alpha": timeline("alpha", decisions=[decision("d1", "2026-12-05T08:00:00Z", "Ship it")]),
                       "beta": timeline("beta")})
        sections = self.sections(calls)
        self.assertEqual(list(sections), ["Decisions that hold now"])
        self.assertEqual(sections["Decisions that hold now"].splitlines(), [
            "### Alpha",
            "- 2026-12-05 · Ship it (decision d1)",
            FOOTER])

    def test_every_timeline_failing_leaves_the_section_out(self):
        calls = Calls([page(signoff("s1", "2026-12-10T08:00:00Z"))],
                      {"alpha": RuntimeError("unavailable"), "beta": RuntimeError("unavailable")})
        self.assertEqual(list(self.sections(calls)), ["Waiting on you"])

    # -- section 1: what waits on the owner -------------------------------------------------------------------------

    def test_nothing_waiting_is_exactly_the_sentence(self):
        calls = Calls([page()], {"alpha": timeline("alpha"), "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Waiting on you"], NOTHING_WAITING)

    def test_pending_signoffs_are_lines_newest_first(self):
        calls = Calls([page(signoff("old", "2026-12-01T08:00:00Z"),
                            signoff("new", "2026-12-10T08:00:00Z"),
                            signoff("mid", "2026-12-05T08:00:00Z", category="platform_action", title="Deploy the plugin"))],
                      {"alpha": timeline("alpha"), "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Waiting on you"].splitlines(), [
            "- 2026-12-10 · Alpha · Review the offer page (signoff new; change)",
            "- 2026-12-05 · Alpha · Deploy the plugin (signoff mid; approval)",
            "- 2026-12-01 · Alpha · Review the offer page (signoff old; change)",
            WAITING_FOOTER])

    def test_a_signoff_without_a_project_names_global(self):
        calls = Calls([page(signoff("g1", "2026-12-09T08:00:00Z", project=None),
                            signoff("q1", "2026-12-10T08:00:00Z", category="input_request"))],
                      {"alpha": timeline("alpha"), "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Waiting on you"].splitlines()[:2], [
            "- 2026-12-10 · Alpha · Review the offer page (signoff q1; question)",
            "- 2026-12-09 · Global · Review the offer page (signoff g1; change)"])

    def test_a_signoff_naming_its_project_by_public_id_shows_the_project_name(self):
        # An MCP-presented row carries the project's public id; the block once showed that ID instead of the name.
        projects = [{"id": "alpha", "name": "Alpha", "public_id": "a1b2c3"}, {"id": "beta", "name": "Beta"}]
        calls = Calls([page(signoff("p1", "2026-12-10T08:00:00Z", project="a1b2c3"),
                            signoff("p2", "2026-12-09T08:00:00Z", project="beta"))],
                      {"alpha": timeline("alpha"), "beta": timeline("beta")})
        self.assertEqual(self.sections(calls, projects=projects)["Waiting on you"].splitlines()[:2], [
            "- 2026-12-10 · Alpha · Review the offer page (signoff p1; change)",
            "- 2026-12-09 · Beta · Review the offer page (signoff p2; change)"])

    def test_pages_are_followed_and_the_newest_fifteen_shown(self):
        first = [signoff(f"a{n}", f"2026-12-{n:02d}T08:00:00Z") for n in range(1, 11)]
        second = [signoff(f"b{n}", f"2026-12-{n:02d}T09:00:00Z") for n in range(1, 11)]
        calls = Calls([page(*first, next_cursor="page-2"), page(*second)],
                      {"alpha": timeline("alpha"), "beta": timeline("beta")})
        lines = self.sections(calls)["Waiting on you"].splitlines()
        self.assertEqual(len(lines), 17)  # 15 signoffs, the not-shown count, the footer
        self.assertEqual(lines[0], "- 2026-12-10 · Alpha · Review the offer page (signoff b10; change)")
        self.assertEqual(lines[14], "- 2026-12-03 · Alpha · Review the offer page (signoff b3; change)")
        self.assertEqual(lines[15], "5 more pending not shown.")
        self.assertEqual(lines[16], WAITING_FOOTER)
        self.assertEqual(calls.asked[1],
                         ("signoffs_list", {"scope": "global", "states": ["pending"], "cursor": "page-2"}))

    def test_the_page_bound_stops_reading_and_says_so(self):
        pages = [page(signoff(f"p{index}", "2026-12-10T08:00:00Z"), next_cursor=f"next-{index}")
                 for index in range(10)]
        calls = Calls(pages, {"alpha": timeline("alpha"), "beta": timeline("beta")})
        lines = self.sections(calls)["Waiting on you"].splitlines()
        self.assertEqual(sum(1 for name, _ in calls.asked if name == "signoffs_list"), 10)
        self.assertEqual(lines[-2:], ["More pending not read.", WAITING_FOOTER])
        self.assertFalse(any(line.endswith("more pending not shown.") for line in lines))

    def test_the_row_bound_stops_reading_and_says_so(self):
        rows = [signoff(f"s{index}", "2026-12-10T08:00:00Z") for index in range(100)]
        calls = Calls([page(*rows, next_cursor="more"), page(*rows, next_cursor="more"), page(*rows, next_cursor="more")],
                      {"alpha": timeline("alpha"), "beta": timeline("beta")})
        lines = self.sections(calls)["Waiting on you"].splitlines()
        self.assertEqual(sum(1 for name, _ in calls.asked if name == "signoffs_list"), 3)  # 100 + 100 + 100 rows
        self.assertEqual(lines[-2:], ["More pending not read.", WAITING_FOOTER])

    def test_reports_to_read_are_counted_on_their_own_line(self):
        calls = Calls([page(signoff("r1", "2026-12-10T08:00:00Z", input_kind="acknowledge"),
                            signoff("r2", "2026-12-09T08:00:00Z", input_kind="acknowledge"),
                            signoff("s1", "2026-12-08T08:00:00Z"))],
                      {"alpha": timeline("alpha"), "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Waiting on you"].splitlines(), [
            "- 2026-12-08 · Alpha · Review the offer page (signoff s1; change)",
            "Also 2 reports waiting for you to read.",
            WAITING_FOOTER])

    def test_only_reports_do_not_say_nothing_is_waiting(self):
        calls = Calls([page(signoff("r1", "2026-12-10T08:00:00Z", input_kind="acknowledge"))],
                      {"alpha": timeline("alpha"), "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Waiting on you"].splitlines(), [
            "Also 1 reports waiting for you to read.",
            WAITING_FOOTER])

    def test_reports_do_not_count_toward_the_fifteen(self):
        rows = [signoff(f"r{index}", "2026-12-10T08:00:00Z", input_kind="acknowledge") for index in range(20)]
        calls = Calls([page(*rows, signoff("s1", "2026-12-08T08:00:00Z"))],
                      {"alpha": timeline("alpha"), "beta": timeline("beta")})
        lines = self.sections(calls)["Waiting on you"].splitlines()
        self.assertEqual(len(lines), 3)  # one signoff, the reports, the footer
        self.assertFalse(any("more pending not shown" in line for line in lines))

    def test_long_titles_are_clipped_to_120_characters(self):
        title = ("A title " * 20).strip()
        calls = Calls([page(signoff("s1", "2026-12-10T08:00:00Z", title="A title " * 20))],
                      {"alpha": timeline("alpha"), "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Waiting on you"].splitlines()[0],
                         f"- 2026-12-10 · Alpha · {title[:120]}… (signoff s1; change)")

    # -- section 2: every decision that holds now --------------------------------------------------------------------

    def test_a_decision_from_thirty_days_ago_is_shown(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[
                decision("old", (NOW - timedelta(days=30)).isoformat(), "Thirty days old"),
                decision("older", "2026-01-04T08:00:00Z", "Eleven months old")]),
            "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Alpha",
            "- 2026-11-11 · Thirty days old (decision old)",
            "- 2026-01-04 · Eleven months old (decision older)",
            FOOTER])

    def test_decisions_are_grouped_by_project_and_newest_first_inside_each(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[decision("a1", "2026-12-01T08:00:00Z", "Alpha early"),
                                                  decision("a2", "2026-12-09T08:00:00Z", "Alpha late")]),
            "beta": timeline("beta", decisions=[decision("b1", "2026-12-05T08:00:00Z", "Beta middle")])})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Alpha",
            "- 2026-12-09 · Alpha late (decision a2)",
            "- 2026-12-01 · Alpha early (decision a1)",
            "### Beta",
            "- 2026-12-05 · Beta middle (decision b1)",
            FOOTER])

    def test_a_project_with_nothing_standing_has_no_heading(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[decision("a1", "2026-12-09T08:00:00Z", "Alpha late")]),
            "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Alpha",
            "- 2026-12-09 · Alpha late (decision a1)",
            FOOTER])

    def test_the_goal_comes_first_and_the_project_decisions_newest_first_after_it(self):
        goal = {"id": "g1", "text": "Build a reputation", "created_at": "2026-12-02T23:40:00Z", "sequence": 5}
        calls = Calls([page()], {
            "alpha": timeline("alpha", goal=goal, decisions=[
                decision("d1", "2026-12-05T08:00:00Z", "Ship it"),
                decision("d2", "2026-12-09T08:00:00Z", "Ship it twice")]),
            "beta": timeline("beta", goal={"id": "g0", "text": "An old goal", "created_at": "2025-11-27T12:40:59Z"})})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Alpha",
            "- 2026-12-02 · Goal set: Build a reputation (goal g1)",
            "- 2026-12-09 · Ship it twice (decision d2)",
            "- 2026-12-05 · Ship it (decision d1)",
            "### Beta",
            "- 2025-11-27 · Goal set: An old goal (goal g0)",
            FOOTER])

    def test_an_open_task_decision_is_shown_under_its_project_with_the_task_line(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha"),
            "beta": timeline("beta"),
            "m4kx7p": task_timeline("alpha", "m4kx7p", decisions=[
                decision("t1", "2026-12-08T08:00:00Z", "Send the chair order this week")])},
            {"alpha": [task_page(open_task("m4kx7p", "Oak chairs: send the order now", status="working"))]})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Alpha",
            "#### Oak chairs: send the order now (task m4kx7p)",
            "- 2026-12-08 · Send the chair order this week (decision t1)",
            FOOTER])

    def test_a_done_task_decision_is_not_shown(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha"),
            "beta": timeline("beta"),
            "m4kx7p": task_timeline("alpha", "m4kx7p", decisions=[
                decision("t1", "2026-12-08T08:00:00Z", "Send the chair order this week")])},
            {"alpha": [task_page(open_task("m4kx7p", "Oak chairs: send the order now", status="done"))]})
        body = self.sections(calls)["Decisions that hold now"]
        self.assertEqual(body.splitlines(), [NOTHING_DECIDED])
        self.assertNotIn("m4kx7p", [arguments["item"]["id"] for name, arguments in calls.asked
                                    if name == "timeline_get"])

    def test_the_open_task_list_asks_only_for_the_open_statuses_and_the_snoozed_ones(self):
        calls = Calls([page()], {"alpha": timeline("alpha"), "beta": timeline("beta")})
        self.sections(calls)
        self.assertEqual(asked_task_list(calls, "alpha"),
                         {"scope": "project", "project_id": "alpha", "statuses": OPEN_STATUSES,
                          "snooze_filter": "all", "limit": snapshot.TASK_PAGE})

    def test_a_global_open_task_decision_is_shown_in_the_global_group(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[decision("a1", "2026-12-01T08:00:00Z", "Alpha early")]),
            "beta": timeline("beta"),
            "g7x2": task_timeline(None, "g7x2", decisions=[
                decision("t2", "2026-12-07T08:00:00Z", "Renew the domain")])},
            {None: [task_page(open_task("g7x2", "Renew the domains", project=None))]})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Alpha",
            "- 2026-12-01 · Alpha early (decision a1)",
            "### Global",
            "#### Renew the domains (task g7x2)",
            "- 2026-12-07 · Renew the domain (decision t2)",
            FOOTER])

    def test_a_task_without_a_standing_decision_gets_no_task_line(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha"),
            "beta": timeline("beta"),
            "plain": task_timeline("alpha", "plain")},
            {"alpha": [task_page(open_task("plain", "An untouched Task"))]})
        self.assertEqual(self.sections(calls)["Decisions that hold now"], NOTHING_DECIDED)

    def test_the_goal_and_the_project_decisions_come_before_the_tasks(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", goal={"id": "g1", "text": "Build a reputation", "created_at": "2026-10-01T08:00:00Z"},
                              decisions=[decision("d1", "2026-10-02T08:00:00Z", "Ship it")]),
            "beta": timeline("beta"),
            "task1": task_timeline("alpha", "task1", decisions=[
                decision("t1", "2026-12-09T08:00:00Z", "Newest of all")])},
            {"alpha": [task_page(open_task("task1", "The Task"))]})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Alpha",
            "- 2026-10-01 · Goal set: Build a reputation (goal g1)",
            "- 2026-10-02 · Ship it (decision d1)",
            "#### The Task (task task1)",
            "- 2026-12-09 · Newest of all (decision t1)",
            FOOTER])

    def test_task_timelines_are_read_most_recently_updated_first(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha"),
            "beta": timeline("beta"),
            "old": task_timeline("alpha", "old", decisions=[decision("d-old", "2026-12-01T08:00:00Z", "Old")]),
            "mid": task_timeline("alpha", "mid", decisions=[decision("d-mid", "2026-12-05T08:00:00Z", "Mid")]),
            "new": task_timeline("alpha", "new", decisions=[decision("d-new", "2026-12-09T08:00:00Z", "New")])},
            {"alpha": [task_page(open_task("old", "Old Task", updated="2026-12-01T08:00:00Z"),
                                 open_task("mid", "Mid Task", updated="2026-12-05T08:00:00Z"),
                                 open_task("new", "New Task", updated="2026-12-09T08:00:00Z"))]})
        self.sections(calls)
        self.assertEqual([arguments["item"]["id"] for name, arguments in calls.asked
                          if name == "timeline_get" and arguments["item"]["type"] == "task"],
                         ["new", "mid", "old"])

    def test_at_most_three_hundred_task_timelines_are_read_and_the_rest_are_counted(self):
        rows, timelines = [], {}
        for index in range(snapshot.TASK_TIMELINE_READS + 1):
            identity = f"t{index:03d}"
            rows.append(open_task(identity, f"Task {index}",
                                  updated=(NOW - timedelta(minutes=index)).isoformat()))
            timelines[identity] = task_timeline("alpha", identity)
        calls = Calls([page()], {"alpha": timeline("alpha"), "beta": timeline("beta"), **timelines},
                      {"alpha": [task_page(*rows)]})
        body = self.sections(calls)["Decisions that hold now"]
        read = [arguments["item"]["id"] for name, arguments in calls.asked
                if name == "timeline_get" and arguments["item"]["type"] == "task"]
        self.assertEqual(len(read), snapshot.TASK_TIMELINE_READS)
        self.assertEqual((read[0], read[-1]), ("t000", "t299"))  # the newest Tasks are the ones read
        self.assertEqual(body.splitlines(), [NOTHING_DECIDED, "1 open Tasks not read (cap)"])

    def test_the_body_cap_names_the_projects_left_out(self):
        beta = [decision(f"b{index:02d}", "2026-12-05T08:00:00Z", "x" * 240) for index in range(76)]
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[decision("a1", "2026-12-05T08:00:00Z", "Alpha stays")]),
            "beta": timeline("beta", decisions=beta),
            "g1": task_timeline(None, "g1", decisions=[decision("t1", "2026-12-05T08:00:00Z", "Global")])},
            {None: [task_page(open_task("g1", "A Global Task", project=None))]})
        body = self.sections(calls)["Decisions that hold now"]
        self.assertLessEqual(len(body), snapshot.DECISION_CHARS)
        self.assertIn("### Alpha", body.splitlines())
        self.assertNotIn("### Beta", body.splitlines())
        self.assertNotIn("### Global", body.splitlines())
        self.assertEqual(body.splitlines()[-2:], ["Not shown (size cap): Beta, Global.", FOOTER])

    def test_long_decision_text_is_clipped_and_newlines_collapse(self):
        normalized = "Refurbishment of armchairs: " + "x" * 400
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[
                decision("d1", "2026-12-10T08:00:00Z", "Refurbishment\nof armchairs: " + "x" * 400)]),
            "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Alpha",
            f"- 2026-12-10 · {normalized[:snapshot.DECISION_TEXT_CHARS]}… (decision d1)",
            FOOTER])

    def test_a_failed_task_is_skipped_and_named(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[decision("a1", "2026-12-01T08:00:00Z", "Alpha early")]),
            "beta": timeline("beta"),
            "gone": RuntimeError("unavailable")},
            {"alpha": [task_page(open_task("gone", "An unreadable Task"))]})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Alpha",
            "- 2026-12-01 · Alpha early (decision a1)",
            "Could not read: Alpha: An unreadable Task (task gone).",
            FOOTER])

    def test_a_failed_task_list_is_named_and_the_project_still_shows_its_decisions(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[decision("a1", "2026-12-01T08:00:00Z", "Alpha early")]),
            "beta": timeline("beta")},
            {"alpha": [RuntimeError("unavailable")]})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Alpha",
            "- 2026-12-01 · Alpha early (decision a1)",
            "Could not read: Alpha (Tasks).",
            FOOTER])

    def test_a_failed_project_is_skipped_and_named_last(self):
        calls = Calls([page()], {
            "alpha": RuntimeError("unavailable"),
            "beta": timeline("beta", decisions=[decision("b1", "2026-12-05T08:00:00Z", "Beta middle")])})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Beta",
            "- 2026-12-05 · Beta middle (decision b1)",
            "Could not read: Alpha.",
            FOOTER])

    def test_nothing_standing_says_so(self):
        calls = Calls([page()], {"alpha": timeline("alpha"), "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Decisions that hold now"], NOTHING_DECIDED)

    def test_nothing_standing_names_the_failed_project(self):
        calls = Calls([page()], {
            "alpha": RuntimeError("unavailable"),
            "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(),
                         [NOTHING_DECIDED, "Could not read: Alpha."])

    def test_a_task_list_is_paged_and_every_page_is_read(self):
        first = [open_task(f"p{index}", f"Task {index}") for index in range(snapshot.TASK_PAGE)]
        timelines = {"alpha": timeline("alpha"), "beta": timeline("beta"),
                     **{row["id"]: task_timeline("alpha", row["id"]) for row in first},
                     "two": task_timeline("alpha", "two", decisions=[decision("d2", "2026-12-02T08:00:00Z", "Second")])}
        calls = Calls([page()], timelines,
                      {"alpha": [task_page(*first, next_cursor="page-2"), task_page(open_task("two", "Second Task"))]})
        body = self.sections(calls)["Decisions that hold now"]
        self.assertIn("#### Second Task (task two)", body.splitlines())
        self.assertIn("- 2026-12-02 · Second (decision d2)", body.splitlines())
        questions = [arguments for name, arguments in calls.asked
                     if name == "tasks_list" and arguments.get("project_id") == "alpha"]
        self.assertEqual(questions[1].get("cursor"), "page-2")

    def test_a_page_that_promises_another_but_arrives_short_is_named(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[decision("a1", "2026-12-01T08:00:00Z", "Alpha early")]),
            "beta": timeline("beta"),
            "one": task_timeline("alpha", "one", decisions=[decision("d1", "2026-12-01T08:00:00Z", "First")])},
            {"alpha": [task_page(open_task("one", "First Task"), next_cursor="page-2")]})
        self.assertEqual(self.sections(calls)["Decisions that hold now"].splitlines(), [
            "### Alpha",
            "- 2026-12-01 · Alpha early (decision a1)",
            "Could not read: Alpha (Tasks).",
            FOOTER])

    def test_task_decision_text_is_clipped_without_its_task_line_being_clipped_away(self):
        title = "A Task title " * 20
        calls = Calls([page()], {
            "alpha": timeline("alpha"),
            "beta": timeline("beta"),
            "one": task_timeline("alpha", "one", decisions=[decision("d1", "2026-12-01T08:00:00Z", "x" * 400)])},
            {"alpha": [task_page(open_task("one", title.strip()))]})
        lines = self.sections(calls)["Decisions that hold now"].splitlines()
        self.assertEqual(lines[0], "### Alpha")
        self.assertEqual(lines[1], f"#### {title.strip()[:snapshot.TASK_TITLE_CHARS]}… (task one)")
        self.assertEqual(lines[2], f"- 2026-12-01 · {'x' * snapshot.DECISION_TEXT_CHARS}… (decision d1)")


if __name__ == "__main__":
    unittest.main()