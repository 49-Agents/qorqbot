"""A message with a send time: shown on the card, held after the approval, sent once at its time, and stoppable until then."""
from datetime import datetime, timedelta, timezone
import unittest

import test_signoff_job_result as fixture
from qorqut.scheduled_view.sends import read_sends
from qorqut_operations.background import BackgroundService
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain
from qorqut_operations.local_time import utc_text


class SendTimeTests(unittest.TestCase):
    _run_program = fixture.TestSignoffJobResult._run_program
    _prepare_send = fixture.TestSignoffJobResult._prepare_send
    _apply_send = fixture.TestSignoffJobResult._apply_send

    def setUp(self):
        fixture.TestSignoffJobResult.setUp(self)
        self.time = datetime.now(timezone.utc) + timedelta(hours=2)
        self.not_before = utc_text(self.time)

    def raise_card(self, not_before=None):
        given = not_before or self.time.astimezone(timezone(timedelta(hours=-4))).isoformat()
        return self.rt.application.invoke(self.rt.worker, fixture.OPERATION, {"batch": "b1"},
                                          InvocationOptions(idempotency_key=new_id(), not_before=given))

    def card(self, signoff_id):
        return plain(self.rt.signoffs.get(self.rt.owner, signoff_id).data)["signoff"]

    def binding(self, card):
        return {"proposal_revision": card["proposal_revision"], "payload_hash": card["payload_hash"],
                "expected_status_revision": card["status_revision"]}

    def approve(self, card):
        result = self.rt.signoffs.review(self.rt.owner, card["id"], decision="approve", idempotency_key=new_id(), **self.binding(card))
        self.assertEqual(result.status, "accepted", plain(result.error))
        self.rt.signoffs.run_one(card["id"])
        return self.card(card["id"])

    def amend(self, card, **changes):
        result = self.rt.signoffs.amend(self.rt.owner, card["id"], changes=changes, idempotency_key=new_id(), **self.binding(card))
        self.assertEqual(result.status, "ok", plain(result.error))
        return self.card(plain(result.data)["signoff"]["id"])

    def work(self, later=timedelta()):
        """What a freshly started worker does at that time: every job that is due."""
        worker = BackgroundService(self.rt.application, self.programs, self.authority, locks=self.bg.locks,
                                   clock=lambda: datetime.now(timezone.utc) + later)
        while worker.run_one():
            pass
        return self.sent

    def test_a_card_approved_early_is_held_until_its_time_and_goes_out_once(self):
        card = self.card(self.raise_card().signoff["id"])
        self.assertEqual(card["preview"]["not_before"], self.not_before)
        card = self.approve(card)
        self.assertEqual((card["held_until"], self.work()), (self.not_before, []))
        with self.rt.database.read() as uow:
            item, = read_sends(uow.connection, now=datetime.now(timezone.utc), principals={})
        self.assertEqual((item["id"], item["next_at"][:16]), (card["id"], self.not_before[:16]))
        self.assertEqual(self.work(timedelta(hours=3)), ["b1"])
        self.assertEqual(self.work(timedelta(hours=30)), ["b1"])
        self.assertNotIn("held_until", self.card(card["id"]))

    def test_the_owner_may_send_it_now_or_cancel_it_until_it_goes_out(self):
        card = self.approve(self.card(self.raise_card().signoff["id"]))
        self.assertEqual(self.rt.signoffs.change_held(self.rt.worker, card["id"], cancel=False).status, "error")
        self.assertEqual(self.rt.signoffs.change_held(self.rt.owner, card["id"], cancel=False).status, "ok")
        self.assertEqual(self.work(), ["b1"])
        for cancel in (True, False):
            self.assertEqual(self.rt.signoffs.change_held(self.rt.owner, card["id"], cancel=cancel).error["code"], "invalid_transition")
        by_owner, by_agent = (self.approve(self.card(self.raise_card().signoff["id"])) for _ in range(2))
        self.assertEqual(self.rt.signoffs.change_held(self.rt.owner, by_owner["id"], cancel=True).status, "ok")
        withdrawn = self.rt.application.invoke(self.rt.coordinator, "signoffs_reject", {"scope": "global", "signoff_id": by_agent["id"],
                                               "feedback": "It was settled on the phone", **self.binding(by_agent)},
                                               InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(withdrawn.status, "ok", plain(withdrawn.error))
        self.assertEqual(self.work(timedelta(hours=3)), ["b1"])
        self.assertEqual([self.card(card["id"])["execution_state"] for card in (by_owner, by_agent)], ["canceled", "canceled"])

    def test_an_edit_keeps_the_time_and_the_owner_may_drop_it(self):
        card = self.amend(self.card(self.raise_card().signoff["id"]), batch="b2")
        self.assertEqual(card["preview"]["not_before"], self.not_before)
        offer = card["preview"]["amend_and_approve"]
        self.assertLessEqual(set(offer["changes"]), set(card["editable_fields"]))
        card = self.amend(card, **offer["changes"])
        self.assertNotIn("not_before", card["preview"])
        self.assertNotIn("held_until", self.approve(card))
        self.assertEqual(self.work(), ["b2"])

    def test_a_time_that_cannot_work_is_refused_when_the_card_is_raised(self):
        self.assertIn("has passed", self.raise_card("2026-01-01T09:00:00Z").error["message"])
        with self.assertRaisesRegex(DomainError, "with its offset"):
            self.raise_card("2030-01-01T09:00:00")
        other = self.rt.application.invoke(self.rt.worker, "signoffs_list", {"scope": "global"}, InvocationOptions(not_before=self.not_before))
        self.assertIn("only for tools that send", other.error["message"])


if __name__ == "__main__":
    unittest.main()
