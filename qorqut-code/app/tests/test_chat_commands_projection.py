from types import SimpleNamespace
import unittest

from qorqut.native_chat import projection


def record(text, uuid, offset=0):
    value = {"type": "user", "uuid": uuid, "sessionId": "s1", "timestamp": "2026-11-04T10:00:00Z",
             "message": {"role": "user", "content": text}}
    return SimpleNamespace(kind="json", value=value, offset=offset, length=10)


class CommandRecordTest(unittest.TestCase):
    def feed(self, text):
        return projection.Projector("claude", "s1").feed(record(text, "u1"))

    def test_a_slash_command_shows_as_the_owner_typed_it(self):
        result = self.feed("<command-name>/compact</command-name>\n            <command-message>compact</command-message>\n"
                           "            <command-args>keep only decisions</command-args>")
        self.assertEqual((result.entry.speaker, result.entry.text), (projection.SPEAKER_USER, "/compact keep only decisions"))
        bare = self.feed("<command-name>/cost</command-name>\n<command-message>cost</command-message>\n<command-args></command-args>")
        self.assertEqual(bare.entry.text, "/cost")

    def test_a_command_does_not_open_a_turn(self):
        projector = projection.Projector("claude", "s1")
        projector.feed(record("<command-name>/clear</command-name>\n<command-args></command-args>", "u1"))
        self.assertIsNone(projector.state.origin)

    def test_command_output_and_reminders_stay_hidden(self):
        for text in ("<local-command-stdout>Not enough messages to compact.</local-command-stdout>",
                     "<system-reminder>x</system-reminder>", "<command-name></command-name>"):
            result = self.feed(text)
            self.assertIsNone(result.entry, text)


def answer(blocks, message="msg_1", stop="end_turn"):
    """One record of a Claude message: Claude Code writes its thinking and its text as records of their own."""
    value = {"type": "assistant", "uuid": f"{message}-{blocks[0]['type']}", "sessionId": "s1", "timestamp": "2026-12-21T10:00:00Z",
             "message": {"role": "assistant", "id": message, "stop_reason": stop, "content": blocks}}
    return SimpleNamespace(kind="json", value=value, offset=20, length=10)


THINKING = [{"type": "thinking", "thinking": "Let me look."}]
SAID = [{"type": "text", "text": "Done."}]


class ThinkingFirstTest(unittest.TestCase):
    """The thinking record is already marked as the end of the turn; the reply that follows keeps who started it."""

    def projector(self, state=None):
        return projection.Projector("claude", "s1", state, resolver=lambda marker, kind: kind)

    def test_the_reply_keeps_who_started_the_turn(self):
        for text, origin, work in (("How is it going?", projection.ORIGIN_USER, True),
                                   (projection.marker_text("marker-01", "inbox_nudge", "Look."), projection.ORIGIN_NUDGE, False),
                                   (projection.marker_text("marker-02", "reminder", "Due."), projection.ORIGIN_SYSTEM, False)):
            with self.subTest(origin=origin):
                projector = self.projector()
                projector.feed(record(text, "u1"))
                self.assertIsNone(projector.feed(answer(THINKING)).completion)
                saved = projector.state.dump()  # indexing can stop between the two records
                done = self.projector(projection.ProjectorState.load(saved)).feed(answer(SAID)).completion
                self.assertEqual((done.origin, done.user_work), (origin, work))

    def test_a_turn_that_ends_with_thinking_only_stays_silent_and_the_next_one_starts_fresh(self):
        projector = self.projector()
        projector.feed(record("How is it going?", "u1"))
        projector.feed(answer(THINKING))
        following = projector.feed(record(projection.marker_text("marker-01", "inbox_nudge", "Look."), "u2"))
        self.assertTrue(following.silent_end)
        done = projector.feed(answer(SAID, "msg_2")).completion
        self.assertEqual((done.origin, done.user_work), (projection.ORIGIN_NUDGE, False))

    def test_an_input_between_the_two_records_drops_what_was_kept(self):
        projector = self.projector()
        projector.feed(record("How is it going?", "u1"))
        projector.feed(answer(THINKING))
        projector.feed(record(projection.marker_text("marker-01", "inbox_nudge", "Look."), "u2"))
        done = projector.feed(answer(SAID)).completion
        self.assertEqual((done.origin, done.user_work), (projection.ORIGIN_NUDGE, False))

    def test_a_state_saved_before_this_loads_without_it(self):
        saved = projection.ProjectorState().dump()
        del saved["ended"]
        self.assertIsNone(projection.ProjectorState.load(saved).ended)


def codex(payload, offset):
    return SimpleNamespace(kind="json", value={"type": "event_msg", "timestamp": "2026-11-28T16:42:00Z", "payload": payload},
                           offset=offset, length=10)


