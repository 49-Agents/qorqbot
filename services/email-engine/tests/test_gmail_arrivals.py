"""Gmail ``account_arrivals``: the history cursor, what counts as an arrival, batching and failure behaviour.

Offline: ``test_gmail_fake.FakeGoogle`` answers over an ``httpx.MockTransport``. All values are synthetic.
"""

import unittest

from engine_email.fastmail import ProviderError
from engine_email.gmail import ARRIVAL_BATCH, Gmail
from test_gmail_fake import ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, FakeGoogle, mail

T0 = 1_772_445_600_000


class ArrivalCase(unittest.TestCase):
    def setUp(self):
        self.google = FakeGoogle()
        self.gmail = Gmail("g0123456789abcdef", ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, transport=self.google.transport)
        self.addCleanup(self.gmail.close)

    def start(self):
        return self.gmail.account_arrivals(None)["cursor"]

    def error_of(self, call, *args, **kwargs):
        with self.assertRaises(ProviderError) as caught:
            call(*args, **kwargs)
        return caught.exception


class ArrivalTests(ArrivalCase):
    def test_no_cursor_starts_from_now_with_no_items(self):
        self.google.deliver(mail())
        result = self.gmail.account_arrivals(None)
        self.assertEqual(result, {"cursor": str(self.google.history_id), "items": []})
        self.assertEqual(self.google.calls("GET", "^/history$"), [])

    def test_only_mail_after_the_cursor_is_reported_oldest_first(self):
        self.google.deliver(mail(subject="Before"))
        cursor = self.start()
        first = self.google.deliver(mail(sender="Ann <ann@example.test>", subject="First"), thread="t-1", internal=T0)
        second = self.google.deliver(mail(sender="bob@example.test", subject="Second"), thread="t-2", internal=T0 + 60_000)
        result = self.gmail.account_arrivals(cursor)
        self.assertEqual(result["items"], [
            {"message_id": first, "thread_id": "t-1", "sender": "Ann <ann@example.test>", "subject": "First",
                "received_at": "2026-03-02T10:00:00Z"},
            {"message_id": second, "thread_id": "t-2", "sender": "bob@example.test", "subject": "Second",
                "received_at": "2026-03-02T10:01:00Z"}])
        self.assertEqual(result["cursor"], str(self.google.history_id))
        again = self.gmail.account_arrivals(result["cursor"])
        self.assertEqual(again, {"cursor": result["cursor"], "items": []})
        call = self.google.calls("GET", "^/history$")[0]
        self.assertEqual((call.param("startHistoryId"), call.param("historyTypes"), call.param("labelId")),
            (cursor, "messageAdded", "INBOX"))

    def test_mail_the_account_sent_or_drafted_or_that_is_not_in_the_inbox_is_not_an_arrival(self):
        cursor = self.start()
        wanted = self.google.deliver(mail(subject="Real"), ("INBOX", "UNREAD"))
        self.google.deliver(mail(subject="To myself"), ("INBOX", "SENT"))
        self.google.deliver(mail(subject="A draft"), ("INBOX", "DRAFT"))
        self.google.deliver(mail(subject="Spam"), ("SPAM", "UNREAD"))
        self.google.deliver(mail(subject="Archived on arrival"), ("UNREAD",))
        items = self.gmail.account_arrivals(cursor)["items"]
        self.assertEqual([item["message_id"] for item in items], [wanted])

    def test_a_message_in_two_records_is_reported_once(self):
        cursor = self.start()
        identity = self.google.deliver(mail())
        self.google.history.append({**self.google.history[-1], "id": str(self.google.history_id + 1)})
        self.google.history_id += 1
        self.assertEqual([item["message_id"] for item in self.gmail.account_arrivals(cursor)["items"]], [identity])

    def test_a_cursor_google_no_longer_knows_returns_the_current_position(self):
        cursor = self.start()
        self.google.deliver(mail())
        self.google.history_floor = self.google.history_id + 5
        result = self.gmail.account_arrivals(cursor)
        self.assertEqual(result, {"cursor": str(self.google.history_id), "items": []})

    def test_a_cursor_that_is_not_a_history_id_returns_the_current_position(self):
        self.google.deliver(mail())
        for cursor in ("", "abc", "12.5", "-3", 7, None):
            with self.subTest(cursor=cursor):
                self.assertEqual(self.gmail.account_arrivals(cursor), {"cursor": str(self.google.history_id), "items": []})
        self.assertEqual(self.google.calls("GET", "^/history$"), [])

    def test_a_message_deleted_before_it_was_read_is_skipped(self):
        cursor = self.start()
        gone = self.google.deliver(mail(subject="Gone"))
        kept = self.google.deliver(mail(subject="Kept"))
        del self.google.messages[gone]
        result = self.gmail.account_arrivals(cursor)
        self.assertEqual([item["message_id"] for item in result["items"]], [kept])
        self.assertEqual(result["cursor"], str(self.google.history_id))

    def test_sender_and_subject_are_decoded_cleaned_and_bounded(self):
        cursor = self.start()
        self.google.deliver(mail(sender="=?utf-8?b?WsOrIEjDtnJlcg==?= <zoe@example.test>", subject="=?utf-8?q?Gr=C3=BC=C3=9Fe?= and\tmore"))
        self.google.deliver(mail(sender="x" * 400 + "@example.test", subject="s" * 500))
        first, second = self.gmail.account_arrivals(cursor)["items"]
        self.assertEqual((first["sender"], first["subject"]), ("Zë Hörer <zoe@example.test>", "Grüße and more"))
        self.assertEqual((len(second["sender"]), len(second["subject"])), (200, 300))

    def test_a_failing_history_or_message_read_raises_so_the_cursor_is_not_advanced(self):
        cursor = self.start()
        self.google.deliver(mail())
        self.google.fail("GET", "/history", 503)
        self.assertEqual(self.error_of(self.gmail.account_arrivals, cursor).code, "unavailable")
        self.google.fail("GET", "/history", 401, times=2)
        self.assertEqual(self.error_of(self.gmail.account_arrivals, cursor).code, "reconnect_required")
        self.google.fail("GET", r"/messages/m[0-9a-f]+", 503)
        self.assertEqual(self.error_of(self.gmail.account_arrivals, cursor).code, "unavailable")
        self.assertEqual(len(self.gmail.account_arrivals(cursor)["items"]), 1)

    def test_an_answer_without_a_history_id_keeps_the_last_record_id(self):
        cursor = self.start()
        self.google.deliver(mail())
        last = str(self.google.history_id)
        self.google.rules.append((("GET", "/history"), (200, {"history": list(self.google.history)}, None)))
        self.assertEqual(self.gmail.account_arrivals(cursor)["cursor"], last)

    def test_no_text_of_an_error_carries_a_subject_or_address(self):
        cursor = self.start()
        self.google.deliver(mail(subject="Private subject"))
        self.google.fail("GET", r"/messages/m[0-9a-f]+", 500, {"error": {"code": 500, "message": "Private subject " + ADDRESS}})
        error = self.error_of(self.gmail.account_arrivals, cursor)
        self.assertNotIn("Private", repr(vars(error)))
        self.assertNotIn(ADDRESS, repr(vars(error)))


