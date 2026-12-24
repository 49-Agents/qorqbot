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
"""
import unittest
from datetime import datetime, timezone

from qorqut.expert_agents import snapshot

NOW = datetime(2026, 12, 11, 12, 41, tzinfo=timezone.utc)
PROJECTS = [{"id": "alpha", "name": "Alpha"}, {"id": "beta", "name": "Beta"}]
FOOTER = 'Older or fuller: timeline_get(item={"type":"project","id":...}).'
WAITING_FOOTER = 'Full list: signoffs_list(states=["pending"]); details: signoffs_get(signoff_id).'
NOTHING_WAITING = "Nothing is waiting on you."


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


class Calls:
    """A fake ``call``: it records each question and answers pages in order and timelines by project id."""

    def __init__(self, pages=(), timelines=None):
        self.pages, self.timelines, self.asked = list(pages), dict(timelines or {}), []

    def __call__(self, name, arguments):
        self.asked.append((name, arguments))
        if name == "signoffs_list":
            answer = self.pages.pop(0) if self.pages else page()
            if isinstance(answer, Exception):
                raise answer
            return answer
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
                         ["Waiting on you", "Recent decisions (last 14 days)"])

    def test_a_failed_signoff_read_leaves_the_section_out(self):
        calls = Calls([RuntimeError("unavailable")],
                      {"alpha": timeline("alpha", decisions=[decision("d1", "2026-12-05T08:00:00Z", "Ship it")]),
                       "beta": timeline("beta")})
        sections = self.sections(calls)
        self.assertEqual(list(sections), ["Recent decisions (last 14 days)"])
        self.assertEqual(sections["Recent decisions (last 14 days)"].splitlines(), [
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

    # -- section 2: the last 14 days of project decisions ------------------------------------------------------------

    def test_decisions_are_kept_for_exactly_fourteen_days(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[
                decision("inside", "2026-11-27T12:41:00Z", "Exactly fourteen days old"),
                decision("outside", "2026-11-27T12:40:59Z", "One second too old"),
                decision("future", "2026-12-11T12:41:01Z", "Later than the open")]),
            "beta": timeline("beta")})
        body = self.sections(calls)["Recent decisions (last 14 days)"]
        self.assertIn("Exactly fourteen days old (decision inside)", body)
        self.assertNotIn("One second too old", body)
        self.assertNotIn("Later than the open", body)

    def test_decisions_are_grouped_by_project_and_newest_first_inside_each(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[decision("a1", "2026-12-01T08:00:00Z", "Alpha early"),
                                                  decision("a2", "2026-12-09T08:00:00Z", "Alpha late")]),
            "beta": timeline("beta", decisions=[decision("b1", "2026-12-05T08:00:00Z", "Beta middle")])})
        self.assertEqual(self.sections(calls)["Recent decisions (last 14 days)"].splitlines(), [
            "### Alpha",
            "- 2026-12-09 · Alpha late (decision a2)",
            "- 2026-12-01 · Alpha early (decision a1)",
            "### Beta",
            "- 2026-12-05 · Beta middle (decision b1)",
            FOOTER])

    def test_a_project_with_nothing_in_the_window_has_no_heading(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[decision("a1", "2026-12-09T08:00:00Z", "Alpha late")]),
            "beta": timeline("beta", decisions=[decision("old", "2026-11-01T08:00:00Z", "Beta old")])})
        self.assertEqual(self.sections(calls)["Recent decisions (last 14 days)"].splitlines(), [
            "### Alpha",
            "- 2026-12-09 · Alpha late (decision a1)",
            FOOTER])

    def test_the_goal_is_kept_only_inside_the_window(self):
        goal = {"id": "g1", "text": "Build a reputation", "created_at": "2026-12-02T23:40:00Z", "sequence": 5}
        old = {"id": "g0", "text": "Old goal", "created_at": "2026-11-27T12:40:59Z", "sequence": 3}
        calls = Calls([page()], {
            "alpha": timeline("alpha", goal=goal, decisions=[decision("d1", "2026-12-05T08:00:00Z", "Ship it")]),
            "beta": timeline("beta", goal=old)})
        self.assertEqual(self.sections(calls)["Recent decisions (last 14 days)"].splitlines(), [
            "### Alpha",
            "- 2026-12-05 · Ship it (decision d1)",
            "- 2026-12-02 · Goal set: Build a reputation (goal g1)",
            FOOTER])

    def test_at_most_five_lines_per_project_and_the_rest_are_counted(self):
        alpha = [decision(f"a{index:02d}", "2026-12-10T08:00:00Z", f"Alpha {index}") for index in range(8)]
        beta = [decision(f"b{index:02d}", "2026-12-09T08:00:00Z", f"Beta {index}") for index in range(3)]
        calls = Calls([page()], {"alpha": timeline("alpha", decisions=alpha),
                                 "beta": timeline("beta", decisions=beta)})
        lines = self.sections(calls)["Recent decisions (last 14 days)"].splitlines()
        self.assertEqual(lines, [
            "### Alpha",
            "- 2026-12-10 · Alpha 0 (decision a00)",
            "- 2026-12-10 · Alpha 1 (decision a01)",
            "- 2026-12-10 · Alpha 2 (decision a02)",
            "- 2026-12-10 · Alpha 3 (decision a03)",
            "- 2026-12-10 · Alpha 4 (decision a04)",
            "3 more in this window.",
            "### Beta",
            "- 2026-12-09 · Beta 0 (decision b00)",
            "- 2026-12-09 · Beta 1 (decision b01)",
            "- 2026-12-09 · Beta 2 (decision b02)",
            FOOTER])

    def test_at_most_eighty_decision_lines_and_the_projects_that_do_not_fit_are_named(self):
        projects = [{"id": f"p{index:02d}", "name": f"Project {index:02d}"} for index in range(17)]
        timelines = {project["id"]: timeline(project["id"], decisions=[
            decision(f"{project['id']}-{line}", "2026-12-10T08:00:00Z", f"{project['name']} decision {line}")
            for line in range(snapshot.PER_PROJECT)]) for project in projects}
        calls = Calls([page()], timelines)
        body = dict(snapshot.render(calls, projects, NOW))["Recent decisions (last 14 days)"]
        lines = body.splitlines()
        self.assertEqual(sum(1 for line in lines if line.startswith("- ")), snapshot.DECISION_LINES)
        self.assertEqual(lines[-2:], ["Not shown (cap): Project 16.", FOOTER])
        self.assertIn("### Project 15", lines)
        self.assertNotIn("### Project 16", lines)

    def test_long_decision_text_is_clipped_and_newlines_collapse(self):
        normalized = "Refurbishment of armchairs: " + "x" * 400
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[
                decision("d1", "2026-12-10T08:00:00Z", "Refurbishment\nof armchairs: " + "x" * 400)]),
            "beta": timeline("beta")})
        lines = self.sections(calls)["Recent decisions (last 14 days)"].splitlines()
        self.assertEqual(lines, [
            "### Alpha",
            f"- 2026-12-10 · {normalized[:snapshot.DECISION_TEXT_CHARS]}… (decision d1)",
            FOOTER])

    def test_a_failed_project_is_skipped_and_named_last(self):
        calls = Calls([page()], {
            "alpha": RuntimeError("unavailable"),
            "beta": timeline("beta", decisions=[decision("b1", "2026-12-05T08:00:00Z", "Beta middle")])})
        self.assertEqual(self.sections(calls)["Recent decisions (last 14 days)"].splitlines(), [
            "### Beta",
            "- 2026-12-05 · Beta middle (decision b1)",
            "Could not read: Alpha.",
            FOOTER])

    def test_no_decisions_in_the_window_says_so(self):
        calls = Calls([page()], {
            "alpha": timeline("alpha", decisions=[decision("old", "2026-11-01T08:00:00Z", "Old")]),
            "beta": timeline("beta")})
        self.assertEqual(self.sections(calls)["Recent decisions (last 14 days)"],
                         "No project decisions were recorded in the last 14 days.")

    def test_no_decisions_in_the_window_names_the_failed_project(self):
        calls = Calls([page()], {
            "alpha": RuntimeError("unavailable"),
            "beta": timeline("beta", decisions=[decision("old", "2026-11-01T08:00:00Z", "Old")])})
        self.assertEqual(self.sections(calls)["Recent decisions (last 14 days)"].splitlines(),
                         ["No project decisions were recorded in the last 14 days.", "Could not read: Alpha."])


if __name__ == "__main__":
    unittest.main()