class CodexUserMessageTest(unittest.TestCase):
    """No Codex user message is special: Qorqbot sends no first command of its own, so ``$role`` is ordinary text."""

    def projector(self):
        projector = projection.Projector("codex", "s1")
        projector.feed(SimpleNamespace(kind="json", value={"type": "session_meta", "payload": {"id": "s1"}}, offset=0, length=10))
        return projector

    def test_a_dollar_role_message_is_an_ordinary_message_that_opens_a_turn_in_both_record_forms(self):
        for offset, payload in ((10, {"type": "user_message", "message": "$role"}),
                                (20, {"type": "item_completed", "item": {"type": "UserMessage", "id": "u-role",
                                                                         "content": [{"type": "text", "text": " $role\n"}]}})):
            with self.subTest(payload=payload["type"]):
                projector = self.projector()
                result = projector.feed(codex(payload, offset))
                self.assertEqual((result.entry.speaker, result.entry.text.strip(), result.entry.command),
                                 (projection.SPEAKER_USER, "$role", False))
                self.assertEqual(projector.state.origin, projection.ORIGIN_USER)


class InterruptRecordTest(unittest.TestCase):
    """A Stop is recorded by Claude Code as a user message; it is not something the owner said."""

    @staticmethod
    def stopped(text, uuid, blocks=True):
        content = [{"type": "text", "text": text}] if blocks else text
        value = {"type": "user", "uuid": uuid, "sessionId": "s1", "timestamp": "2026-11-19T10:00:00Z", "parentUuid": "p",
                 "message": {"role": "user", "content": content}}
        return SimpleNamespace(kind="json", value=value, offset=0, length=10)

    def test_a_recorded_stop_is_dropped_in_both_of_its_forms_and_in_both_content_shapes(self):
        for text in ("[Request interrupted by user]", "[Request interrupted by user for tool use]", "  [Request interrupted by user]\n"):
            for blocks in (True, False):
                result = projection.Projector("claude", "s1").feed(self.stopped(text, "u1", blocks))
                self.assertIsNone(result.entry, (text, blocks))
                self.assertTrue(result.hidden, (text, blocks))

    def test_it_ends_the_stopped_turn_so_the_next_one_starts_fresh(self):
        projector = projection.Projector("claude", "s1")
        projector.feed(record("do the long thing", "u0"))
        self.assertEqual(projector.state.origin, projection.ORIGIN_USER)
        projector.feed(self.stopped("[Request interrupted by user]", "u1"))
        self.assertIsNone(projector.state.origin)
        self.assertFalse(projector.state.work)

    def test_text_that_only_mentions_it_is_still_what_the_owner_typed(self):
        for text in ("please [Request interrupted by user] ok", "stop"):
            result = projection.Projector("claude", "s1").feed(self.stopped(text, "u2"))
            self.assertEqual((result.entry.speaker, result.entry.text), (projection.SPEAKER_USER, text))


class FillerRecordTest(unittest.TestCase):
    """Resuming a conversation whose last turn was stopped makes Claude Code write a filler reply; the agent did not say it."""

    @staticmethod
    def said(text, uuid, model="<synthetic>", stop="stop_sequence"):
        value = {"type": "assistant", "uuid": uuid, "sessionId": "s1", "timestamp": "2026-11-19T10:00:00Z", "parentUuid": "p",
                 "message": {"id": "m-" + uuid, "role": "assistant", "model": model, "stop_reason": stop,
                             "content": [{"type": "text", "text": text}]}}
        return SimpleNamespace(kind="json", value=value, offset=0, length=10)

    def test_the_filler_is_hidden_and_changes_no_turn(self):
        projector = projection.Projector("claude", "s1")
        result = projector.feed(self.said("No response requested.", "a1"))
        self.assertIsNone(result.entry)
        self.assertTrue(result.hidden)
        self.assertIsNone(result.completion)
        projector.feed(record("what was the word?", "u1"))
        self.assertEqual(projector.state.origin, projection.ORIGIN_USER)
        projector.feed(self.said("No response requested.", "a2"))
        self.assertEqual(projector.state.origin, projection.ORIGIN_USER, "a filler never ends the owner's turn")

    def test_the_same_words_from_the_agent_and_other_notices_of_the_client_stay_visible(self):
        for text, model in (("No response requested.", "claude-opus-4-7"), ("You've hit your usage limit.", "<synthetic>")):
            result = projection.Projector("claude", "s1").feed(self.said(text, "a3", model))
            self.assertEqual((result.entry.speaker, result.entry.text), (projection.SPEAKER_AGENT, text), (text, model))


if __name__ == "__main__":
    unittest.main()
