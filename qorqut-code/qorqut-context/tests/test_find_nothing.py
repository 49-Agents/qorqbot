"""An empty search names the words spelled alike and what its own filters left out; an ordinary one is unchanged."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from jsonschema import Draft202012Validator

from qorqut_context import Context, Pipeline, SQLiteIndex, graph_edits
from qorqut_context.integration.reading import SharedContextReader, reader, schemas

NODES = {"aaaaa": ("Call with Çağrı Demir about the bakery lease", "person", "Çağrı Demir"),
         "bbbbb": ("Northwind Supply sends the packaging", "company", "Northwind Supply"),
         "ccccc": ("Please read the lease and the price list", "document", "Lease")}


class FindNothingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        context = Context.initialize(root / "repository", root / "runtime", personal_context=False)
        plan = {"format": graph_edits.FORMAT, "expected_revision": context.git.head(), "rationale": "Publish records",
                "operations": [{"op": "put_node", "explanation": "Add", "citations": ["self"], "support_after": ["self"],
                                "record": {"id": key, "summary": summary,
                                           "attributes": {"basic_entity_type": [kind], "name": [name]}}}
                               for key, (summary, kind, name) in NODES.items()]}
        Pipeline(context).submit_edit(plan, submitted_by="test", event_id="first")
        cls.reader = SharedContextReader(context.root, context.runtime)
        cls.addClassCleanup(cls.reader.close)

    def find(self, query, **options):
        result = self.reader.find(query, **options)
        Draft202012Validator(schemas.FIND_OUTPUT).validate(result)
        return result

    def near(self, query, **options):
        return [(word["asked"], word["written"], [place["ref"] for place in word["in"]])
                for word in self.find(query, **options)["near_spellings"]["words"]]

    def test_a_name_under_another_spelling_is_offered_and_not_returned(self):
        result = self.find("Chagri")
        self.assertEqual((result["items"], result["match"]), ([], "all_words"))
        self.assertEqual(result["near_spellings"]["words"], [
            {"asked": "Chagri", "written": "Çağrı", "in": [{"ref": "node:aaaaa", "title": "Çağrı Demir"}]}])
        self.assertNotIn("left_out", result)

    def test_a_misspelled_name_is_named_beside_the_records_that_hold_the_other_words(self):
        result = self.find("Nortwind lease", kind="node")
        self.assertEqual((result["match"], {item["id"] for item in result["items"]}), ("any_word", {"aaaaa", "ccccc"}))
        self.assertEqual(self.near("Nortwind lease"), [("Nortwind", "Northwind", ["node:bbbbb"])])
        self.assertNotIn("left_out", result)

    def test_what_the_filters_left_out_is_counted_and_every_given_call_shows_exactly_that(self):
        for query, filters in (("Northwind", {"kind": "edge"}), ("Northwind lease", {"attributes": {"basic_entity_type": ["person", "x"]}}),
                               ("Northwind", {"kind": "node", "attributes": {"basic_entity_type": ["person"]}})):
            with self.subTest(query=query, filters=filters):
                result = self.find(query, **filters)
                self.assertEqual(result["items"], [])
                self.assertNotIn("near_spellings", result)
                self.assertTrue(result["left_out"])
                for entry in result["left_out"]:
                    shown = self.find(query, **{**filters, **entry["with"]})
                    self.assertEqual(shown["page"]["returned"], entry["matches"])

    def test_an_unknown_name_and_a_word_without_letters_add_nothing(self):
        for query in ("Reid", "Quillbrook", "...", "2031"):
            with self.subTest(query=query):
                self.assertEqual(set(self.find(query, kind="node")), {"status", "revision", "query", "match", "items", "page"})

    def test_a_search_that_finds_its_words_does_no_extra_work(self):
        with patch.object(SQLiteIndex, "absent", side_effect=AssertionError), \
                patch.object(reader, "near_spellings", side_effect=AssertionError):
            self.assertEqual([item["id"] for item in self.find("Northwind", kind="node")["items"]], ["bbbbb"])
            self.assertEqual(self.find("", kind="edge")["items"], [])
            page = self.find("", limit=1)["page"]
            self.assertEqual(self.find("", limit=1, cursor=page["next_cursor"])["page"]["returned"], 1)


if __name__ == "__main__":
    unittest.main()
