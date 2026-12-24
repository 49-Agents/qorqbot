"""Personal field selection on published records with colliding names."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from qorqut_context import graph_edits
from qorqut_context.engine import Context
from qorqut_context.integration.reading import SharedContextReader


class PersonalLookupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.ctx = Context.initialize(root / "context", root / "runtime")
        self.reader = SharedContextReader(self.ctx.root, self.ctx.runtime)
        self.addCleanup(self.reader.close)

    def publish(self, attributes):
        ctx = self.ctx
        snap = ctx.snapshot()
        node = snap.personal_context_node
        record = dict(id=node, summary="Owner", attributes=attributes)
        op = dict(op="put_node", record=record, explanation="Owner facts.",
                  citations=["self"], support_after=["self"])
        plan = dict(format=graph_edits.FORMAT, expected_revision=snap.revision,
                    rationale="Owner facts.", operations=[op])
        event = ctx._allocate(snap.used_ids)
        ctx.begin_edit(plan, submitted_by="system:fixture", event_id=event,
                       record_context={"scope": {"kind": "global"}, "provenance": {"test": "fixture"}})
        graph_edits.stage(ctx, event, op)
        ctx.stage_handoff_note(event, "")

        # Canonical JSON sorts keys. Restore the requested order without changing any values.
        commit = ctx.git.commit

        def ordered(files, *args, **kwargs):
            path = f"graph/nodes/{node}.json"
            data = json.loads(files[path])
            self.assertEqual(data["attributes"], attributes)
            data["attributes"] = attributes
            return commit({**files, path: json.dumps(data).encode()}, *args, **kwargs)

        with patch.object(ctx.git, "commit", ordered):
            revision = ctx.publish(event)
        self.assertEqual(list(ctx.snapshot(revision).nodes[node]["attributes"]), list(attributes))
        return revision

    def test_personal_fields_in_both_orders_at_an_older_revision(self):
        marker = {"basic_entity_type": ["person"]}
        city, lower = {"City": ["A"]}, {"city": ["B"]}
        country = {"Country": ["C"]}
        visible = {"BASIC_ENTITY_TYPE": ["visible"]}
        facts = {**city, **lower, **country, **visible}
        attributes = {**marker, **facts}
        for ordered in (attributes, dict(reversed(attributes.items()))):
            revision = self.publish(ordered)
            later = self.publish({**marker, "city": ["later"]})
            current = self.reader.personal(fields=["CITY"])
            self.assertEqual((current["revision"], current["facts"]), (later, {"city": ["later"]}))
            for fields, expected, missing in (
                (["City"], city, []),
                (["city"], lower, []),
                (["City", "city"], {**city, **lower}, []),
                (["CITY"], {}, ["CITY"]),
                (["absent", "CITY", "City", "City", "CITY", "country", "absent"],
                 {**city, **country}, ["CITY", "absent"]),
                (["basic_entity_type"], {}, ["basic_entity_type"]),
                (["BASIC_ENTITY_TYPE"], visible, []),
                (["Basic_Entity_Type"], visible, []),
                ([], facts, []),
                (None, facts, []),
            ):
                with self.subTest(order=list(ordered), fields=fields):
                    result = self.reader.personal(fields=fields, revision=revision)
                    self.assertEqual(result, dict(status="ready", revision=revision, summary="Owner",
                                                  ref="node:" + self.ctx.snapshot(revision).personal_context_node,
                                                  facts=expected, fields=sorted(facts), missing=missing))
