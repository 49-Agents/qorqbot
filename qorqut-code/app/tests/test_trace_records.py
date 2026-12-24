"""The Trace records producer: what each source emits from synthetic rows in the live operations schemas.

The operations schema is the app's own (``Database.initialize_target`` over ``host_assembly``); rows are written straight into it
with foreign keys off, as the other schema-level tests do. Every id, name and text here is synthetic.
"""
from contextlib import contextmanager
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from qorqut_operations.storage.database import Database
from qorqut_operations.storage.sqlfunctions import install_sql_functions

from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut.trace import records

OWNER, ATLAS, HARBOR, SCOUT, SYSTEM, HOOK = "owner-1", "agent-atlas", "agent-harbor", "agent-scout", "system-1", "hook-1"
TS_FORMAT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")


def at(hour, minute=0, second=0, day=24):
    return f"2026-11-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}.000000Z"


def uuid36(number):
    return f"00000000-0000-4000-8000-{number:012d}"


def telegram_tables():
    """The CREATE TABLE statements of the optional Telegram add-on's two tables the producer reads.

    The extension is not installed (nor in CI): its schema is loaded from its own folder, under a name of its own and not
    kept in ``sys.modules``, where ``test_extension_names`` looks for the package."""
    path = Path(__file__).resolve().parents[2] / "extensions" / "telegram" / "qorqut_telegram" / "schema.py"
    spec = importlib.util.spec_from_file_location("trace_records_telegram_schema", path)
    schema = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(schema)
    wanted = ("CREATE TABLE telegram_messages", "CREATE TABLE telegram_signoff_posts")
    return [statement for statement in schema.SCHEMA if statement.startswith(wanted)]