class ArrivalBatchTests(ArrivalCase):
    def test_a_large_backlog_comes_in_batches_without_loss_or_repeats(self):
        cursor = self.start()
        ids = [self.google.deliver(mail(subject=f"N{number}"), internal=T0 + number) for number in range(2 * ARRIVAL_BATCH + 50)]
        seen, calls = [], 0
        while True:
            result = self.gmail.account_arrivals(cursor)
            calls += 1
            self.assertLessEqual(len(result["items"]), ARRIVAL_BATCH)
            seen.extend(item["message_id"] for item in result["items"])
            if not result["items"]:
                break
            cursor = result["cursor"]
        self.assertEqual(seen, ids)
        self.assertEqual(cursor, str(self.google.history_id))
        self.assertEqual(calls, 4)

    def test_history_pages_are_followed(self):
        cursor = self.start()
        for number in range(20):
            self.google.deliver(mail(subject=f"N{number}"))
        original = self.google.history_list

        def small_pages(call):
            call.params["maxResults"] = ["7"]
            return original(call)
        self.google.history_list = small_pages
        result = self.gmail.account_arrivals(cursor)
        self.assertEqual(len(result["items"]), 20)
        self.assertGreaterEqual(len(self.google.calls("GET", "^/history$")), 3)
        self.assertEqual(self.google.calls("GET", "^/history$")[1].param("pageToken"), "7")

    def test_a_record_is_never_split_across_batches(self):
        cursor = self.start()
        many = [self.google.add_message(mail(subject=f"M{number}")) for number in range(ARRIVAL_BATCH + 30)]
        self.google.history_id += 1
        self.google.history.append({"id": str(self.google.history_id), "messagesAdded": [{"message": {
            "id": identity, "threadId": self.google.messages[identity]["thread"], "labelIds": ["INBOX", "UNREAD"]}} for identity in many]})
        after = self.google.deliver(mail(subject="After"))
        first = self.gmail.account_arrivals(cursor)
        self.assertEqual([item["message_id"] for item in first["items"]], many)
        second = self.gmail.account_arrivals(first["cursor"])
        self.assertEqual([item["message_id"] for item in second["items"]], [after])


if __name__ == "__main__":
    unittest.main()
