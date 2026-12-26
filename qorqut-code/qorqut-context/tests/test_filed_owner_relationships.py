"""Ordinary filing connects the owner with the people they know; the rest of the owner's profile stays Ordubashy's."""
from pathlib import Path
import tempfile
import unittest

from qorqut_context import graph_edits
from qorqut_context.engine import Context
from qorqut_context.schema import ContextError

DETAILS = {"explanation": "Test change.", "citations": ["self"]}
SUPPORTED = {**DETAILS, "support_after": ["self"]}


def node(object_id, kind="person", summary="A test record."):
    return {"id": object_id, "summary": summary, "attributes": {"basic_entity_type": [kind]}}


def edge(object_id, from_id, to_id, summary="Related."):
    return {"id": object_id, "summary": summary, "attributes": {}, "from_id": from_id, "to_id": to_id}


class FiledOwnerRelationshipTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.ctx = Context.initialize(root / "context", root / "runtime")
        self.owner = self.ctx.snapshot().personal_context_node
        self.sources = 0
        # The controlled edit still holds any relationship of the owner: here one to a company.
        self.controlled({"op": "put_node", "record": node("pers1"), **SUPPORTED},
                        {"op": "put_node", "record": node("firm1", "company"), **SUPPORTED},
                        {"op": "put_edge", "record": edge("works", self.owner, "firm1"), **SUPPORTED},
                        {"op": "put_edge", "record": edge("staff", "pers1", "firm1"), **SUPPORTED})

    def controlled(self, *operations):
        plan = {"format": graph_edits.FORMAT, "expected_revision": self.ctx.snapshot().revision,
                "rationale": "Test edit.", "operations": list(operations)}
        self.ctx.begin_edit(plan, submitted_by="system:test", event_id="edit1",
                            record_context={"scope": {"kind": "global"}, "provenance": {"test": "fixture"}})
        for operation in operations:
            graph_edits.stage(self.ctx, "edit1", operation)
        self.publish("edit1")

    def filing(self):
        self.sources += 1
        return self.ctx.begin("add", f"foundation/documents/source{self.sources}.md", content=b"A source.\n",
                              metadata={"kind": "note", "title": "A note", "origin": "test"},
                              submitted_by="system:test").event_id

    def publish(self, event):
        self.ctx.stage_handoff_note(event, "")
        self.ctx.publish(event)

    def test_filing_adds_changes_and_removes_the_owners_relationships_with_people(self):
        event = self.filing()
        self.ctx.put_edge(event, edge("knows", self.owner, "pers1"), **SUPPORTED)
        # A person who is new in this filing, with the relationship staged before them, in the other direction.
        self.ctx.put_edge(event, edge("intro", "pers2", self.owner), **SUPPORTED)
        self.ctx.put_node(event, node("pers2"), **SUPPORTED)
        self.publish(event)
        self.assertEqual(set(self.ctx.snapshot().edges), {"works", "staff", "knows", "intro"})
        event = self.filing()
        self.ctx.put_edge(event, edge("knows", self.owner, "pers1", "They met at a conference."), **SUPPORTED)
        self.ctx.remove_edge(event, "intro", **DETAILS)
        self.publish(event)
        edges = self.ctx.snapshot().edges
        self.assertEqual(edges["knows"]["summary"], "They met at a conference.")
        self.assertNotIn("intro", edges)

    def test_filing_is_refused_the_rest_of_the_owners_profile(self):
        event = self.filing()
        for name, change in (
                ("the owner's record", lambda: self.ctx.put_node(event, node(self.owner), **SUPPORTED)),
                ("a new relationship to a company",
                 lambda: self.ctx.put_edge(event, edge("new01", self.owner, "firm1"), **SUPPORTED)),
                ("a changed one", lambda: self.ctx.put_edge(event, edge("works", self.owner, "firm1", "No."), **SUPPORTED)),
                ("a removed one", lambda: self.ctx.remove_edge(event, "works", **DETAILS)),
                ("one repointed to a person",
                 lambda: self.ctx.put_edge(event, edge("works", self.owner, "pers1"), **SUPPORTED)),
                ("another relationship turned into the owner's",
                 lambda: self.ctx.put_edge(event, edge("staff", self.owner, "pers1"), **SUPPORTED)),
                ("the owner with themselves",
                 lambda: self.ctx.put_edge(event, edge("self1", self.owner, self.owner), **SUPPORTED)),
                ("the company declared a person", lambda: self.ctx.put_node(event, node("firm1"), **SUPPORTED))):
            with self.subTest(name), self.assertRaisesRegex(ContextError, "Ordubashy"):
                change()
        self.assertEqual(self.ctx.inspect_draft(event)["draft"], {})

    def test_publication_judges_the_other_end_as_the_whole_draft_leaves_it(self):
        event = self.filing()
        self.ctx.put_edge(event, edge("knows", self.owner, "thing"), **SUPPORTED)
        with self.assertRaisesRegex(ContextError, "endpoint must exist"):
            self.publish(event)
        self.ctx.put_node(event, node("thing", "company"), **SUPPORTED)
        with self.assertRaisesRegex(ContextError, "only those with another person"):
            self.publish(event)
        self.assertNotIn("knows", self.ctx.snapshot().edges)


if __name__ == "__main__":
    unittest.main()