class Operations:
    """A real operations database with synthetic rows written directly into it."""

    def __init__(self, folder, *, telegram=True):
        self.path = Path(folder) / "operations.sqlite"
        self.database = Database(self.path, assembly=host_assembly(ChangeFeed())).initialize_target()
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        install_sql_functions(self.db)
        self.db.execute("PRAGMA foreign_keys=OFF")
        self.sequence = 0
        for statement in telegram_tables() if telegram else []:
            self.db.execute(statement)
        for pid, kind, name in ((OWNER, "human", "Owner"), (ATLAS, "agent", "Atlas"), (HARBOR, "agent", "Harbor"),
                                (SCOUT, "agent", "Scout"), (SYSTEM, "system", "gateway"), (HOOK, "integration", "Outreach")):
            self.insert("principals", id=pid, kind=kind, display_name=name, created_at=at(8), updated_at=at(8))
        self.insert("installation", id="service", installation_id=uuid36(1), owner_principal_id=OWNER, created_at=at(8),
                    updated_at=at(8))
        for agent in (ATLAS, HARBOR):    # an agent with a captured transcript
            self.insert("native_captures", agent_id=agent, provider="claude", conversation_id="c-" + agent,
                        transcript_path="/archive/" + agent, created_at=at(8), updated_at=at(8))
        self.insert("tasks", project_id="proj-1", id="t1", title="Linden venue", status="open", created_by=OWNER,
                    created_at=at(8), updated_at=at(8))
        self.db.commit()

    def close(self):
        self.db.close()

    def insert(self, table, **values):
        columns = ", ".join(values)
        self.db.execute(f"INSERT INTO {table} ({columns}) VALUES ({', '.join('?' * len(values))})", list(values.values()))

    def update(self, table, where, **values):
        sets = ", ".join(f"{k}=?" for k in values)
        key, value = next(iter(where.items()))
        self.db.execute(f"UPDATE {table} SET {sets} WHERE {key}=?", [*values.values(), value])
        self.db.commit()

    # ---- rows
    def signoff(self, sid, proposer, *, state="pending", preview=None, decision=None, applied_at=None, apply_result=None,
                error=None, supersedes=None, created=at(9), updated=None, job=None, operation="email_send"):
        self.sequence += 1
        self.insert(
            "signoffs", id=sid, review_scope_kind="global", proposer_principal_id=proposer, proposer_agent_id=proposer,
            operation_name=operation, operation_version=1, proposal_revision=1, payload_hash="h", change_set=b"",
            preview_json=json.dumps(preview or {"title": "Card " + sid}), expected_targets_json="[]", policy_binding_json="{}",
            affected_scope_json="{}", state=state, status_revision=1, updated_sequence=self.sequence,
            decision_json=json.dumps(decision) if decision else None, applied_at=applied_at,
            apply_result_json=json.dumps(apply_result) if apply_result else None,
            error_json=json.dumps(error) if error else None, supersedes_id=supersedes, created_at=created,
            updated_at=updated or created, execution_job_id=job)
        self.db.commit()

    def link_task(self, sid, task="t1", project="proj-1", number=1):
        self.insert("signoff_source_links", id=uuid36(number), signoff_id=sid, source_type="task", source_id=task,
                    source_project_id=project, source_namespace="project:" + project, created_by=ATLAS, created_at=at(9))
        self.db.commit()

    def note(self, nid, sid, by, body, created=at(9, 30)):
        self.insert("signoff_notes", id=nid, signoff_id=sid, body=body, created_by=by, created_at=created)
        self.db.commit()

    def draft(self, sid, revision, by, values, created=at(9, 40)):
        self.insert("signoff_draft_revisions", signoff_id=sid, revision=revision, field_values_json=json.dumps(values),
                    created_by=by, created_at=created)
        self.db.commit()

    def job(self, jid, state, created=at(9, 50), updated=None, kind="email.send"):
        self.insert("jobs", id=jid, target_namespace="global", kind=kind, principal_id=ATLAS, arguments_json="{}",
                    dedupe_key=jid, state=state, created_at=created, updated_at=updated or created)
        self.db.commit()

    def event(self, source_type="tasks", source_id="t1", event_type="task_comment", summary="Something happened", actor=OWNER,
              created=at(10), project="proj-1", agents=()):
        cursor = self.db.execute(
            "INSERT INTO inbox_events (project_id, source_type, source_id, source_revision, actor_id, event_type, summary, "
            "visibility_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (project, source_type, source_id, 1, actor, event_type, summary, "{}", created))
        for agent in agents:
            self.insert("inbox_deliveries", agent_id=agent, event_id=cursor.lastrowid)
        self.db.commit()
        return cursor.lastrowid

    def message(self, mid, sender, recipient, body, created=at(10, 5), summary=None):
        event_id = self.event("agent_messages", mid, "direct_message", body[:40], sender, created, None, [recipient])
        self.insert("agent_messages", id=mid, event_id=event_id, sender_id=sender, recipient_id=recipient, thread_id=mid,
                    body=body, created_at=created, summary=summary, current_sender_id=sender, current_recipient_id=recipient)
        self.db.commit()
        return event_id

    def comment(self, cid, author, body, *, attribution=None, created=at(10, 10), kind="comment", agents=()):
        event_id = self.event("thread_messages", cid, "comment", body[:40], author, created, "proj-1", agents)
        self.insert("thread_messages", project_id="proj-1", id=cid, item_type="task", item_id="t1", kind=kind, body=body,
                    author_id=author if kind == "comment" else None, recorder_id=author or SYSTEM,
                    attribution_json=json.dumps(attribution or {}), event_id=event_id, created_at=created)
        self.db.commit()

    def telegram(self, tid, body, *, agent=ATLAS, purpose="owner", direction="inbound", occurred=at(10, 15), reply_to=None):
        self.insert("telegram_messages", id=tid, direction=direction, chat_name="signoffs" if purpose == "signoff_reply" else "ordubashy",
                    chat_id=1, telegram_message_id=len(tid) + 100, agent_id=agent, purpose=purpose, body=body, reply_to_id=reply_to,
                    update_id=None, occurred_at=occurred, created_at=occurred, updated_at=occurred)
        self.db.commit()

    def receipt(self, principal, operation, data, key, created=at(11)):
        self.insert("idempotency_receipts", principal_id=principal, target_namespace="global", operation_name=operation,
                    idempotency_key=key, input_hash="h", result_json=json.dumps({"data": data}), created_at=created)
        self.db.commit()

    def notification(self, nid, sids, created, dismissed=None, kind="individual"):
        self.insert("signoff_notifications", id=nid, owner_id=OWNER, delivery_key="k-" + nid, kind=kind,
                    signoff_ids_json=json.dumps(sids), created_at=created, dismissed_at=dismissed)
        self.db.commit()


class RecordsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ops = Operations(folder.name)
        self.addCleanup(self.ops.close)
        self.trace = sqlite3.connect(":memory:")
        self.trace.row_factory = sqlite3.Row
        self.addCleanup(self.trace.close)
        records.ensure_schema(self.trace)
        zone = mock.patch.object(records.local_time, "current_zone", return_value=ZoneInfo("America/Manaus"))
        zone.start()
        self.addCleanup(zone.stop)

    # ---- helpers
    def run_records(self, **options):
        return records.index_records(self.ops.database, self.trace, **options)

    def events(self, kind=None, sub=None):
        rows = self.trace.execute("SELECT * FROM events" + (" WHERE kind=?" if kind else "") + " ORDER BY ts, id",
                                  (kind,) if kind else ()).fetchall()
        out = [{**dict(row), "refs": json.loads(row["refs_json"]), "agents": self.agents_of(row["id"])} for row in rows]
        return [e for e in out if sub is None or e["id"] == records.event_id(e["source"], e["kind"], sub)]

    def agents_of(self, eid):
        return [r[0] for r in self.trace.execute("SELECT agent_id FROM event_agents WHERE event_id=? ORDER BY agent_id", (eid,))]

    def by_source(self, source, kind=None):
        return [e for e in self.events(kind) if e["source"] == source]

    def counts(self):
        return tuple(self.trace.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("events", "event_agents", "events_text"))

    def search(self, text):
        return {r[0] for r in self.trace.execute("SELECT id FROM events_text WHERE events_text MATCH ?", (text,))}

    # ---- Signoffs
    def test_answer_folds_choice_labels_and_notes(self):
        preview = {"title": "Pick the venue", "input": {"questions": [
            {"id": "q1", "prompt": "Which venue?", "choices": [{"id": "a", "label": "Harbor Hall"}, {"id": "b", "label": "Linden Room"}]}]}}
        decision = {"at": at(9, 30), "by": OWNER, "kind": "respond",
                    "answers": [{"question_id": "q1", "selected_choices": ["a"], "notes": "Needs parking", "message_id": "n-saved"}]}
        self.ops.signoff("s1", ATLAS, state="answered", preview=preview, decision=decision)
        self.ops.link_task("s1")
        self.ops.note("n-saved", "s1", OWNER, "q1: Harbor Hall. Needs parking")          # the questionnaire's saved note
        self.ops.note("n-free", "s1", OWNER, "Also call the venue", created=at(9, 35))    # a note not folded into the answer
        self.ops.note("n-agent", "s1", ATLAS, "Agent note, a tool call in its transcript", created=at(9, 36))
        self.run_records()
        answered, = self.events("signoff_answered")
        self.assertEqual(answered["actor"], "owner")
        self.assertEqual(answered["target"], "agent:" + ATLAS)
        self.assertEqual((answered["agent_id"], answered["agents"], answered["full"]), (ATLAS, [ATLAS], 1))
        self.assertEqual(answered["summary"], "answered Atlas's card: Pick the venue → Harbor Hall")
        self.assertEqual(answered["ts"], at(9, 30))
        self.assertEqual(answered["refs"]["task_id"], "t1")
        self.assertEqual(answered["refs"]["task_title"], "Linden venue")
        self.assertEqual(answered["refs"]["signoff_id"], "s1")
        self.assertEqual(answered["refs"]["signoff_title"], "Pick the venue")
        self.assertEqual(answered["refs"]["note_ids"], ["n-saved"])
        self.assertIn(answered["id"], self.search("parking"))           # the folded note text is searchable with the answer
        self.assertIn(answered["id"], self.search("\"Linden Room\""))   # the unchosen option of the card, as the owner saw it
        notes = self.events("signoff_note")
        self.assertEqual([n["refs"]["note_id"] for n in notes], ["n-free"])   # the folded note and the agent's note are not events
        self.assertEqual(notes[0]["full"], 1)
        self.assertEqual(notes[0]["actor"], "owner")

    def test_amend_pair_is_one_draft_edit_on_the_new_card(self):
        old = {"title": "Reply to the broker"}
        new = {"title": "Reply to the broker", "owner_edit": {"at": at(9, 20), "by": OWNER, "previous_id": "s-old"},
               "changes": [{"resource": {"label": "Draft"}, "fields": [{"path": "body", "before": "Hello", "after": "Hello Dana"}]}]}
        self.ops.signoff("s-old", HARBOR, state="conflicted", preview=old, error={"code": "superseded"}, created=at(9, 10),
                         updated=at(9, 20))
        self.ops.signoff("s-new", HARBOR, preview=new, supersedes="s-old", created=at(9, 20))
        self.ops.update("signoffs", {"id": "s-old"}, superseded_by_id="s-new")
        self.ops.note("n-amend", "s-new", OWNER, "Use her first name", created=at(9, 20, 2))     # the amend's own note
        self.run_records()
        edits = self.events("signoff_draft_edit")
        self.assertEqual(len(edits), 1)
        edit = edits[0]
        self.assertEqual(edit["source"], "db:signoffs#s-new")
        self.assertEqual(edit["id"], records.event_id("db:signoffs#s-new", "signoff_draft_edit", "amend"))
        self.assertEqual((edit["actor"], edit["target"], edit["agent_id"], edit["full"]), ("owner", "agent:" + HARBOR, HARBOR, 1))
        self.assertEqual(edit["summary"], "edited Harbor's proposal before answering: Reply to the broker")
        self.assertEqual(edit["refs"]["previous_id"], "s-old")
        self.assertTrue(edit["refs"]["amend"])
        self.assertEqual(edit["refs"]["note_ids"], ["n-amend"])
        self.assertIn(edit["id"], self.search("Dana"))                    # the change and the folded note are in the search text
        self.assertEqual(self.events("signoff_note"), [])                 # the amend's note is folded into the amend
        self.assertEqual(self.events("signoff_outcome"), [])              # the replaced card has no outcome of its own

    def test_decision_by_an_agent_is_skipped_but_the_outcome_is_not(self):
        decision = {"at": at(9, 15), "by": ATLAS, "kind": "approve"}
        self.ops.signoff("s-self", ATLAS, state="applied", decision=decision, applied_at=at(9, 16),
                         apply_result={"data": {"job_id": "j-self"}})
        self.ops.job("j-self", "succeeded", created=at(9, 16), updated=at(9, 17))
        self.ops.note("n-agent", "s-self", ATLAS, "I approved my own card")
        self.ops.draft("s-self", 1, ATLAS, {"body": "agent draft"})
        self.ops.draft("s-self", 2, OWNER, {"body": "owner draft"}, created=at(9, 41))
        self.run_records()
        self.assertEqual(self.events("signoff_answered"), [])
        self.assertEqual(self.events("signoff_note"), [])
        drafts = self.events("signoff_draft_edit")
        self.assertEqual([d["refs"]["revision"] for d in drafts], [2])
        self.assertEqual(drafts[0]["actor"], "owner")
        outcome, = self.events("signoff_outcome")
        self.assertEqual((outcome["actor"], outcome["target"], outcome["full"]), ("system", "agent:" + ATLAS, 0))

    def test_outcome_reads_the_job_by_either_id_and_follows_it(self):
        self.ops.signoff("s-exec", ATLAS, state="applied", applied_at=at(9, 16), job="j-exec", operation="whatsapp_send")
        self.ops.signoff("s-result", HARBOR, state="applied", applied_at=at(9, 18), apply_result={"data": {"job_id": "j-result"}})
        self.ops.job("j-exec", "succeeded", created=at(9, 16), updated=at(9, 17), kind="whatsapp.send")
        self.ops.job("j-result", "running", created=at(9, 18), updated=at(9, 18, 5))
        self.run_records()
        by_card = {e["refs"]["signoff_id"]: e for e in self.events("signoff_outcome")}
        self.assertEqual(by_card["s-exec"]["ts_end"], at(9, 17))
        self.assertEqual((by_card["s-exec"]["refs"]["job_id"], by_card["s-exec"]["refs"]["job_state"]), ("j-exec", "succeeded"))
        self.assertEqual(by_card["s-exec"]["summary"], "applied Atlas's card: Card s-exec (succeeded)")
        self.assertIsNone(by_card["s-result"]["ts_end"])                           # still running: no finish yet
        self.assertEqual(by_card["s-result"]["refs"]["job_id"], "j-result")
        before = self.counts()
        self.ops.update("jobs", {"id": "j-result"}, state="failed", updated_at=at(9, 40))
        self.run_records()                                                          # only the job changed: its card is read again
        self.assertEqual(self.counts(), before)
        again = {e["refs"]["signoff_id"]: e for e in self.events("signoff_outcome")}
        self.assertEqual(again["s-result"]["ts_end"], at(9, 40))
        self.assertEqual(again["s-result"]["id"], by_card["s-result"]["id"])        # replaced in place

    def test_failed_cancelled_and_conflicted_outcomes(self):
        self.ops.signoff("s-failed", ATLAS, state="failed", error={"code": "send_failed", "message": "Mailbox refused"},
                         updated=at(9, 50))
        self.ops.signoff("s-cancelled", HARBOR, state="cancelled", updated=at(9, 51))
        self.ops.signoff("s-conflict", HARBOR, state="conflicted", error={"code": "stale"}, updated=at(9, 52))
        self.ops.signoff("s-pending", HARBOR)
        self.run_records()
        outcomes = {e["refs"]["signoff_id"]: e for e in self.events("signoff_outcome")}
        self.assertEqual(set(outcomes), {"s-failed", "s-cancelled", "s-conflict"})
        self.assertEqual(outcomes["s-failed"]["summary"], "failed Atlas's card: Card s-failed (send_failed)")
        self.assertIn(outcomes["s-failed"]["id"], self.search("Mailbox refused"))
        self.assertEqual(outcomes["s-failed"]["ts"], at(9, 50))

    def test_cards_without_an_agent_proposer_are_left_out(self):
        self.ops.signoff("s-human", OWNER, state="applied", applied_at=at(9, 16),
                         decision={"at": at(9, 15), "by": OWNER, "kind": "approve"})
        self.run_records()
        self.assertEqual(self.counts()[0], 0)

    # ---- the owner's notification dismissals and snoozes
    def test_rotation_dismissals_are_left_out_and_the_owners_are_kept(self):
        for sid, agent in (("s-a", ATLAS), ("s-b", HARBOR)):
            self.ops.signoff(sid, agent)
        n = self.ops.notification
        n("n1", ["s-a"], at(10, 0), at(11, 0))                    # dismissed exactly an hour after: the hourly rotation
        n("n2", ["s-a"], at(10, 10), at(10, 30))                  # replaced: its successor appears within 3 s
        n("n3", ["s-a"], at(10, 30, 1), at(10, 50))               # the successor, dismissed 19 min later: the owner
        n("n4", ["s-b"], at(12, 0), at(12, 0, 30))                # the owner
        n("n5", ["s-b"], at(12, 1), at(12, 5, 1))                 # one second after a snooze of its card: the snooze's
        n("n6", ["s-a", "s-b"], at(13, 0), at(13, 10), "summary")   # a summary naming two cards of two agents: the owner
        n("n7", ["s-a"], at(14, 0), None)                         # never dismissed
        self.ops.insert("signoff_attention", signoff_id="s-b", snoozed_until=at(18), updated_at=at(12, 5))
        self.ops.db.commit()
        self.run_records()
        dismissals = {e["refs"]["notification_id"]: e for e in self.events("owner_action")
                      if e["source"].startswith("db:signoff_notifications")}
        self.assertEqual(set(dismissals), {"n3", "n4", "n6"})
        self.assertEqual({e["id"] for e in dismissals.values()},
                         {records.event_id(f"db:signoff_notifications#{i}", "owner_action", "notification_dismiss") for i in dismissals})
        owner = dismissals["n4"]
        self.assertEqual((owner["actor"], owner["target"], owner["agent_id"], owner["full"]), ("owner", "agent:" + HARBOR, HARBOR, 1))
        self.assertEqual(owner["refs"]["attribution"], "inferred")
        self.assertEqual(owner["summary"], "dismissed the individual notification on Harbor's card: Card s-b")
        summary = dismissals["n6"]
        self.assertEqual(sorted(summary["agents"]), [ATLAS, HARBOR])
        self.assertIsNone(summary["agent_id"])                       # it concerns two agents: none is the one
        self.assertEqual(summary["refs"]["signoff_ids"], ["s-a", "s-b"])
        snoozes = [e for e in self.events("owner_action") if e["source"] == "db:signoff_attention#s-b"]
        self.assertEqual(len(snoozes), 1)
        self.assertEqual((snoozes[0]["actor"], snoozes[0]["target"], snoozes[0]["refs"]["snoozed_until"]),
                         ("owner", "agent:" + HARBOR, at(18)))
        self.assertTrue(snoozes[0]["refs"]["ts_approximate"])

    # ---- the owner's dashboard actions
    def test_owner_receipts_skip_the_operations_other_kinds_cover(self):
        self.ops.insert("reminders", id="rem-1", creator_id=ATLAS, authority_principal_id=OWNER, recipient_id=OWNER,
                        text="Call the bank about the wire", state="dismissed", created_at=at(8), updated_at=at(11))
        self.ops.insert("reminder_occurrences", id="occ-1", reminder_id="rem-1", recipient_id=OWNER, generation=1,
                        due_at=at(14), created_at=at(9), closed_at=at(14, 0, 4), close_reason="dismissed")
        self.ops.db.commit()
        reminder = {"reminder_id": "rem-1", "at": at(14), "creator_id": ATLAS, "recipient_id": OWNER}
        self.ops.receipt(OWNER, "reminders_dismiss", {"reminder": reminder}, "k1", created=at(14, 0, 3))
        self.ops.receipt(OWNER, "signoffs_respond", {"signoff": {"id": "s1"}}, "k2")
        self.ops.receipt(OWNER, "owner_conversation_send", {"message": "x"}, "k3")
        self.ops.receipt(OWNER, "agents_update", {"agent_id": HARBOR, "overrides": {"a": "allow", "b": "deny"}, "profile_revision": 7},
                         "k4", created=at(15))
        self.ops.receipt(OWNER, "notes_create", {"document": {"metadata": {"title": "Daily"}, "path": "notes/daily.md"}}, "k5",
                         created=at(16))
        self.ops.receipt(ATLAS, "reminders_dismiss", {"reminder": reminder}, "k6")         # an agent's receipt is not the owner's
        self.run_records()
        actions = {e["refs"]["receipt"]: e for e in self.events("owner_action")}
        self.assertEqual(set(actions), {"k1", "k4", "k5"})
        dismissed = actions["k1"]
        self.assertEqual(dismissed["summary"], "dismissed the reminder “Call the bank about the wire” (fired 10:00 -04:00)")
        self.assertEqual((dismissed["actor"], dismissed["agent_id"], dismissed["full"]), ("owner", ATLAS, 1))
        self.assertEqual(dismissed["refs"]["occurrence_id"], "occ-1")
        settings = actions["k4"]
        self.assertEqual(settings["summary"], "changed settings of Harbor: 2 tool overrides, profile revision 7")
        self.assertEqual(settings["agents"], [HARBOR])
        self.assertEqual(actions["k5"]["summary"], "created note: Daily")
        self.assertEqual(actions["k5"]["agents"], [])
        self.assertIsNone(actions["k5"]["agent_id"])

    # ---- messages
    def test_agent_messages_only_when_the_sender_has_no_captured_transcript(self):
        self.ops.message("m-owner", OWNER, ATLAS, "Please look at the Linden contract")
        self.ops.message("m-agent", ATLAS, HARBOR, "An agent with a captured transcript sent this")
        self.ops.message("m-scout", SCOUT, ATLAS, "An agent with no captured transcript sent this", created=at(10, 6))
        self.ops.message("m-system", SYSTEM, HARBOR, "System notice for Harbor", created=at(10, 7))
        self.ops.telegram("tg-1", "hello from the phone")
        self.ops.message("m-copy", OWNER, ATLAS, "[Telegram message tg-1] hello from the phone", created=at(10, 16))
        self.ops.message("m-nocopy", OWNER, ATLAS, "[Telegram message tg-none] not a stored row", created=at(10, 17))
        self.run_records()
        emitted = {e["refs"]["agent_message_id"]: e for e in self.events("agent_message")}
        self.assertEqual(set(emitted), {"m-owner", "m-scout", "m-system", "m-nocopy"})
        owner = emitted["m-owner"]
        self.assertEqual((owner["actor"], owner["target"], owner["agent_id"], owner["agents"], owner["full"]),
                         ("owner", "agent:" + ATLAS, ATLAS, [ATLAS], 1))
        self.assertEqual(emitted["m-scout"]["actor"], "agent:" + SCOUT)
        self.assertEqual(emitted["m-scout"]["agents"], sorted([ATLAS, SCOUT]))
        self.assertEqual(emitted["m-scout"]["agent_id"], ATLAS)
        self.assertEqual(emitted["m-system"]["actor"], "system")
        self.assertIn(owner["id"], self.search("Linden"))

    def test_relay_comments_and_comments_by_agents_are_skipped(self):
        event = self.ops.comment
        event("c-owner", OWNER, "Venue is confirmed for Friday", agents=[ATLAS, HARBOR])
        event("c-relay1", OWNER, "The owner said: book it", attribution={"kind": "explicit_owner_statement"}, created=at(10, 11))
        event("c-relay2", OWNER, "Owner intent: book it", attribution={"kind": "owner_intent"}, created=at(10, 12))
        event("c-agent", ATLAS, "Agent comment, a tool call in its transcript", created=at(10, 13))
        event("c-hook", HOOK, "Outreach sent the follow-up", attribution={"kind": "self"}, created=at(10, 14))
        event("c-sys", None, "Task moved to waiting", kind="system", created=at(10, 15))
        self.run_records()
        comments = {e["refs"]["thread_message_id"]: e for e in self.events("thread_comment")}
        self.assertEqual(set(comments), {"c-owner", "c-hook"})
        owner = comments["c-owner"]
        self.assertEqual((owner["actor"], owner["full"], owner["agents"]), ("owner", 1, [ATLAS, HARBOR]))   # who it was delivered to
        self.assertIsNone(owner["agent_id"])                                                                   # more than one agent
        self.assertEqual(owner["summary"], "Linden venue: Venue is confirmed for Friday")
        self.assertEqual(owner["refs"]["task_id"], "t1")
        self.assertEqual(comments["c-hook"]["actor"], "system")
        self.assertEqual(comments["c-hook"]["agents"], [])
        self.assertIn(owner["id"], self.search("Friday"))

    @unittest.skipUnless(telegram_tables(), "the Telegram add-on's schema is not on the path")
    def test_telegram_in_carries_the_telegram_row_id(self):
        self.ops.telegram("tg-1", "Is the Linden contract out?", agent=ATLAS)
        self.ops.telegram("tg-out", "Sent a reply", agent=ATLAS, purpose="reply", direction="outbound")
        self.ops.signoff("s-post", HARBOR)
        self.ops.telegram("tg-post", "Post on the card", agent=None, purpose="signoff_reply", direction="outbound")
        self.ops.insert("telegram_signoff_posts", id="post-1", signoff_id="s-post", generation=1, category="internal_change",
                        proposal_revision=1, payload_hash="h" * 64, expected_status_revision=1, input_form="input",
                        message_id="tg-post", activation_at=at(10), created_at=at(10), updated_at=at(10))
        self.ops.telegram("tg-reply", "Yes, send it", agent=None, purpose="signoff_reply", reply_to="tg-post", occurred=at(10, 20))
        self.ops.note("n-tg", "s-post", OWNER, "Yes, send it", created=at(10, 20, 1))
        self.run_records()
        messages = {e["refs"]["telegram_message_id"]: e for e in self.events("telegram_in")}
        self.assertEqual(set(messages), {"tg-1", "tg-reply"})
        direct = messages["tg-1"]
        self.assertEqual((direct["actor"], direct["target"], direct["agent_id"], direct["full"]), ("owner", "agent:" + ATLAS, ATLAS, 1))
        self.assertEqual(direct["summary"], "Is the Linden contract out?")
        reply = messages["tg-reply"]
        self.assertEqual((reply["target"], reply["agent_id"]), ("agent:" + HARBOR, HARBOR))   # the card's proposer
        self.assertEqual((reply["refs"]["signoff_id"], reply["refs"]["signoff_note_id"]), ("s-post", "n-tg"))
        self.assertEqual(reply["refs"]["purpose"], "signoff_reply")

    def test_telegram_tables_are_optional(self):
        self.ops.db.execute("DROP TABLE IF EXISTS telegram_messages")
        self.ops.db.execute("DROP TABLE IF EXISTS telegram_signoff_posts")
        self.ops.db.commit()
        self.ops.message("m-owner", OWNER, ATLAS, "Hello Atlas")
        result = self.run_records()
        self.assertEqual(result.skipped, ["db:telegram_messages"])
        self.assertEqual(len(self.events("agent_message")), 1)

    # ---- inbox, sessions, compactions
    def test_inbox_event_per_delivery_with_ack_outcome_and_nudge(self):
        eid = self.ops.event(agents=[ATLAS, HARBOR], created=at(10))
        self.ops.update("inbox_deliveries", {"agent_id": ATLAS}, acknowledged_at=at(10, 5), outcome="done")
        self.ops.insert("inbox_nudge_attempts", id="attempt-0001", agent_id=ATLAS, cycle=1, sequence=1, kind="initial",
                        binding_json="{}", session_key="k" * 64, event_ids_json=json.dumps([eid]), progress_json="{}",
                        state="submitted", reason="new_work", prepared_at=at(10, 1))
        self.ops.db.commit()
        self.run_records()
        events = {e["agent_id"]: e for e in self.events("inbox_event")}
        self.assertEqual(set(events), {ATLAS, HARBOR})
        self.assertNotEqual(events[ATLAS]["id"], events[HARBOR]["id"])
        atlas, harbor = events[ATLAS], events[HARBOR]
        self.assertEqual((atlas["actor"], atlas["target"], atlas["full"], atlas["agents"]), ("owner", "agent:" + ATLAS, 0, [ATLAS]))
        self.assertEqual(atlas["summary"], "task_comment · tasks · Something happened")
        self.assertEqual(atlas["refs"]["acknowledged_at"], at(10, 5))
        self.assertEqual((atlas["refs"]["outcome"], atlas["refs"]["event_type"]), ("done", "task_comment"))
        self.assertEqual(atlas["refs"]["nudge_attempt_id"], "attempt-0001")
        self.assertEqual(atlas["refs"]["task_title"], "Linden venue")
        self.assertNotIn("acknowledged_at", harbor["refs"])
        self.assertNotIn("nudge_attempt_id", harbor["refs"])
        # later: Harbor acknowledges, and an attempt that names the event is prepared for it
        before = self.counts()
        self.ops.update("inbox_deliveries", {"agent_id": HARBOR}, acknowledged_at=at(10, 40), outcome="noted")
        self.ops.insert("inbox_nudge_attempts", id="attempt-0002", agent_id=HARBOR, cycle=1, sequence=1, kind="initial",
                        binding_json="{}", session_key="k" * 64, event_ids_json=json.dumps([eid]), progress_json="{}",
                        state="submitted", reason="new_work", prepared_at=at(10, 41))
        self.ops.db.commit()
        self.run_records()
        self.assertEqual(self.counts(), before)
        harbor = {e["agent_id"]: e for e in self.events("inbox_event")}[HARBOR]
        self.assertEqual((harbor["refs"]["acknowledged_at"], harbor["refs"]["outcome"]), (at(10, 40), "noted"))
        self.assertEqual(harbor["refs"]["nudge_attempt_id"], "attempt-0002")

    def test_attention_reminders_are_inbox_events_with_their_input(self):
        self.ops.insert("attention_reminders", id="att-1", agent_id=ATLAS, kind="focus", focus_generation=1, sequence=1,
                        due_at=at(10), not_before=at(10), state="submitted", route="hook", native_input_id="input-1",
                        delivered_at=at(10, 2), created_at=at(10), updated_at=at(10, 2))
        self.ops.insert("attention_reminders", id="att-2", agent_id=ATLAS, kind="focus", focus_generation=1, sequence=2,
                        due_at=at(11), not_before=at(11), state="pending", created_at=at(11), updated_at=at(11))   # never delivered
        self.ops.db.commit()
        self.run_records()
        event, = self.events("inbox_event")
        self.assertEqual((event["actor"], event["target"], event["agent_id"]), ("system", "agent:" + ATLAS, ATLAS))
        self.assertEqual((event["refs"]["native_input_id"], event["refs"]["source_key"]), ("input-1", "attention:att-1"))
        self.assertEqual(event["id"], records.event_id("db:attention_reminders#att-1", "inbox_event", "attention"))

    def test_processes_and_compactions_of_every_agent(self):
        def session(sid, agent, started, ended=None, reason=None, generation=1):
            self.ops.insert("native_sessions", id=sid, agent_id=agent, provider="claude", conversation_id="conv-" + sid,
                            generation=generation, transport="managed", process_pid=100 + generation, process_started="boot",
                            observed_at=started, verified_at=started, ended_at=ended, end_reason=reason)
            self.ops.db.commit()
        session("ses-a", ATLAS, at(10), at(10, 30), "compaction")
        session("ses-h", HARBOR, at(10, 5))
        self.ops.insert("compactions", id="cmp-1", agent_id=ATLAS, reason="window", requested_at=at(10, 20),
                        request_json=json.dumps({"tokens": 190000, "limit": 180000, "session_id": "conv-ses-a"}),
                        listed_from=at(9), listed_until=at(10, 20), filed_at=at(10, 25),
                        filing_json=json.dumps({"stopped": {"doing": "Drafting the Linden reply"}, "messages": [1, 2]}),
                        opened_at=at(10, 30), opened_json=json.dumps({"session": "conv-new", "closed": "conv-ses-a"}))
        self.ops.db.commit()
        self.run_records()
        starts = {e["agent_id"]: e for e in self.events("process_start")}
        self.assertEqual(set(starts), {ATLAS, HARBOR})
        self.assertEqual((starts[ATLAS]["conversation_id"], starts[ATLAS]["full"], starts[ATLAS]["actor"]), ("conv-ses-a", 0, "system"))
        ends = self.events("process_end")
        self.assertEqual([(e["agent_id"], e["refs"]["duration_s"]) for e in ends], [(ATLAS, 1800.0)])
        self.assertEqual(ends[0]["summary"], "claude process ended: compaction after 1800 s")
        phases = {e["refs"]["phase"]: e for e in self.events("compaction")}
        self.assertEqual(set(phases), {"requested", "filed", "opened"})
        self.assertEqual((phases["filed"]["actor"], phases["filed"]["agent_id"]), ("agent:" + ATLAS, ATLAS))
        self.assertEqual(phases["filed"]["summary"], "compaction filed: Drafting the Linden reply")
        self.assertEqual((phases["opened"]["refs"]["prev_conversation"], phases["opened"]["refs"]["next_conversation"]),
                         ("conv-ses-a", "conv-new"))
        self.assertEqual(phases["opened"]["conversation_id"], "conv-new")
        self.assertEqual(phases["requested"]["conversation_id"], "conv-ses-a")
        # the process that was running ends later: its end is added, its start is not repeated
        before = self.counts()
        self.ops.update("native_sessions", {"id": "ses-h"}, ended_at=at(11), end_reason="stopped")
        self.run_records()
        self.assertEqual(self.counts()[0], before[0] + 1)
        self.assertEqual(len(self.events("process_start")), 2)
        self.assertEqual(len(self.events("process_end")), 2)

    # ---- the rows themselves
    def populate(self):
        self.ops.signoff("s1", ATLAS, state="applied", applied_at=at(9, 16), job="j1",
                         decision={"at": at(9, 15), "by": OWNER, "kind": "approve"})
        self.ops.job("j1", "succeeded", created=at(9, 16), updated=at(9, 17))
        self.ops.note("n1", "s1", OWNER, "Looks right", created=at(9, 14))
        self.ops.message("m1", OWNER, ATLAS, "Please send it today")
        self.ops.comment("c1", OWNER, "Confirmed", agents=[ATLAS])
        self.ops.event(agents=[ATLAS], created=at(10, 20))
        self.ops.receipt(OWNER, "notes_create", {"document": {"metadata": {"title": "Daily"}}}, "kr")

    def test_ids_formats_and_flags_follow_the_contract(self):
        self.populate()
        self.run_records()
        rows = self.events()
        self.assertGreaterEqual(len(rows), 6)
        for row in rows:
            self.assertEqual(row["id"], hashlib.sha256(f"{row['source']}|{row['kind']}|{self.sub_of(row)}".encode()).hexdigest()[:32])
            self.assertRegex(row["ts"], TS_FORMAT)
            self.assertTrue(row["ts_end"] is None or TS_FORMAT.match(row["ts_end"]))
            self.assertTrue(row["summary"] and len(row["summary"]) <= 200 and "\n" not in row["summary"])
            self.assertEqual(row["producer"], "records")
            self.assertRegex(row["actor"], r"^(owner|system|agent:[\w-]+)$")
            self.assertIn(row["kind"], records.KINDS)
            self.assertEqual(row["full"], records.FULL[row["kind"]])
            self.assertTrue(row["source"].startswith("db:"))
            if row["agent_id"]:
                self.assertIn(row["agent_id"], row["agents"])
        self.assertEqual({r["kind"] for r in rows}, {"signoff_answered", "signoff_note", "signoff_outcome", "agent_message",
                                                     "thread_comment", "inbox_event", "owner_action"})
        outcome, = self.events("signoff_outcome")
        self.assertEqual(outcome["id"], hashlib.sha256(b"db:signoffs#s1|signoff_outcome|applied").hexdigest()[:32])
        self.assertEqual({r[0] for r in self.trace.execute("SELECT id FROM events")},
                         {r[0] for r in self.trace.execute("SELECT id FROM events_text")})

    def sub_of(self, row):
        """The sub part of an event's id: the one of the candidates that reproduces it."""
        for sub in ("", "decision", "applied", "amend", "attention", "notification_dismiss", "signoff_snooze", "requested", "filed",
                    "opened"):
            if row["id"] == records.event_id(row["source"], row["kind"], sub):
                return sub
        self.fail(f"no known sub reproduces the id of {row['source']} {row['kind']}")

    def test_a_long_text_is_one_line_of_at_most_200_characters(self):
        long_text = ("Please read the whole thread about the Linden closing and answer each question in order. " * 8).strip()
        self.ops.message("m-long", OWNER, ATLAS, long_text + "\n\nSecond paragraph.")
        self.run_records()
        message, = self.events("agent_message")
        self.assertEqual(len(message["summary"]), 200)
        self.assertTrue(message["summary"].endswith("…"))
        self.assertNotIn("\n", message["summary"])
        self.assertIn(message["id"], self.search("paragraph"))        # the whole text is searchable, not only the line

    def test_a_rerun_adds_no_rows_and_a_new_row_adds_only_itself(self):
        self.populate()
        first = self.run_records()
        counts = self.counts()
        snapshot = {r["id"]: tuple(r) for r in self.trace.execute("SELECT * FROM events")}
        self.assertGreater(first.written, 0)
        second = self.run_records()
        self.assertEqual(self.counts(), counts)
        self.assertEqual({r["id"]: tuple(r) for r in self.trace.execute("SELECT * FROM events")}, snapshot)
        self.assertEqual(self.trace.execute("SELECT count(*) FROM index_state WHERE producer='records'").fetchone()[0],
                         len(records.SOURCES) + 1 - len(second.skipped))      # one position per source, and the logic version
        self.ops.message("m2", OWNER, ATLAS, "One more thing", created=at(12))     # a message, and its inbox delivery
        self.run_records()
        self.assertEqual(self.counts(), (counts[0] + 2, counts[1] + 2, counts[2] + 2))
        self.assertEqual(len(self.events("agent_message")), 2)

    def test_each_source_reads_in_its_own_read_unit_and_never_writes(self):
        self.populate()
        calls = []

        class ReadOnly:
            def __init__(self, database):
                self.database = database

            @contextmanager
            def read(self):
                calls.append("read")
                with self.database.read() as uow:
                    yield uow

            def __getattr__(self, name):
                raise AssertionError(f"the records producer must not use {name}")

        records.index_records(ReadOnly(self.ops.database), self.trace)
        self.assertEqual(len(calls), len(records.SOURCES))
        with self.ops.database.read() as uow:
            with self.assertRaises(sqlite3.OperationalError):
                uow.connection.execute("INSERT INTO principals (id, kind, display_name, created_at, updated_at) "
                                       "VALUES ('x','agent','x','t','t')")

    def test_the_budget_slices_the_first_build_and_the_slices_add_up(self):
        self.populate()
        whole = sqlite3.connect(":memory:")
        records.ensure_schema(whole)
        records.index_records(self.ops.database, whole)
        clock = iter(range(1000))
        slices = 0
        while True:
            result = self.run_records(budget_seconds=1, monotonic=lambda: next(clock))
            slices += 1
            self.assertLess(slices, 50)
            if not result.more:
                break
        self.assertGreater(slices, 1)
        sliced = {r[0] for r in self.trace.execute("SELECT id FROM events")}
        self.assertEqual(sliced, {r[0] for r in whole.execute("SELECT id FROM events")})
        whole.close()

    def test_a_source_that_fails_does_not_stop_the_others(self):
        self.populate()

        def broken(ctx, pos):
            raise ValueError("a row this source cannot read")

        sources = tuple((name, broken if name == "db:agent_messages" else fn) for name, fn in records.SOURCES)
        with mock.patch.object(records, "SOURCES", sources), self.assertLogs(records.LOG, "ERROR"):
            result = self.run_records()
        self.assertEqual(list(result.errors), ["db:agent_messages"])
        self.assertIn("a row this source cannot read", result.errors["db:agent_messages"])
        self.assertEqual(self.events("agent_message"), [])
        self.assertEqual(len(self.events("signoff_outcome")), 1)                  # the sources before and after it ran
        self.assertEqual(len(self.events("thread_comment")), 1)
        self.assertIsNone(records.get_position(self.trace, records.PRODUCER, "db:agent_messages"))   # it is read again next time
        self.assertEqual(self.run_records().errors, {})
        self.assertEqual(len(self.events("agent_message")), 1)

    def test_a_new_logic_version_rebuilds_this_producers_rows_only(self):
        self.populate()
        self.run_records()
        self.trace.execute("INSERT INTO events (id, ts, actor, kind, summary, full, source, producer) "
                           "VALUES ('f' || hex(randomblob(15)), '2026-11-24T10:00:00.000000Z', 'owner', 'owner_message', 'hi', 1, "
                           "'archive:claude/x#0+10', 'transcript')")
        self.trace.commit()
        counts = self.counts()
        with mock.patch.object(records, "LOGIC_VERSION", records.LOGIC_VERSION + 1):
            result = self.run_records()
            self.assertTrue(result.rebuilt)
            self.assertEqual(records.get_version(self.trace), records.LOGIC_VERSION)
            self.assertFalse(self.run_records().rebuilt)                         # and only once
        self.assertEqual(self.counts(), counts)                                  # rebuilt to the same rows
        self.assertEqual(self.trace.execute("SELECT count(*) FROM events WHERE producer='transcript'").fetchone()[0], 1)


class StoreHelpersTests(unittest.TestCase):
    def test_norm_ts_reads_every_form_the_app_uses(self):
        for value in ("2026-11-24T10:00:00Z", "2026-11-24T10:00:00.5Z", "2026-11-24 10:00:00", "2026-11-24T06:00:00-04:00",
                      1795600800, 1795600800.0, 1795600800000, "1795600800"):
            self.assertRegex(records.norm_ts(value), TS_FORMAT)
        self.assertEqual(records.norm_ts("2026-11-24T06:00:00-04:00"), "2026-11-24T10:00:00.000000Z")
        self.assertEqual(records.norm_ts(1795600800000), records.norm_ts(1795600800))
        self.assertIsNone(records.norm_ts(None))
        self.assertIsNone(records.norm_ts(""))
        with self.assertRaises(ValueError):
            records.norm_ts("not a time")

    def test_upsert_replaces_an_event_and_its_rows(self):
        conn = sqlite3.connect(":memory:")
        records.ensure_schema(conn)
        event = records.make_event("db:x#1", "agent_message", "", "2026-11-24T10:00:00.000000Z", "owner", "first",
                                   agents=["a1"], body="first text", searchable=True)
        records.upsert(conn, [event])
        again = records.make_event("db:x#1", "agent_message", "", "2026-11-24T10:00:00.000000Z", "owner", "second",
                                   agents=["a2"], body="second text", searchable=True)
        self.assertEqual(again["id"], event["id"])
        records.upsert(conn, [again, again])
        self.assertEqual(conn.execute("SELECT count(*) FROM events").fetchone()[0], 1)
        self.assertEqual([r[0] for r in conn.execute("SELECT agent_id FROM event_agents")], ["a2"])
        self.assertEqual([r[0] for r in conn.execute("SELECT text FROM events_text")], ["second\nsecond text"])
        with self.assertRaises(ValueError):
            records.make_event("db:x#2", "tool_call", "", "2026-11-24T10:00:00.000000Z", "owner", "not a records kind")


if __name__ == "__main__":
    unittest.main()
