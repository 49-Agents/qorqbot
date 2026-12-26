"""Owner Chat messages and uploads stay outside a conversation until its compaction opening is confirmed."""
import isolated_cli_environment  # before Qorqbot imports: this test never touches real CLI files

import json
from pathlib import Path
from types import SimpleNamespace as NS

from qorqut_operations.contracts import DomainError
from qorqut.bootstrap import compaction_opening
from qorqut.composition.compactions import SCHEMA as COMPACTION_SCHEMA
from qorqut.native_chat.contracts import OwnerInputOutcome
from qorqut.native_chat import store

from test_managed_chat_send import ChatCase, AGENT, CONVERSATION, OWNER, OPEN_VIEW


FRESH = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"


class Handoff:
    @staticmethod
    def continued(uow, agent_id, conversation_id):
        return None

    @staticmethod
    def rows(uow, agent_id):
        def newest(where):
            found = uow.connection.execute(
                f"SELECT * FROM compactions WHERE agent_id=? AND opened_at IS {where} "
                "ORDER BY requested_at DESC,rowid DESC LIMIT 1", (agent_id,)).fetchone()
            if found is None:
                return None
            row = dict(found)
            for field in ("request_json", "filing_json", "opened_json"):
                if row.get(field):
                    row[field] = json.loads(row[field])
            return row
        return newest("NULL"), newest("NOT NULL")


class RecordingAdapter:
    name = "recording"

    def __init__(self):
        self.sent = []

    def submit(self, profile, session, text, *, steer, echo, checkpoint, replace_composer=False):
        checkpoint()
        self.sent.append(text)
        return OwnerInputOutcome("submitted", None, {"message_uuid": f"message-{len(self.sent)}"})


