"""On-call's start block and live feed: what the session is given about the owner and Ordubashy."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import new_id

from qorqut.domains.owner_inputs import OwnerInputs
from qorqut.native_chat import projection, store
from qorqut.native_chat.contracts import InputRequest, STATE_SUBMITTED, STATE_SUBMITTING
from qorqut.oncall import feed, ports, startup

from private_thread_runtime import build_runtime, create, invoke, reply, source
import test_owner_inputs

PREFACE = "Qorqut owner message via Telegram (correlation c1). The same message is in your inbox; handle it once."


def stamp(minutes_ago):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat(timespec="microseconds").replace("+00:00", "Z")


class Gate:
    def __init__(self):
        self.notes, self.fail_on = [], None

    def note(self, session_id, note):
        if self.fail_on and self.fail_on in note.text:
            self.fail_on = None
            raise RuntimeError("the pane is away")
        if any(found.key == note.key for found in self.notes):
            return False
        self.notes.append(note)
        return True


class OnCallFeedTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        runtime.registry = runtime.application.registry
        runtime.resolver = None
        self.archives = {}
        runtime.native_chat = SimpleNamespace(indexer=SimpleNamespace(archive=lambda profile: self.archives[profile["agent_id"]]))
        OwnerInputs(runtime).register()
        self.owner, self.lead, self.worker = (ctx.principal_id for ctx in (runtime.owner, runtime.coordinator, runtime.worker))
        context = patch.object(startup.expert_startup, "startup_text", lambda application, resolver: "# Startup context")
        context.start()
        self.addCleanup(context.stop)
        self.gate = Gate()
        self.session = ports.Session("s1", stamp(0), "sonnet", "low")

    # ----- fixtures --------------------------------------------------------------------------------------------------

    def send(self, conn, session, text, source_key):
        """One delivered owner input, as Chat or Telegram admits it."""
        kind = "telegram" if source_key.startswith("telegram:") else "chat"
        request = InputRequest(self.lead, kind, source_key, text, principal_id=self.owner if kind == "chat" else None)
        identity = store.insert_input(conn, session, request, store.request_hash(request), state=STATE_SUBMITTING)["id"]
        store.settle_input(conn, identity, STATE_SUBMITTED, None, {}, (STATE_SUBMITTING,))
        return identity

    def turn(self, text, minutes_ago=0, *, via="chat", key=None, matched=True, redacted=False):
        archive = self.archives.setdefault(self.lead, test_owner_inputs.Archive())
        uuid = new_id()
        offset = archive.add(text, uuid)
        lineage = projection.Lineage(self.lead, "claude", "session", "archive")
        when = stamp(minutes_ago)
        with self.runtime.database.transaction() as uow:
            conn = uow.connection
            session = test_owner_inputs.OwnerInputsTests.session(conn, self.lead)
            source = f"telegram:{new_id()}" if via == "telegram" else store.chat_source_key(self.owner, key or new_id())
            matched = matched and not redacted  # a possibly private turn is never matched to its input
            delivered = self.send(conn, session, text, source) if matched else None
            conn.execute(
                "INSERT INTO native_owner_turns(id,agent_id,provider,conversation_id,archive_id,identity_kind,identity_key,receipt_id,"
                "raw_offset,raw_length,occurred_at,indexed_at,chars,input_id,via,redacted) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (lineage.turn_id("native_id", uuid), self.lead, "claude", "session", "archive", "native_id", uuid, "receipt",
                 offset, 10, when, when, 0 if redacted else len(text), delivered, via if matched else "typed", int(redacted)))

    def said(self, text, minutes_ago=0, *, work=True):
        archive = self.archives.setdefault(self.lead, test_owner_inputs.Archive())
        uuid = new_id()
        offset = archive.add(text, uuid, "assistant")
        with self.runtime.database.transaction() as uow:
            test_owner_inputs.OwnerInputsTests.session(uow.connection, self.lead)
            store.insert_reply(uow.connection, lineage=projection.Lineage(self.lead, "claude", "session", "archive"),
                               kind="native_id", key=uuid, session_id=None, receipt_id="receipt", offset=offset, length=10,
                               completed_at=stamp(minutes_ago), preview=text[:180], origin="user" if work else "nudge",
                               user_work=work)

    def question(self, title, *, ctx=None):
        return invoke(self.runtime, "signoffs_input_create", {"request_key": new_id(), "form": {
            "title": title, "explanation": "Which one?", "kind": "question", "selection_mode": "none"}},
            ctx=ctx or self.runtime.worker)["signoff"]

    def answer(self, signoff, text, *, key=None):
        """The owner's answer to a question Signoff; its words are kept as a note on it."""
        result = self.runtime.signoffs.respond(
            self.runtime.owner, signoff["id"], proposal_revision=signoff["proposal_revision"], payload_hash=signoff["payload_hash"],
            expected_status_revision=signoff["status_revision"], idempotency_key=key or new_id(), notes=text)
        self.assertEqual("ok", result.status, result.error)

    def line(self, signoff, text, *, key=None):
        """The owner's line in the private thread on a Signoff."""
        invoke(self.runtime, "owner_conversation_send", {"source": source(signoff), "text": text}, key=key)

    def start(self):
        text, cursor = startup.start_block(self.runtime)
        running = feed.Feed(self.runtime, self.gate)
        running.start(self.session, cursor)
        return text, running

    def texts(self):
        return [note.text for note in self.gate.notes]

    # ----- the start block ---------------------------------------------------------------------------------------------

    def test_start_block_holds_the_owners_messages_and_the_replies_from_the_oldest_of_them(self):
        self.said("Before anything the owner wrote", 90)
        self.turn("Ship the release", 60)
        self.said("Released.", 59)
        self.turn(f"{PREFACE}\n\n[Telegram message m1]\nHow is the build?", 50, via="telegram")
        self.said("Checked the queue.", 40, work=False)
        self.turn("Qorqbot was just updated on this machine.", 30)
        self.turn("A password", 20, redacted=True)
        self.said("I saved the password.", 19)
        self.answer(self.question("Pick a colour"), "Blue")

        text, _ = startup.start_block(self.runtime)

        self.assertTrue(text.startswith("# On-call\n"))
        self.assertIn("# Startup context", text)
        section = text[text.index("## Latest messages"):]
        for expected in ('owner in chat: """Ship the release"""', 'Ordubashy answering the owner: """Released."""',
                         'owner on Telegram: """How is the build?"""', 'Ordubashy on his own: """Checked the queue."""',
                         'owner in a note on the signoff "Pick a colour": """Blue"""'):
            self.assertIn(expected, section)
        for absent in ("Before anything", "just updated", "password", "correlation"):
            self.assertNotIn(absent, section)
        self.assertLess(section.index("Ship the release"), section.index("How is the build?"))
        self.assertLess(section.index("How is the build?"), section.index("Blue"))

    def test_start_block_keeps_twenty_messages_and_fits_the_rest_under_the_cap(self):
        self.turn("The twenty-first newest", 500)
        for number in range(20):
            self.turn(f"Message {number} " + "m" * 2500, 400 - number)
        for number in range(30):
            self.said(f"Answer {number} " + "a" * 2500, 300 - number)
        for number in range(40):
            self.said(f"Background {number} " + "b" * 900, 200 - number, work=False)

        text, _ = startup.start_block(self.runtime)
        section = text[text.index("## Latest messages"):]

        self.assertLessEqual(len(section), startup.SECTION_CHARACTERS)
        self.assertNotIn("twenty-first", section)
        self.assertEqual(20, sum(f"Message {number} m" in section for number in range(20)))
        self.assertIn("[cut here: the first 2000 of", section)
        # The answers to the owner come first, newest first; no background reply takes the place of one.
        self.assertIn("Answer 29 ", section)
        self.assertNotIn("Answer 0 ", section)
        self.assertNotIn("Background", section)
        kept = sum(f"Answer {number} a" in section for number in range(30))
        self.assertIn(startup.LEFT_OUT.format(count=70 - kept), section)

    def test_start_block_cuts_a_background_reply_shorter(self):
        self.turn("Go", 10)
        self.said("Background " + "b" * 900, 5, work=False)

        text, _ = startup.start_block(self.runtime)

        self.assertIn(f"[cut here: the first {startup.BACKGROUND_CHARACTERS} of", text)
        self.assertNotIn("b" * 301, text)

    # ----- the feed -----------------------------------------------------------------------------------------------------

    def test_feed_delivers_what_is_new_once_and_in_order(self):
        self.turn("Old message", 5)
        self.said("Old reply", 4)
        self.answer(self.question("Old question"), "Old note")
        open_question = self.question("Which room?")
        _, running = self.start()

        self.turn("New message", 3)
        self.said("Done.", 2)
        self.said("Filed the notes.", 1, work=False)
        self.turn(f"{PREFACE}\n\n[Telegram message m2]\n[In reply to Ordubashy m1: \"Done.\"]\nThanks", 0.5, via="telegram")
        raised = self.question("Which day?", ctx=self.runtime.coordinator)
        self.question("A worker's own question")
        self.answer(open_question, "Make it Tuesday")
        running.poll()
        running.poll()

        self.assertEqual(['user texted to Ordubashy: """New message"""',
                          'Ordubashy answered the owner: """Done."""',
                          'Ordubashy wrote this while working on his own: """Filed the notes."""',
                          'user texted to Ordubashy: """Thanks"""',
                          f'Ordubashy raised a new signoff: "Which day?" (question; signoff id {raised["id"]})',
                          'user texted to Ordubashy: """Make it Tuesday""" (a note on the signoff "Which room?")'], self.texts())
        self.assertEqual([ports.NOTE_OWNER_TEXT, ports.NOTE_REPLY, ports.NOTE_REPLY, ports.NOTE_OWNER_TEXT,
                          ports.NOTE_SIGNOFF, ports.NOTE_OWNER_TEXT], [note.kind for note in self.gate.notes])

    def test_feed_leaves_out_what_oncall_sent_and_the_next_session_knows_it(self):
        _, running = self.start()
        signoff = self.question("Which day?", ctx=self.runtime.coordinator)
        running.poll()
        self.gate.notes.clear()

        self.turn("Sent through On-call", key="oncall-s1-1")
        # The same text whose record was not matched to its input: still On-call's.
        self.turn("Sent through On-call", matched=False)
        self.answer(signoff, "Answered through On-call", key="oncall-s1-2")
        running.poll()

        self.assertEqual([], self.texts())
        text, _ = startup.start_block(self.runtime)
        self.assertIn("Sent through On-call", text)
        self.assertIn("Answered through On-call", text)

    def test_feed_passes_over_an_old_conversation_indexed_late_and_a_private_turn(self):
        _, running = self.start()

        self.turn("From last week", 60 * 24 * 7)
        self.said("Last week's reply", 60 * 24 * 7)
        self.turn("A secret", redacted=True)
        self.said("I noted the secret.")
        running.poll()

        self.assertEqual([], self.texts())

    def test_private_threads_are_messages_between_the_two(self):
        signoff = create(self.runtime, "Asked in the thread")
        reply(self.runtime, signoff, "Answered in the thread")
        reply(self.runtime, signoff, "Unasked thread news")

        text, running = self.start()
        self.line(signoff, "Typed in the thread")
        self.line(signoff, "Typed by On-call", key="oncall-s1-3")
        reply(self.runtime, signoff, "Noted")
        running.poll()

        for expected in ('owner on the signoff "Example": """Asked in the thread"""',
                         'Ordubashy answering the owner on the signoff "Example": """Answered in the thread"""',
                         'Ordubashy on his own on the signoff "Example": """Unasked thread news"""'):
            self.assertIn(expected, text)
        self.assertEqual(['user texted to Ordubashy: """Typed in the thread""" (on the signoff "Example")',
                          'Ordubashy answered the owner on the signoff "Example": """Noted"""'], self.texts())

    def test_the_same_words_in_two_places_are_passed_on_once(self):
        ship, blue, tell, again, later = (
            f"{words}, and let the whole team know about it" for words in ("Ship it", "Blue", "Tell them", "Again", "Later"))
        signoff = create(self.runtime, ship)
        self.turn(ship)

        text, running = self.start()
        self.assertEqual(1, text.count(f'"""{ship}"""'))

        # The second place may be read in the same poll as the first, or a later one.
        self.turn(blue)
        self.line(signoff, blue)
        running.poll()
        self.line(signoff, tell)
        running.poll()
        self.turn(tell)
        self.line(signoff, ship)  # the start block has it from chat
        # Said twice in one place, or minutes apart, it was said twice.
        self.turn(again)
        self.turn(again)
        self.turn(later, 6)
        self.line(signoff, later)
        running.poll()

        texts = " ".join(self.texts())
        self.assertEqual([0, 1, 1, 2, 2], [texts.count(words) for words in (ship, blue, tell, again, later)])

    def test_a_short_answer_in_two_places_is_passed_on_twice(self):
        signoff = create(self.runtime, "Yes")
        self.turn("Yes")

        text, running = self.start()
        self.turn("Go on")
        self.line(signoff, "Go on")
        running.poll()

        self.assertEqual(2, text.count('"""Yes"""'))
        self.assertEqual(2, " ".join(self.texts()).count('"""Go on"""'))

    def test_feed_survives_a_failed_handover_and_says_nothing_after_stop(self):
        _, running = self.start()
        self.turn("First", 2)
        self.said("Second", 1)
        self.gate.fail_on = "Second"

        running.poll()
        self.assertEqual(['user texted to Ordubashy: """First"""'], self.texts())
        running.poll()
        self.assertEqual(['user texted to Ordubashy: """First"""', 'Ordubashy answered the owner: """Second"""'], self.texts())

        running.stop()
        self.said("After Stop")
        running.poll()
        self.assertEqual(2, len(self.gate.notes))


if __name__ == "__main__":
    unittest.main()
