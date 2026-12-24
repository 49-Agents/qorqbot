"""Read the actual submitted brief under each caller's normal Signoff scope."""
from dataclasses import replace
import unittest

from qorqut_operations.contracts import new_id
import test_research_spec_request as fixture


class OwnerBriefVisibilityTests(unittest.TestCase):
    agent = fixture.ResearchSpecRequestTests.agent
    payload = fixture.ResearchSpecRequestTests.payload
    submit = fixture.ResearchSpecRequestTests.submit
    ok = fixture.ResearchSpecRequestTests.ok

    def setUp(self):
        fixture.ResearchSpecRequestTests.setUp(self)
        self.card = self.ok(self.submit())["signoff"]

    def test_owner_and_coordinator_only(self):
        for caller in (self.ctx, self.coordinator, self.agent("global-worker")):
            with self.subTest(caller=caller.principal_id):
                allowed = caller in (self.ctx, self.coordinator)
                detail = self.app.invoke(caller, "signoffs_get", {"scope": "global", "signoff_id": self.card["id"]})
                if allowed:
                    self.assertEqual(self.ok(detail)["signoff"]["id"], self.card["id"])
                else:
                    self.assertEqual(detail.error["code"], "not_found")
                listing = self.ok(self.app.invoke(caller, "signoffs_list", {"scope": "global"}))
                self.assertEqual(self.card["id"] in {row["id"] for row in listing["items"]}, allowed)

    def test_delegated_coordinator_is_not_a_brief_reader(self):
        delegated = replace(self.coordinator, delegation_assignment_id=new_id(),
                            delegation_binding_id=new_id(), delegation_generation=1)
        with self.db.read() as uow:
            self.assertFalse(self.signoffs._brief_readable(delegated, uow))
