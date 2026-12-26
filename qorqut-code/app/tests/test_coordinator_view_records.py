"""Records, as Ordubashy in person is shown them: a copy the answer already holds is named, and nothing is lost with it."""
import copy
import json
import unittest

from qorqut.transport import coordinator_view
from qorqut.transport.coordinator_view import records

FULL = {"signoff_id": "card23", "response_detail": "full"}


def card(**changes):
    """A full read of an answered card whose draft nobody changed."""
    draft = {"revision": 0, "values": {"subject": "Spring offer", "body": "Dear all,\nwe open at 9."},
             "created_by": "agent2", "created_at": "2026-12-22T09:00:00Z"}
    signoff = {
        "id": "card23", "proposer_principal_id": "agent2", "created_at": "2026-12-22T09:00:00Z", "payload_hash": "ab12",
        "proposal_revision": 1, "status_revision": 2, "state": "answered",
        "input": {"kind": "draft_review", "draft_fields": [
            {"id": "subject", "label": "Subject", "multiline": False, "value": "Spring offer"},
            {"id": "body", "label": "Body", "value": "Dear all,\nwe open at 9."}]},
        "decision": {"draft_answer": "reject", "draft_revision": 0, "notes": "Say ten.",
                     "draft_values": {"body": "Dear all,\nwe open at 9.", "subject": "Spring offer"}},
        "draft_review": draft, "draft_history": {"items": [copy.deepcopy(draft)], "next_before": None}}
    signoff.update(changes)
    return {"status": "ok", "data": {"signoff": signoff}}


def card_again(shorter):
    value = copy.deepcopy(shorter)
    signoff = value["data"]["signoff"]
    assert signoff["draft_review"].pop("values_from") == records.DRAFT_FROM
    signoff["draft_review"] = {"revision": signoff["draft_review"].pop("revision"), "values": {
        field["id"]: field["value"] for field in signoff["input"]["draft_fields"]}, **signoff["draft_review"]}
    signoff["draft_history"]["items"] = [copy.deepcopy(signoff["draft_review"])]
    return value


SPOKE = [{"quote": "Only on Fridays", "ref": "chat:a1"}, {"quote": "and never before nine", "ref": "chat:a1"}]
OTHER = [{"quote": "Only on Fridays", "ref": "chat:a1"}]


def entry(sequence, sources=None, **more):
    found = {"id": f"e{sequence}", "sequence": sequence, "action": "add", "kind": "decision", "text": f"Rule {sequence}", **more}
    if sources is not None:
        found["sources"] = copy.deepcopy(sources)
    return found


def history(entries):
    return {"status": "ok", "data": {"item": {"type": "project", "id": "shop23"}, "revision": 9, "entries": entries,
                                     "next_cursor": None}}


def history_again(shorter):
    value = copy.deepcopy(shorter)
    held = {}
    for found in value["data"]["entries"]:
        if records.SOURCES_SAME in found:
            found["sources"] = copy.deepcopy(held[found.pop(records.SOURCES_SAME)])
        elif "sources" in found:
            held[found["sequence"]] = found["sources"]
    return value


def link(task, title, status="working"):
    return {"id": task, "title": title, "status": status}


def schedules(*links):
    return {"status": "ok", "data": {"schedules": [
        {"id": f"s{number}", "name": f"Run {number}", "tasks": [found], "approval": {"signoff_id": f"ok{number}"}}
        for number, found in enumerate(links, 1)], "time_zone": "UTC"}}


def schedules_again(shorter):
    value = copy.deepcopy(shorter)
    titles = value["data"].pop(records.TITLES)
    for row in value["data"]["schedules"]:
        row["tasks"] = [{"id": task["id"], "title": titles[task["id"]], "status": task["status"]}
                        if task["id"] in titles else task for task in row["tasks"]]
    return value


