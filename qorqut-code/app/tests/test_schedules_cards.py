"""Tests for the schedule state-change to-read card helper."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, new_id

sys.path.insert(0, str(Path(__file__).resolve().parent))
from private_thread_runtime import build_runtime  # noqa: E402

from qorqut.schedules.cards import ScheduleStateDescription, create_state_card  # noqa: E402


class ScheduleStateCardsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = build_runtime(Path(directory.name))
        self.addCleanup(self.runtime.database.close)

    def _cards(self, request_key=None):
        with self.runtime.database.read() as uow:
            if request_key is None:
                rows = uow.connection.execute(
                    "SELECT id FROM signoffs ORDER BY created_at, id"
                ).fetchall()
            else:
                rows = uow.connection.execute(
                    "SELECT id FROM signoffs WHERE request_key=? ORDER BY created_at, id",
                    (request_key,),
                ).fetchall()
            repo = uow.repository("signoffs", project_id=None)
            return [repo.get(row["id"]) for row in rows]

    def test_one_card_created_by_ordubashy(self):
        with self.runtime.database.transaction() as uow:
            card_id = create_state_card(
                self.runtime.application,
                self.runtime.coordinator,
                uow,
                ScheduleStateDescription(
                    id="sched-1",
                    name="Daily stock list",
                    kind="session",
                    state="Paused",
                    reason="Paused while the shelves are counted by hand.",
                    next_run="paused (next would be 2026-12-19 08:00 America/Manaus)",
                ),
            )
        self.assertIsNotNone(card_id)
        cards = self._cards("schedule-state:sched-1")
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card["id"], card_id)
        self.assertEqual(card["state"], "pending")
        self.assertEqual(card["category"], "input_request")
        self.assertEqual(card["proposer_principal_id"], self.runtime.coordinator.principal_id)
        self.assertEqual(card["review_scope_kind"], "global")
        self.assertEqual(card["preview_json"]["title"], "Paused: Daily stock list")
        self.assertIn("Paused while the shelves are counted by hand.", card["preview_json"]["explanation"])
        self.assertIn("2026-12-19 08:00 America/Manaus", card["preview_json"]["explanation"])
        form = card["preview_json"]["input"]
        self.assertEqual(form["kind"], "acknowledge")
        self.assertEqual(form["selection_mode"], "none")
        self.assertEqual(form["response_policy"], "owner_only")

    def test_script_schedule_and_project_context_create_global_card(self):
        project_id = new_id()
        project_ctx = replace(self.runtime.coordinator, project_id=project_id, review_project_id=project_id)
        with self.runtime.database.transaction() as uow:
            card_id = create_state_card(
                self.runtime.application,
                project_ctx,
                uow,
                {
                    "id": "sched-script-1",
                    "name": "Nightly cleanup",
                    "kind": "script",
                    "state": "resumed",
                    "reason": "Backlog cleared.",
                    "next_run": "2026-12-19 02:00 America/La_Paz",
                },
            )
        self.assertIsNotNone(card_id)
        cards = self._cards("schedule-state:sched-script-1")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["preview_json"]["title"], "Resumed: Nightly cleanup")

    def test_second_state_change_replaces_unread_card(self):
        with self.runtime.database.transaction() as uow:
            first_id = create_state_card(
                self.runtime.application,
                self.runtime.coordinator,
                uow,
                {
                    "id": "sched-2",
                    "name": "Weekly audit",
                    "kind": "session",
                    "state": "Paused",
                    "reason": "Temporary hold.",
                    "next_run": "paused",
                },
            )
        with self.runtime.database.transaction() as uow:
            second_id = create_state_card(
                self.runtime.application,
                self.runtime.coordinator,
                uow,
                {
                    "id": "sched-2",
                    "name": "Weekly audit",
                    "kind": "session",
                    "state": "Removed",
                    "reason": "Replaced by daily run.",
                    "next_run": "none (removed)",
                },
            )
        self.assertNotEqual(first_id, second_id)
        cards = {card["id"]: card for card in self._cards("schedule-state:sched-2")}
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[first_id]["state"], "cancelled")
        self.assertEqual(cards[second_id]["state"], "pending")
        self.assertEqual(cards[second_id]["preview_json"]["title"], "Removed: Weekly audit")
        self.assertEqual(cards[second_id]["preview_json"]["replaces_id"], first_id)

    def test_owner_actor_creates_no_card(self):
        with self.runtime.database.transaction() as uow:
            card_id = create_state_card(
                self.runtime.application,
                self.runtime.owner,
                uow,
                {
                    "id": "sched-owner",
                    "name": "Owner paused",
                    "kind": "session",
                    "state": "Paused",
                    "reason": "Owner paused directly.",
                    "next_run": "paused",
                },
            )
        self.assertIsNone(card_id)
        self.assertEqual(self._cards(), [])

    def test_message_kind_is_refused_and_creates_no_card(self):
        for actor in (self.runtime.coordinator, self.runtime.owner):
            with self.assertRaises(DomainError) as raised:
                with self.runtime.database.transaction() as uow:
                    create_state_card(
                        self.runtime.application,
                        actor,
                        uow,
                        {
                            "id": f"sched-msg-{new_id()}",
                            "name": "Morning check-in",
                            "kind": "message",
                            "state": "Paused",
                            "reason": "Quiet day.",
                            "next_run": "paused",
                        },
                    )
            self.assertEqual(raised.exception.code, "validation_error")
        self.assertEqual(self._cards(), [])


if __name__ == "__main__":
    unittest.main()
