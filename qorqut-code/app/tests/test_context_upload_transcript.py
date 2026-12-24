"""The transcript tag on context uploads, and the removal of the call and meeting upload fields.

A direct ``context_upload`` takes ``transcript: true``; it is stored as the "transcript" material tag and reaches the
Context source as ``tags: ["transcript"]``. The call/meeting fields (``origin``, ``occurred_on``, ``participants``) are no
longer accepted, but uploads that already carry them keep a byte-identical source."""

import unittest

from jsonschema import Draft202012Validator

from qorqut_context.integration.filing import envelope
from qorqut_context.integration.filing.filing import TRANSCRIPT_TAG, document_metadata
from qorqut_context.integration.filing.operations import MUTATIONS, upload_tags
from qorqut_operations.contracts import DomainError
from qorqut_operations.documents.materials import classification, matches

from qorqut.transport.compatibility import DashboardCompatibility


def upload_schema():
    properties, required = MUTATIONS["context_upload"]
    return Draft202012Validator({"type": "object", "properties": properties, "required": list(required),
                                 "additionalProperties": False})


class UploadArguments(unittest.TestCase):
    def test_transcript_is_a_boolean_flag(self):
        schema = upload_schema()
        self.assertTrue(schema.is_valid({"body": "A: hi", "transcript": True}))
        self.assertTrue(schema.is_valid({"body": "A: hi", "transcript": False}))
        self.assertFalse(schema.is_valid({"body": "A: hi", "transcript": "yes"}))

    def test_call_and_meeting_fields_are_gone(self):
        schema = upload_schema()
        for field, value in (("origin", "call"), ("occurred_on", "2026-12-04"), ("participants", [{"name": "Ann"}])):
            with self.subTest(field=field):
                self.assertFalse(schema.is_valid({"body": "notes", field: value}))

    def test_only_a_true_flag_adds_the_tag(self):
        self.assertEqual(upload_tags({"body": "x", "transcript": True}), {"tags": [TRANSCRIPT_TAG]})
        self.assertEqual(upload_tags({"body": "x", "transcript": False}), {})
        self.assertEqual(upload_tags({"body": "x"}), {})


class SourceMetadata(unittest.TestCase):
    def test_a_transcript_upload_sends_only_the_transcript_tag(self):
        metadata = document_metadata("context_upload", {"title": "Call", "tags": ["later", TRANSCRIPT_TAG]}, [])
        self.assertEqual(metadata["tags"], [TRANSCRIPT_TAG])

    def test_other_or_empty_tags_never_reach_the_source(self):
        for tags in ([], ["later"], None):
            with self.subTest(tags=tags):
                self.assertNotIn("tags", document_metadata("context_upload", {"title": "Notes", "tags": tags}, []))

    def test_an_earlier_call_upload_keeps_its_exact_source(self):
        stored = {"title": "Call with Ann", "date": "2026-12-04", "source": "upload", "by": "agent", "origin": "call",
                  "occurred_on": "2026-12-04", "participants": [{"name": "Ann"}, {"name": "Bo"}], "tags": []}
        before = envelope.source_document("Ann said yes.", {
            "document_kind": "context_upload", "title": "Call with Ann", "source": "upload", "date": "2026-12-04",
            "uploaded_by": "agent", "origin": "call", "occurred_on": "2026-12-04",
            "participants": [{"name": "Ann"}, {"name": "Bo"}]})
        self.assertEqual(envelope.source_document("Ann said yes.", document_metadata("context_upload", stored, [])), before)

    def test_the_tag_finds_transcript_uploads(self):
        row = {"kind": "context_upload", "project_id": "p", "metadata_json": {"tags": [TRANSCRIPT_TAG]},
               "source_refs_json": []}
        self.assertTrue(matches(classification(row), {"tag": TRANSCRIPT_TAG}))
        self.assertFalse(matches(classification({**row, "metadata_json": {"tags": []}}), {"tag": TRANSCRIPT_TAG}))


class DashboardRoute(unittest.TestCase):
    def test_the_upload_route_passes_the_transcript_flag(self):
        args = DashboardCompatibility.context_upload_args({"text": "A: hi", "notes": "Call", "transcript": True})
        self.assertIs(args["transcript"], True)
        self.assertNotIn("transcript", DashboardCompatibility.context_upload_args({"text": "notes"}))

    def test_the_upload_route_refuses_the_old_fields(self):
        for field in ("origin", "occurred_on", "participants"):
            with self.subTest(field=field), self.assertRaises(DomainError):
                DashboardCompatibility.context_upload_args({"text": "notes", field: "call"})


if __name__ == "__main__":
    unittest.main()