class CompactionChatHoldTests(ChatCase):
    def setUp(self):
        super().setUp()
        for statement in COMPACTION_SCHEMA:
            self.db.connection.execute(statement)
        self.runtime.compaction_handoff = Handoff()
        self.runtime.compaction = NS(replacing=lambda agent_id: False)
        self.backend.adopt = None
        self.workspace = Path(self.profile()["workspace"])
        (self.workspace / ".qorqut").mkdir(parents=True, exist_ok=True)

    def add_compaction(self, identity="compaction-1", *, session=CONVERSATION, filed=False, opened=None, opened_at=None):
        sequence = self.db.connection.execute("SELECT count(*) FROM compactions").fetchone()[0] + 1
        requested_at = f"2026-12-20T10:00:{sequence:02d}.000000Z"
        request = json.dumps({"session_id": session})
        filing = json.dumps({"scope": "global"}) if filed else None
        self.db.connection.execute(
            "INSERT INTO compactions(id,agent_id,reason,requested_at,request_json,listed_from,listed_until,filed_at,filing_json,"
            "opened_at,opened_json) VALUES(?,?,'owner',?,?,?,?,?,?,?,?)",
            (identity, AGENT, requested_at, request, "now", "now",
             f"2026-12-20T10:00:{sequence:02d}.000001Z" if filed else None, filing, opened_at,
             json.dumps(opened) if opened is not None else None))
        self.db.connection.commit()
        return identity

    def bind_live(self, conversation=CONVERSATION):
        self.bring_up()
        self.marker["session_id"] = conversation
        self.managed.view = {**OPEN_VIEW, "session_id": conversation}
        previous = self.managed.identity
        self.managed.identity = lambda agent_id: {**previous(agent_id), "conversation_id": conversation,
                                                  "transcript_path": f"/nonexistent/{conversation}.jsonl"}
        self.db.adopt(self.client.pid, self.client.started)
        owner = json.loads(self.db.connection.execute(
            "SELECT binding_json FROM native_session_owners WHERE agent_id=?", (AGENT,)).fetchone()[0])
        self.db.connection.execute("UPDATE native_session_owners SET consumer_id=?,binding_json=? WHERE agent_id=?",
                                   (conversation, json.dumps(owner), AGENT))
        self.db.connection.commit()
        return self.registry.reconcile(self.profile(), self.probe.observe(self.profile())).session

    def test_sends_during_asking_and_replacing_are_idempotently_held_without_opening_or_typing(self):
        self.bind_live()
        compaction_id = self.add_compaction()
        first = self.chat.send(OWNER, AGENT, "Keep this in the new chat", "held-key-0001", "obsolete-binding-123")
        self.assertEqual(self.chat.state(OWNER, AGENT)["session"]["compaction"]["stage"], "asking")
        self.db.connection.execute("UPDATE compactions SET filed_at='filed' WHERE id=?", (compaction_id,))
        second = self.chat.send(OWNER, AGENT, "And this after it", "held-key-0002", "another-old-pin-123")
        repeated = self.chat.send(OWNER, AGENT, "Keep this in the new chat", "held-key-0001", "pin-from-an-old-page")
        with self.assertRaises(DomainError) as conflict:
            self.chat.send(OWNER, AGENT, "Different text", "held-key-0001", "another-old-pin")

        self.assertEqual((first["held"], first["binding"], first["created"], first["input"]["state"]),
                         (True, None, True, "held"))
        self.assertEqual((repeated["input"]["id"], repeated["created"]), (first["input"]["id"], False))
        self.assertEqual(conflict.exception.code, "idempotency_conflict")
        self.assertEqual(second["input"]["state"], "held")
        state = self.chat.state(OWNER, AGENT)
        self.assertEqual(state["session"]["compaction"]["stage"], "replacing")
        self.assertEqual([row["idempotency_key"] for row in state["held"]], ["held-key-0001", "held-key-0002"])
        self.assertEqual((self.db.count("native_inputs"), self.db.count("native_held_inputs")), (0, 2))
        self.assertEqual((self.managed.opened, self.managed.first), ([], []))

    def test_confirmed_fresh_opening_releases_two_messages_in_order_and_dispatches_each_once(self):
        self.bind_live()
        compaction_id = self.add_compaction()
        self.chat.send(OWNER, AGENT, "First held", "held-key-0011", "old-pin-0000001")
        self.chat.send(OWNER, AGENT, "Second held", "held-key-0012", "old-pin-0000002")

        opening = "The fresh conversation starts here."
        compaction_opening.stage(self.workspace, compaction_id, CONVERSATION, opening)
        marker = compaction_opening.pending(self.workspace, FRESH, opening)
        self.assertTrue(compaction_opening.release(self.workspace, marker, FRESH))
        compaction_opening.publish(self.workspace, compaction_id, FRESH)
        self.db.connection.execute("UPDATE compactions SET opened_at='opened',opened_json=? WHERE id=?",
                                   (json.dumps({"closed": CONVERSATION, "session": FRESH}), compaction_id))
        live = self.bind_live(FRESH)
        self.assertEqual((live["conversation_id"], store.live_session(self.db.connection, AGENT)["conversation_id"]),
                         (FRESH, FRESH))

        adapter = RecordingAdapter()
        self.arbiter.adapters["managed"] = adapter
        self.backend.observe(self.profile())
        self.assertEqual([row[0] for row in self.db.connection.execute(
            "SELECT state FROM native_held_inputs ORDER BY sequence")], ["released", "released"])
        self.assertEqual(self.db.count("native_inputs"), 2)
        self.backend.observe(self.profile())
        self.backend.observe(self.profile())

        self.assertEqual(adapter.sent, ["First held", "Second held"])
        rows = [dict(row) for row in self.db.connection.execute(
            "SELECT id,source_key,session_id,state FROM native_inputs ORDER BY sequence")]
        retry = self.chat.send(OWNER, AGENT, "First held", "held-key-0011", "pin-from-the-old-page")
        self.assertNotIn("held", retry)
        self.assertEqual(retry["input"]["id"], rows[0]["id"])
        self.assertEqual([row["source_key"] for row in rows], [store.chat_source_key(OWNER, "held-key-0011"),
                                                                   store.chat_source_key(OWNER, "held-key-0012")])
        self.assertEqual([(row["session_id"], row["state"]) for row in rows],
                         [(store.live_session(self.db.connection, AGENT)["id"], "submitted")] * 2)
        self.assertEqual(self.db.connection.execute(
            "SELECT count(*) FROM native_held_inputs WHERE state='released'").fetchone()[0], 2)

    def test_expired_handoff_and_another_live_conversation_become_undelivered(self):
        self.bind_live()
        expired = self.add_compaction("compaction-expired")
        self.chat.send(OWNER, AGENT, "This expired", "held-key-0021")
        self.db.connection.execute("UPDATE compactions SET opened_at='expired',opened_json=? WHERE id=?",
                                   (json.dumps({"expired": True, "session": None}), expired))

        changed = self.add_compaction("compaction-changed", session=CONVERSATION)
        self.chat.send(OWNER, AGENT, "This has no matching fresh session", "held-key-0022")
        self.db.connection.execute("UPDATE compactions SET opened_at='opened',opened_json=? WHERE id=?",
                                   (json.dumps({"closed": CONVERSATION, "session": FRESH}), changed))
        self.bind_live(OTHER)
        self.chat.release_held(self.profile())

        found = [dict(row) for row in self.db.connection.execute(
            "SELECT state,reason FROM native_held_inputs ORDER BY sequence")]
        self.assertEqual(found, [{"state": "undelivered", "reason": "compaction_ended"},
                                 {"state": "undelivered", "reason": "conversation_changed"}])
        self.assertEqual(self.db.count("native_inputs"), 0)

    def test_waiting_rows_and_stale_closed_binding_stay_held_until_decided(self):
        self.bind_live()
        waiting = self.add_compaction("compaction-waiting")
        self.chat.send(OWNER, AGENT, "Still waiting", "held-key-waiting-01")
        stale = self.add_compaction("compaction-stale")
        self.chat.send(OWNER, AGENT, "Fresh session not adopted yet", "held-key-stale-0001")
        self.db.connection.execute("UPDATE compactions SET opened_at='opened',opened_json=? WHERE id=?",
                                   (json.dumps({"closed": CONVERSATION, "session": FRESH}), stale))
        self.db.connection.commit()

        self.chat.release_held(self.profile())
        self.assertEqual([row[0] for row in self.db.connection.execute(
            "SELECT state FROM native_held_inputs ORDER BY sequence")], ["held", "held"])

        self.bind_live(OTHER)
        self.chat.release_held(self.profile())
        found = [dict(row) for row in self.db.connection.execute(
            "SELECT compaction_id,state,reason FROM native_held_inputs ORDER BY sequence")]
        self.assertEqual(found, [{"compaction_id": waiting, "state": "held", "reason": None},
                                 {"compaction_id": stale, "state": "undelivered", "reason": "conversation_changed"}])

    def test_asleep_agent_with_unfiled_compaction_wakes_through_the_existing_send_path(self):
        self.add_compaction("compaction-asleep")
        self.host_starts()

        result = self.chat.send(OWNER, AGENT, "Continue the existing conversation", "held-key-asleep-01")

        self.assertNotIn("held", result)
        self.assertEqual((self.managed.opened, self.db.count("native_held_inputs"), self.db.count("native_inputs")),
                         ([AGENT], 0, 1))

    def test_upload_during_hold_saves_compaction_bound_receipt_without_opening(self):
        compaction_id = self.add_compaction(filed=True)
        saved = self.chat.upload(OWNER, AGENT, "upload-key-0001", None, "notes.txt", b"the file")
        receipt = json.loads((Path(saved["path"]).parent / ".receipt.json").read_text())

        self.assertEqual((saved["held"], saved["binding_id"], Path(saved["path"]).read_bytes()),
                         (True, None, b"the file"))
        self.assertEqual(receipt["binding"], f"compaction:{compaction_id}")
        self.assertEqual((self.managed.opened, self.managed.first, self.db.count("native_sessions")), ([], [], 0))

    def test_blocked_agent_and_new_conversation_send_are_not_held(self):
        self.bind_live()
        self.add_compaction(opened={"blocked": {"at": "now", "conversation": CONVERSATION}})
        pin = store.live_session(self.db.connection, AGENT)["id"]
        regular = self.chat.send(OWNER, AGENT, "Leave through the existing path", "held-key-0031", pin)
        self.assertNotIn("held", regular)
        self.assertEqual(self.db.count("native_held_inputs"), 0)

        # The owner can open a deliberate fresh conversation without a pin while a compaction is waiting.
        # Clear the blocked marker so the normal New conversation opener remains the path under test.
        self.db.connection.execute("UPDATE compactions SET opened_json=NULL WHERE agent_id=?", (AGENT,))
        self.db.connection.commit()
        self.managed.running = False
        self.marker = None
        self.host_starts()
        fresh = self.chat.send(OWNER, AGENT, "Start clean", "new-key-0000001", new_conversation=True)
        self.assertFalse(fresh.get("held", False))
        self.assertEqual(self.db.count("native_held_inputs"), 0)
