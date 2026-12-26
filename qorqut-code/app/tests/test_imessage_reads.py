"""Reading a made-up Messages database: the same answers as WhatsApp's reader, text kept only in ``attributedBody``, groups,
files, reactions, edited and unsent messages, the owner's privacy rules, and a database that is never changed."""
import hashlib
import sqlite3
import unittest

from imessage_runtime import (ARCHIVED, DANA, GROUP, LEE, START, Env, archived, made_up, on, unreadable)

from qorqut_imessage import MEDIA, READ, messages, privacy, store
from qorqut_imessage.messages import Messages, text_of
from qorqut_operations.contracts import DomainError


def refusal(call, *args):
    try:
        call(*args)
    except DomainError as problem:
        return problem.code, problem.message
    raise AssertionError("not refused")


class ReaderTest(unittest.TestCase):
    def setUp(self):
        on(self)
        self.db = made_up(self)
        self.dana = self.db.chat(DANA)

    def read(self, rules=(), **args):
        if args["action"] == "messages" and not args.get("query"):
            args.setdefault("chat_id", DANA)
        return Messages(self.db.path, rules).read(args)

    def texts(self, rules=(), **args):
        return [message["text"] for message in self.read(rules, action="messages", **args)["messages"]]

    def test_text_is_read_from_the_archived_string_of_any_length(self):
        for body in ARCHIVED:
            self.assertEqual(text_of(None, body), "Çay 🍵")
        for size in (1, 127, 128, 300, 32767, 32768, 90000):
            self.assertEqual(text_of("", archived("x" * size)), "x" * size)
        self.assertEqual(text_of("plain", ARCHIVED[0]), "plain")
        for broken in (b"", b"no marker", b"\x84\x01+", ARCHIVED[0][:-60]):
            self.assertIsInstance(text_of(None, broken), str)
        self.db.message(self.dana, None, sender=DANA, attributedBody=ARCHIVED[1])
        self.assertEqual(self.texts(), ["Çay 🍵"])
        self.assertEqual(self.texts(query="çay"), [])            # as WhatsApp: other letters' case is not folded
        self.assertEqual(self.texts(query="Çay"), ["Çay 🍵"])

    def test_a_message_has_whatsapps_shape(self):
        self.db.message(self.dana, "Hello", sender=DANA)
        self.db.message(self.dana, "Hi", error=22, is_sent=0)
        mine, theirs = self.read(action="messages", chat_id=DANA)["messages"]
        self.assertEqual(theirs, {"chat_id": DANA, "id": "MESSAGE-1", "sender": DANA, "sender_name": "", "from_me": False,
                                  "sent_at": START + 60, "kind": "text", "text": "Hello", "state": "active", "edited": False,
                                  "source": "messages"})
        self.assertEqual((mine["from_me"], mine["sender"], mine["not_delivered"]), (True, "", True))

    def test_chats_of_one_person_or_group_are_one_and_named_by_what_is_known(self):
        sms = self.db.chat(DANA + "(smsft)", DANA, service="SMS")
        named = self.db.chat(GROUP, DANA, LEE, name="Book club")
        unnamed = self.db.chat("chat5", DANA, LEE, "+15555550103", "+15555550104")
        self.db.message(self.dana, "by iMessage", sender=DANA)
        self.db.message(sms, "by SMS", sender=DANA)
        self.db.message(named, "in the group", sender=LEE)
        self.db.message(unnamed, "hello all", sender=LEE)
        chats = self.read(action="chats")["chats"]
        self.assertEqual([(chat["id"], chat["name"], chat["is_group"], chat["service"]) for chat in chats],
                         [("chat5", f"Group: {DANA}, {LEE}, +15555550103, …", True, "iMessage"),
                          (GROUP, "Book club", True, "iMessage"), (DANA, DANA, False, "SMS")])
        self.assertEqual(self.texts(chat_id=DANA), ["by SMS", "by iMessage"])
        self.assertEqual(self.read(action="messages", chat_id=GROUP)["messages"][0]["sender"], LEE)
        self.assertEqual([chat["id"] for chat in self.read(action="chats", query="book")["chats"]], [GROUP])
        self.assertEqual(Messages(self.db.path).chat(DANA)["guid"], f"SMS;-;{DANA}(smsft)")

    def test_pages_go_through_every_message_and_chat_once(self):
        lee = self.db.chat(LEE)
        for number in range(7):
            self.db.message(self.dana if number % 2 else lee, f"m{number}", sender=DANA, at=START + number // 3)
        seen, before = [], ""
        while True:
            page = self.read(action="messages", query="m", limit=2, before=before)
            seen += [message["id"] for message in page["messages"]]
            if "next_before" not in page:
                break
            before = page["next_before"]
        self.assertEqual((len(seen), len(set(seen))), (7, 7))
        first = self.read(action="chats", limit=1)
        rest = self.read(action="chats", limit=1, after_chat=first["next_after"])
        self.assertEqual({first["chats"][0]["id"], rest["chats"][0]["id"]}, {DANA, LEE})
        self.assertNotIn("next_after", rest)
        for broken in ({"action": "messages", "before": "nonsense"}, {"action": "chats", "after_chat": "e30"}):
            self.assertEqual(refusal(lambda: self.read(**broken))[0], "validation_error")

    def test_changes_are_the_new_messages_after_a_cursor(self):
        for number in range(3):
            self.db.message(self.dana, f"m{number}", sender=DANA)
        page = self.read(action="changes", after=0, limit=2)
        self.assertEqual(([change["message"]["text"] for change in page["changes"]], page["next_after"], page["has_more"]),
                         (["m0", "m1"], 2, True))
        page = self.read(action="changes", after=2)
        self.assertEqual(([change["message"]["text"] for change in page["changes"]], page["has_more"]), (["m2"], False))
        self.assertEqual(self.read(action="changes", after=3), {"changes": [], "next_after": 3, "has_more": False})
        self.assertEqual(self.read(action="status")["high_water_cursor"], 3)

    def test_kinds_files_edits_and_unsent_messages(self):
        db, dana = self.db, self.dana
        for name, mime, uti, kind in (("a.heic", "image/heic", "public.heic", "image"), ("b.mov", "video/quicktime", "", "video"),
                                      ("c.caf", None, "com.apple.coreaudio-format", "audio"), ("d.pdf", "application/pdf", "", "document")):
            guid = db.message(dana, "\ufffc", sender=DANA)
            db.file(guid, name, mime, uti=uti)
            found = self.read(action="messages", limit=1)["messages"][0]
            self.assertEqual((found["kind"], found["text"], "more_files" in found), (kind, "", False), name)
        two = db.message(dana, "\ufffc\ufffcBoth", sender=DANA)
        db.file(two, "e.png", "image/png")
        db.file(two, "f.png", "image/png")
        found = self.read(action="messages", limit=1)["messages"][0]
        self.assertEqual((found["text"], found["more_files"]), ("Both", [f"{two}/2"]))
        link = db.message(dana, "https://example.com", sender=DANA)
        db.file(link, "x.pluginPayloadAttachment", None)
        db.message(dana, "Loved “Both”", sender=DANA, associated_message_type=2000)
        db.message(dana, "Better", sender=DANA, date_edited=5)
        db.message(dana, None, sender=DANA, date_edited=5)
        db.message(dana, "gone", sender=DANA, date_retracted=5)
        db.message(dana, None, sender=DANA)
        db.message(dana, None, sender=DANA, item_type=2)          # "named the conversation": not a message
        found = self.read(action="messages", limit=6)["messages"]
        self.assertEqual([(m["kind"], m["text"], m["state"], m["edited"]) for m in found],
                         [("unsupported", "", "active", False), ("deleted", "", "deleted", False), ("deleted", "", "deleted", False),
                          ("text", "Better", "active", True), ("reaction", "Loved “Both”", "active", False),
                          ("text", "https://example.com", "active", False)])

    def test_an_older_macos_without_the_edit_columns_and_with_seconds_is_read(self):
        old = made_up(self, edits=False)
        old.message(old.chat(DANA), "Old", sender=DANA, date=START - 978307200)
        message = Messages(old.path).read({"action": "messages", "chat_id": DANA})["messages"][0]
        self.assertEqual((message["text"], message["sent_at"], message["edited"]), ("Old", START, False))

    def test_sent_lists_only_what_the_owner_sent(self):
        self.db.message(self.dana, "theirs", sender=DANA)
        self.db.message(self.dana, "failed", error=22)
        guid = self.db.message(self.dana, "y" * 1200)
        self.db.file(guid, "plan.pdf", "application/pdf", b"12345")
        found, = self.read(action="sent")["messages"]
        self.assertEqual((found["id"], found["chat_name"], len(found["text"]), found["text_length"]), (guid, DANA, 1000, 1200))
        self.assertEqual((found["file_name"], found["size"], found["mime_type"], found["can_open"]),
                         ("plan.pdf", 5, "application/pdf", True))
        self.assertEqual(self.read(action="sent", kind="image")["messages"], [])
        self.assertEqual(self.read(action="sent", since=START + 10**6)["messages"], [])

    def test_a_hidden_chat_is_not_there_and_a_send_only_chat_gives_no_message_or_time(self):
        sms, lee = self.db.chat(DANA + "(smsft)", DANA, service="SMS"), self.db.chat(LEE)
        for chat, text in ((self.dana, "secret one"), (sms, "secret two"), (lee, "secret three")):
            self.db.message(chat, text, sender=DANA)
            self.db.message(chat, text)
        for mode, listed in (("hidden", [LEE]), ("send_only", [LEE, DANA])):
            rules = [{"chat_id": DANA, "aliases": [], "mode": mode, "name": DANA}]
            self.assertEqual([chat["id"] for chat in self.read(rules, action="chats")["chats"]], listed)
            for args in ({}, {"query": "secret"}, {"chat_id": DANA}, {"message_id": "MESSAGE-1", "chat_id": DANA}):
                self.assertLessEqual(set(self.texts(rules, **args)), {"secret three"}, args)
            self.assertEqual({change["message"]["chat_id"] for change in self.read(rules, action="changes", after=0)["changes"]}, {LEE})
            self.assertEqual({m["chat_id"] for m in self.read(rules, action="sent")["messages"]}, {LEE})
            self.assertIsNone(Messages(self.db.path, rules).files(DANA, "MESSAGE-1"))
        sealed = self.read(rules, action="chats")["chats"][1]
        self.assertEqual((sealed["last_message_at"], sealed["send_only"]), (0, True))
        self.assertTrue(Messages(self.db.path, rules).chat(DANA)["send_only"])
        self.assertIsNone(Messages(self.db.path, [{**rules[0], "mode": "hidden"}]).chat(DANA))

    def test_reading_changes_nothing(self):
        self.db.message(self.dana, "Hello", sender=DANA)
        before = hashlib.sha256(self.db.path.read_bytes()).hexdigest(), sorted(p.name for p in self.db.folder.iterdir())
        for action in ({"action": "status"}, {"action": "chats"}, {"action": "messages", "query": "hello"},
                       {"action": "changes", "after": 0}, {"action": "sent"}):
            self.read(**action)
        with Messages(self.db.path)._open() as db, self.assertRaises(DomainError):
            with Messages(self.db.path)._open() as db:
                db.execute("DELETE FROM message")
        self.assertEqual((hashlib.sha256(self.db.path.read_bytes()).hexdigest(), sorted(p.name for p in self.db.folder.iterdir())), before)

    def test_a_message_the_open_messages_app_has_only_in_its_log_is_seen(self):
        app = sqlite3.connect(self.db.path)          # Messages keeps the database open in this mode
        self.addCleanup(app.close)
        app.execute("PRAGMA journal_mode=WAL")
        before = self.db.path.read_bytes()
        with app:
            row = app.execute("INSERT INTO message (guid, text, date, is_from_me) VALUES ('LIVE', 'just now', 1, 1)").lastrowid
            app.execute("INSERT INTO chat_message_join VALUES (?, ?, 1)", (self.dana, row))
        self.assertEqual(self.texts(), ["just now"])
        self.assertEqual(self.db.path.read_bytes(), before)

    def test_what_is_missing_is_said(self):
        self.assertEqual(refusal(Messages(self.db.folder / "none.db").check), ("operation_unavailable", messages.NO_MESSAGES))
        unreadable(self, self.db.path)
        code, message = refusal(Messages(self.db.path).check)
        self.assertEqual((code, message), ("operation_unavailable", messages.NEEDS_ACCESS))
        self.assertIn("Full Disk Access", message)

    def test_another_system_is_refused_before_any_file_is_opened(self):
        for family in ("linux", "windows"):
            on(self, family)
            self.assertEqual(refusal(Messages(self.db.path).check), ("operation_unavailable", messages.NOT_MAC))


class ToolTest(unittest.TestCase):
    """The tools as an agent calls them."""

    def setUp(self):
        self.env = Env(self)

    def test_reading_is_the_bound_ordubashys_alone_and_needs_it_turned_on(self):
        args = {"action": "messages", "chat_id": DANA}
        self.assertEqual([m["text"] for m in self.env.ok(READ, args)["messages"]], ["Are we still on?"])
        for ctx in (self.env.worker, self.env.owner):
            self.assertIn(self.env.refused(READ, args, ctx)["code"], ("forbidden", "policy_denied"))
        store.forget(self.env.root)
        self.assertIn("not set up", self.env.refused(READ, args)["message"])

    def test_a_search_reaches_past_the_filters_like_whatsapps_and_long_text_is_a_preview(self):
        found = self.env.ok(READ, {"action": "messages", "query": "still on", "chat_id": LEE})
        self.assertEqual((found["messages"], found["left_out"][0]["with"]["query"]), ([], "still on"))
        self.env.db.message(self.env.dana, "long " * 2000, sender=DANA)
        shown = self.env.ok(READ, {"action": "messages", "chat_id": DANA, "limit": 1})["messages"][0]
        self.assertTrue(shown["text_truncated"])
        full = self.env.ok(READ, {"action": "messages", "chat_id": DANA, "message_id": shown["id"], "sent_at": shown["sent_at"]})
        self.assertGreater(len(full["messages"][0]["text"]), len(shown["text"]))

    def test_the_owner_hides_a_chat_and_no_tool_shows_it(self):
        listed = privacy.listing(self.env.operations)
        self.assertEqual(([chat["id"] for chat in listed["chats"]][0], listed["connected"], listed["rules"]), (DANA, True, []))
        answer = privacy.change(self.env.operations, DANA, "hidden")
        self.assertEqual(answer["rules"], [{"chat_id": DANA, "name": DANA, "mode": "hidden"}])
        self.assertNotIn(DANA, str(self.env.ok(READ, {"action": "chats"})["chats"][0]["id"]))
        self.assertEqual(self.env.ok(READ, {"action": "messages", "query": "still on"})["messages"], [])
        self.assertEqual(refusal(privacy.change, self.env.operations, "+15555559999", "hidden")[0], "not_found")
        self.assertEqual(refusal(privacy.change, self.env.operations, DANA, "secret")[0], "validation_error")
        store.forget(self.env.root)
        self.assertEqual(len(store.rules(self.env.root)), 1)          # turning iMessage off keeps the choice
        self.assertEqual(privacy.change(self.env.operations, DANA, "visible")["rules"], [])

    def test_a_broken_rules_file_shows_nothing(self):
        (self.env.root / "private" / "extensions" / "imessage" / "privacy.json").write_text("{}")
        (self.env.root / "private" / "extensions" / "imessage" / "privacy.json").chmod(0o600)
        self.assertEqual(self.env.refused(READ, {"action": "chats"})["code"], "invalid_configuration")

    def test_a_file_is_copied_into_the_agents_downloads(self):
        db = self.env.db
        guid = db.message(self.env.dana, "\ufffc", sender=DANA)
        db.file(guid, "one.png", "image/png", b"first")
        db.file(guid, "two.png", "image/png", b"second")
        db.file(guid, "cloud.png", "image/png", None)
        db.file(guid, "passwd", "text/plain", filename="/etc/hosts")
        for identity, data in ((guid, b"first"), (guid + "/2", b"second")):
            path = self.env.ok(MEDIA, {"chat_id": DANA, "message_id": identity})["path"]
            self.assertIn("/downloads/imessage/", path)
            with open(path, "rb") as stream:
                self.assertEqual(stream.read(), data)
        for place in (3, 4):          # kept only in iCloud, and outside Messages' own folder
            self.assertEqual(self.env.refused(MEDIA, {"chat_id": DANA, "message_id": f"{guid}/{place}"})["code"], "file_unavailable")
        self.assertEqual(self.env.refused(MEDIA, {"chat_id": DANA, "message_id": "MESSAGE-1"})["code"], "validation_error")
        self.assertEqual(self.env.refused(MEDIA, {"chat_id": LEE, "message_id": guid})["code"], "not_found")
        privacy.change(self.env.operations, DANA, "hidden")
        self.assertFalse(any((self.env.root).rglob("*first*")) or any(p.suffix == ".png" for p in self.env.root.rglob("*")))
        self.assertEqual(self.env.refused(MEDIA, {"chat_id": DANA, "message_id": guid})["code"], "not_found")


if __name__ == "__main__":
    unittest.main()
