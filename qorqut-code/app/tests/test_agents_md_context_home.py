"""AGENTS.md carries the published Context's home text without its live numbers: ordinary graph growth must leave the
section byte-identical, while the ``context_home`` tool and the default text keep the revision and totals."""
import unittest

from qorqut_operations.contracts import DomainError
from qorqut_context.integration.reading import (PublishedContextText, SharedContextOperations, SharedContextReader,
                                                render_home)
from qorqut_context.integration.reading.text import STABLE_UNAVAILABLE

REVISION = "a" * 40
NEXT_REVISION = "b" * 40
OWNER = {"ref": "node:owner", "summary": "The installation owner.",
         "attributes": {"name": ["Owner"], "phone": ["+1 555 0100"]}}
TYPES = [{"type": "person", "count": 7}, {"type": "company", "count": 3}]


def page(*, revision=REVISION, nodes=12, edges=8, sources=9, events=10, personal=OWNER, empty=False):
    return {"status": "ready", "revision": revision, "empty": empty, "personal_context": personal,
            "totals": {"nodes": nodes, "edges": edges, "sources": sources, "events": events},
            "nodes": [], "page": {"limit": 1, "returned": 0, "has_more": False, "next_cursor": None}}


class Reader(SharedContextReader):
    """The two reads the text provider makes, without a repository behind it."""

    def __init__(self, dto, types=TYPES):
        self.dto, self.types = dto, types

    def home(self, *, limit=None, cursor=None, revision=None):
        return self.dto

    def entity_types(self, *, revision=None):
        return {"status": "ready", "revision": revision, "types": self.types}


class Unreadable(Reader):
    def home(self, *, limit=None, cursor=None, revision=None):
        raise DomainError("read_failed", "the graph is not readable")


class AgentsMdContextHomeTests(unittest.TestCase):
    def test_a_graph_that_only_grows_leaves_the_stable_text_byte_identical(self):
        before = render_home(page(), types=TYPES, stable=True)
        after = render_home(page(revision=NEXT_REVISION, nodes=14, sources=10, events=11), types=TYPES, stable=True)
        self.assertEqual(before, after)
        self.assertEqual(
            PublishedContextText(Reader(page())).stable_home_text(),
            PublishedContextText(Reader(page(revision=NEXT_REVISION, nodes=14, sources=10, events=11))).stable_home_text())
        for live in (REVISION, NEXT_REVISION, "Revision ", "12 nodes", "14 nodes", "person 7", "relationships,"):
            self.assertNotIn(live, before)

    def test_a_personal_record_change_changes_the_stable_text(self):
        first = render_home(page(), types=TYPES, stable=True)
        changed = page(personal={**OWNER, "attributes": {**OWNER["attributes"], "timezone": ["UTC"]}})
        second = render_home(changed, types=TYPES, stable=True)
        self.assertNotEqual(first, second)
        self.assertIn("- timezone: UTC", second)

    def test_the_stable_text_keeps_the_fixed_guidance_and_the_owner_record(self):
        text = render_home(page(), types=TYPES, stable=True)
        self.assertTrue(text.startswith("Shared Context (published graph)\nAbout the owner (personal record node:owner)"))
        for fixed in ("One published graph shared by every registered agent", "Node types: company, person.",
                      "context_find(query)", "context_object(ref)", "context_expand(ref)"):
            self.assertIn(fixed, text)
        self.assertIn("- phone: +1 555 0100", text)
        long_record = {"ref": "node:owner", "summary": "The installation owner.",
                       "attributes": {"notes": ["x" * 900] * 6, "phone": ["+1 555 0100"]}}
        self.assertIn("The record holds more under: notes. Read personal_get for all of it.",
                      render_home(page(personal=long_record), types=TYPES, stable=True))

    def test_the_tool_and_the_default_text_keep_the_revision_and_totals(self):
        default = render_home(page(), types=TYPES)
        self.assertIn(f"Revision {REVISION}: 12 nodes, 8 relationships, 9 sources, 10 events.", default)
        self.assertIn("Nodes by type: person 7, company 3.", default)
        self.assertEqual(PublishedContextText(Reader(page())).home_text(), default)
        reader = Reader(page())
        tool = next(item for item in SharedContextOperations(reader).descriptors() if item.name == "context_home")
        self.assertEqual(tool.read(None, {}, None, None), page())

    def test_an_unavailable_read_is_one_fixed_line_in_the_stable_text(self):
        stable = render_home({"status": "unavailable", "reason": {"code": "read_failed"}}, stable=True)
        self.assertEqual(stable, "Shared Context (published graph)\n" + STABLE_UNAVAILABLE)
        self.assertIn("call context_home", stable)
        self.assertNotIn("Unavailable", stable)
        self.assertNotIn("read_failed", stable)
        self.assertEqual(PublishedContextText(Unreadable(page())).stable_home_text(), stable)
        # The default text keeps the diagnostic wording for the owner bootstrap and diagnostics.
        self.assertIn("Unavailable (read_failed)", render_home({"status": "unavailable", "reason": {"code": "read_failed"}}))

    def test_states_keep_their_own_wording_without_the_counts(self):
        self.assertIn("Not initialized", render_home({"status": "not_initialized"}, stable=True))
        empty = render_home(page(empty=True), types=TYPES, stable=True)
        self.assertIn("Initialized and empty", empty)
        self.assertNotIn("Revision ", empty)
        self.assertNotIn("12 nodes", empty)


if __name__ == "__main__":
    unittest.main()