class RecordsTest(unittest.TestCase):
    def shown(self, operation, value, again, arguments=None):
        """The shorter form, which says everything ``value`` says and leaves it alone."""
        before = json.dumps(value)
        shorter = records.FORMS[operation](arguments or {}, value)
        self.assertEqual(json.dumps(value), before)
        self.assertEqual(json.dumps(again(shorter), sort_keys=True), json.dumps(value, sort_keys=True))
        return shorter

    def kept(self, operation, value, arguments=None):
        self.assertIsNone(records.FORMS[operation](arguments or {}, value))

    def test_an_unchanged_draft_is_named_and_the_decision_stays(self):
        value = card()
        shorter = self.shown("signoffs_get", value, card_again, FULL)["data"]["signoff"]
        self.assertEqual(shorter["draft_review"], {"revision": 0, "created_by": "agent2", "created_at": "2026-12-22T09:00:00Z",
                                                   "values_from": "input.draft_fields by id"})
        self.assertEqual(shorter["draft_history"], {"items": [{"same_as": "draft_review"}], "next_before": None})
        for key in ("decision", "input", "payload_hash", "proposal_revision", "status_revision"):
            self.assertEqual(shorter[key], value["data"]["signoff"][key])

    def test_a_history_that_is_not_that_one_draft_stays_as_it_is(self):
        draft = card()["data"]["signoff"]["draft_review"]
        older = {**draft, "values": {**draft["values"], "subject": "Summer offer"}}
        for history_ in ({"items": [draft, older], "next_before": None}, {"items": [draft], "next_before": 1},
                         {"items": [older], "next_before": None}, {"items": [], "next_before": None}):
            shorter = records.signoff(FULL, card(draft_history=history_))["data"]["signoff"]
            self.assertEqual(shorter["draft_history"], history_)

    def test_a_draft_that_is_not_the_original_keeps_the_card_as_it_is(self):
        draft = card()["data"]["signoff"]["draft_review"]
        fields = card()["data"]["signoff"]["input"]["draft_fields"]
        for changes in (
                {"draft_review": {**draft, "values": {**draft["values"], "body": "Dear all,\nwe open at 10."}}},
                {"draft_review": {**draft, "values": dict(reversed(draft["values"].items()))}},
                {"draft_review": {**draft, "revision": 2}},                 # back to the first wording, but saved again
                {"draft_review": {**draft, "revision": False}},
                {"draft_review": {**draft, "created_by": "owner1"}},
                {"draft_review": {**draft, "created_at": "2026-12-23T09:00:00Z"}},
                {"draft_review": {**draft, "note": "?"}},
                {"input": {"draft_fields": fields + fields[:1]}},
                {"input": {"draft_fields": [{**fields[0], "value_cut": True}, fields[1]]}},
                {"input": {"draft_fields": fields[:1]}}):
            with self.subTest(changes=changes):
                self.kept("signoffs_get", card(**changes), FULL)
        for arguments in ({"signoff_id": "card23"}, {**FULL, "response_detail": "compact"}, {**FULL, "draft_history_before": 1}):
            self.kept("signoffs_get", card(), arguments)

    def test_sources_of_the_entry_before_are_named_by_the_first_of_the_run(self):
        value = history([entry(3, SPOKE), entry(4, SPOKE, removed_by="e9"), entry(5, SPOKE), entry(6, OTHER), entry(7),
                         entry(8, OTHER), entry(9, OTHER, action="remove", removes_id="e4")])
        entries = self.shown("timeline_get", value, history_again)["data"]["entries"]
        self.assertEqual([found.get(records.SOURCES_SAME) for found in entries], [None, 3, 3, None, None, None, 8])
        self.assertEqual(entries[1], {key: item for key, item in entry(4, removed_by="e9").items()} | {records.SOURCES_SAME: 3})
        self.assertEqual(entries[5]["sources"], OTHER)      # the run broke at entry 7: written in full again
        self.assertEqual(entries[6]["removes_id"], "e4")

    def test_sources_that_differ_in_anything_are_written_in_full(self):
        reordered = [{"ref": "chat:a1", "quote": "Only on Fridays"}]
        changed = [{"quote": "Only on Friday", "ref": "chat:a1"}]
        for second in (entry(4, reordered), entry(4, changed), entry(4, OTHER, same_in_all_sources={"ref": "chat:a1"})):
            value = history([entry(3, OTHER), second])
            self.assertEqual(records.timeline({}, value), value)
        self.kept("timeline_get", history([entry(3, OTHER), entry(3, OTHER)]))
        self.kept("timeline_get", history([entry(3, OTHER), entry(4, OTHER, sources_same_as_sequence=1)]))
        self.kept("timeline_get", {"status": "ok", "data": {"state": {"decisions": []}, "text": "now"}})

    def test_a_repeated_task_title_stands_once_before_the_rows(self):
        value = schedules(link("aaa111", "Answer the printer"), link("bbb222", "Weekly report"),
                          link("aaa111", "Answer the printer", "waiting"))
        data = self.shown("schedules_list", value, schedules_again)["data"]
        self.assertEqual(list(data), [records.TITLES, "schedules", "time_zone"])
        self.assertEqual(data[records.TITLES], {"aaa111": "Answer the printer"})
        self.assertEqual([row["tasks"] for row in data["schedules"]], [
            [{"id": "aaa111", "status": "working"}], [link("bbb222", "Weekly report")], [{"id": "aaa111", "status": "waiting"}]])
        self.assertEqual([row["approval"] for row in data["schedules"]], [row["approval"] for row in value["data"]["schedules"]])

    def test_links_that_disagree_or_cannot_be_read_keep_the_list_as_it_is(self):
        same = link("aaa111", "Answer the printer")
        for other in (link("aaa111", "Answer the printers"), {"id": "bbb222", "readable": False}, {**same, "note": "?"}):
            self.kept("schedules_list", schedules(same, same, other))
        self.kept("schedules_list", schedules(same, link("bbb222", "Weekly report")))
        self.kept("schedules_list", schedules(same, same), {"response_detail": "full"})

    def test_the_entry_point_takes_the_shorter_form(self):
        value = schedules(*[link("aaa111", "Answer the printer about the paper for the spring offer")] * 3)
        shorter = coordinator_view.shape("schedules_list", {}, value)
        self.assertEqual(shorter, records.schedules({}, value))
        self.assertEqual(json.dumps(schedules_again(shorter), sort_keys=True), json.dumps(value, sort_keys=True))
        cut = {**value, "result_cut": {"lists": {}}}
        self.assertIs(coordinator_view.shape("schedules_list", {}, cut), cut)


if __name__ == "__main__":
    unittest.main()
