"""Reading through the host: ``whatsapp_read`` has the connector's own read tool's four actions, schema and answers, and asks
the connector the way that tool did, over the connector's read socket. A stand-in connector listens on a real Unix socket in
a temporary folder and answers canned data; nothing contacts WhatsApp."""
import base64
import http.server
import json
from pathlib import Path
import socketserver
import sqlite3
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

from qorqut_operations.contracts import DomainError

from whatsapp_runtime import FOLDER, READ  # noqa: F401  (puts the extension's package first on the import path)
from qorqut_whatsapp import operations, reader
from qorqut_whatsapp.reader import ReadClient, check_arguments

ANSWERS = {
    "/status": {"connected": True, "read_only_tools": True, "sending_enabled": True, "sending_mode": "owner_approval",
                "sending_note": "x", "history_complete": False, "coverage": "partial", "high_water_cursor": 7,
                "indexed_messages": 3, "history_batches_since_start": 1, "indexing_errors_since_start": 0,
                "indexing_errors_by_stage_since_start": {}, "last_received_since_start": 1800000000},
    "/chats": {"chats": [{"id": "15551230001@s.whatsapp.net", "name": "Dana", "last_at": 1800000000}], "next_after": ""},
    "/messages": {"messages": [{"chat_id": "15551230001@s.whatsapp.net", "id": "M1", "sender": "Dana", "sender_name": "Dana",
                                "from_me": False, "sent_at": 1800000000, "kind": "text", "text": "Hello", "state": "",
                                "edited": False, "source": "live"}], "next_before": "abc"},
    "/changes": {"changes": [], "next_after": 7, "has_more": False},
}


class Stand(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def serve(test, behaviour=None):
    """A stand-in connector on a Unix socket; ``behaviour(path)`` may answer ``(status, body bytes)`` instead of the canned
    answer. Answers the socket's path and the list of requests it got."""
    folder = tempfile.TemporaryDirectory(prefix="wr")
    test.addCleanup(folder.cleanup)
    path = str(Path(folder.name).resolve() / "read.sock")
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            target = urlsplit(self.path)
            seen.append((self.command, target.path, {key: values[0] for key, values in parse_qs(target.query, keep_blank_values=True).items()}))
            status, body = behaviour(target.path) if behaviour else (200, json.dumps(ANSWERS[target.path]).encode())
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

        def address_string(self):
            return "unix"

    server = Stand(path, Handler)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    test.addCleanup(lambda: (server.shutdown(), server.server_close()))
    return path, seen


def cursor(**key):
    return base64.urlsafe_b64encode(json.dumps(key).encode()).decode().rstrip("=")


class ActionsTest(unittest.TestCase):
    """One test for each read action of the connector's read tool: the request it sent and the answer it passed on."""

    def read(self, args):
        path, seen = serve(self)
        return ReadClient(path).read(args), seen

    def test_status(self):
        answer, seen = self.read({"action": "status"})
        self.assertEqual(answer, ANSWERS["/status"])
        self.assertEqual(seen, [("GET", "/status", {"chat_id": "", "query": "", "before": "", "after_chat": "", "after": "0",
                                                    "limit": "50"})])

    def test_chats_with_a_query_and_a_page_cursor(self):
        answer, seen = self.read({"action": "chats", "query": "dan", "after_chat": "15551230001@s.whatsapp.net", "limit": 20})
        self.assertEqual(answer, ANSWERS["/chats"])
        self.assertEqual(seen, [("GET", "/chats", {"chat_id": "", "query": "dan", "before": "",
                                                   "after_chat": "15551230001@s.whatsapp.net", "after": "0", "limit": "20"})])

    def test_chats_since_is_unix_seconds_or_an_iso_time_with_an_offset(self):
        answer, seen = self.read({"action": "chats", "since": 1797044400})
        self.assertEqual(answer, ANSWERS["/chats"])
        self.assertEqual(seen[0][2]["since"], "1797044400")
        for value in ("2026-12-12T03:00:00Z", "2026-12-12T05:00:00+02:00", "2026-12-11T22:00:00-05:00",
                      "2026-12-12T03:00:00.250Z"):
            with self.subTest(value):
                answer, seen = self.read({"action": "chats", "since": value})
                self.assertEqual(answer, ANSWERS["/chats"])
                self.assertEqual(seen[0][2]["since"], "1797044400")
                self.assertEqual(seen[0][2]["query"], "")

    def test_chats_carry_no_since_when_none_was_given(self):
        self.assertNotIn("since", check_arguments({"action": "chats"}))
        self.assertEqual(check_arguments({"action": "chats", "since": 0})["since"], 0)

    def test_messages_of_a_chat_and_of_a_search_and_with_the_connectors_own_page_key(self):
        before = cursor(Time=1800000000, Chat="15551230001@s.whatsapp.net", ID="M1")
        answer, seen = self.read({"action": "messages", "chat_id": "15551230001@s.whatsapp.net", "before": before, "limit": 100})
        self.assertEqual(answer, ANSWERS["/messages"])
        self.assertEqual(seen[0][2]["before"], before)
        answer, seen = self.read({"action": "messages", "query": "hello"})
        self.assertEqual((answer, seen[0][2]["query"], seen[0][2]["chat_id"]), (ANSWERS["/messages"], "hello", ""))

    def test_changes_after_a_cursor(self):
        answer, seen = self.read({"action": "changes", "after": 7, "limit": 1})
        self.assertEqual(answer, ANSWERS["/changes"])
        self.assertEqual(seen, [("GET", "/changes", {"chat_id": "", "query": "", "before": "", "after_chat": "", "after": "7",
                                                     "limit": "1"})])


class ChatNameSearch(unittest.TestCase):
    def test_names_aliases_ranking_and_pages(self):
        rows = [
            {"id": "t@lid", "name": "Doğan", "last_message_at": 5, "aliases": ["t@s.whatsapp.net"], "is_group": False},
            {"id": "t@s.whatsapp.net", "name": "Doğan", "last_message_at": 10, "aliases": ["t@lid"], "is_group": False},
            {"id": "n", "name": "Nestor", "last_message_at": 2, "aliases": [], "is_group": False},
            {"id": "m1", "name": "Mike", "last_message_at": 1, "aliases": [], "is_group": False},
            {"id": "m2", "name": "Míke", "last_message_at": 20, "aliases": [], "is_group": False},
        ]
        class Client:
            def read(self, request):
                self_request = dict(request)
                assert self_request["query"] == ""
                if not self_request["after_chat"]:
                    return {"chats": rows[:2], "next_after": "next"}
                return {"chats": rows[2:]}
        client = Client()
        def search(query, **kwargs):
            return reader.search_chats(client, {"action": "chats", "query": query, **kwargs}, [])
        match, = search("Dogan")["chats"]
        self.assertEqual((match["id"], match["aliases"], match["last_message_at"], match["match"]),
                         ("t@s.whatsapp.net", ["t@lid"], 10, "folded"))
        self.assertEqual(search("nestora")["chats"][0]["match"], "prefix")
        mikes = search("Mike")["chats"]
        self.assertEqual([(row["id"], row["match"], row["is_group"]) for row in mikes],
                         [("m1", "exact", False), ("m2", "folded", False)])
        first = search("Mike", limit=1)
        self.assertEqual(search("Mike", limit=1, after_chat=first["next_after"])["chats"], mikes[1:])


class Index:
    """The connector's index in memory: the chats newest first and the messages that hold a query, as its read socket serves
    them. ``asked`` lists the reads it got."""

    def __init__(self, chats=(), messages=()):
        self.chats, self.messages, self.asked = chats, messages, []

    def read(self, request):
        self.asked.append(request)
        if request["action"] == "chats":
            assert request["query"] == ""
            return {"chats": [row for row in self.chats if row["last_message_at"] >= (request.get("since") or 0)]}
        before = json.loads(base64.urlsafe_b64decode(request["before"] + "=="))["Time"] if request.get("before") else 2**63
        found = [row for row in self.messages if request["query"].lower() in row["text"].lower() and row["sent_at"] < before
                 and request.get("chat_id") in (None, "", row["chat_id"])]
        limit = request.get("limit") or 50
        return {"messages": found[:limit], **({"next_before": "older"} if len(found) > limit else {})}


def chat(identity, name, at=1, aliases=()):
    return {"id": identity, "name": name, "last_message_at": at, "aliases": list(aliases), "is_group": False}


class NothingFound(unittest.TestCase):
    """What a search says when it finds nothing: names spelled alike, never as matches, and what its own limits left out."""

    HIDDEN = [{"chat_id": "h@lid", "aliases": [], "mode": "hidden", "name": "Quenby"},
              {"chat_id": "s@lid", "aliases": [], "mode": "send_only", "name": "Ottoline"}]

    def chats(self, index, query, rules=(), **args):
        return reader.search_chats(index, {"action": "chats", "query": query, **args}, list(rules))

    def test_a_name_spelled_alike_is_offered_apart_from_the_matches(self):
        index = Index([chat("k@lid", "Tarquin Vale", 5, ["k@s.whatsapp.net"]), chat("k@s.whatsapp.net", "Tarquin Vale", 9, ["k@lid"]),
                       chat("n", "Zebedee", 4)])
        found = self.chats(index, "Tarkvin")
        self.assertEqual(found["chats"], [])
        self.assertEqual(found["near_spellings"]["words"], [
            {"asked": "Tarkvin", "written": "Tarquin", "in": [{"id": "k@s.whatsapp.net", "name": "Tarquin Vale"}]}])
        # A match that only stands inside another word, or is only part of the asked one, is not the asked name.
        index = Index([chat("a", "Florinda", 5), chat("b", "Nora", 4), chat("c", "Oren", 3), chat("d", "Ida Noravchek", 2)])
        found = self.chats(index, "orin")
        self.assertEqual(([row["match"] for row in found["chats"]], found["near_spellings"]["words"][0]["written"]), (["contains"], "Oren"))
        found = self.chats(index, "Noravcek")
        self.assertEqual(([row["name"] for row in found["chats"]], found["near_spellings"]["words"][0]["in"]),
                         (["Nora"], [{"id": "d", "name": "Ida Noravchek"}]))

    def test_a_name_is_found_by_words_that_do_not_stand_side_by_side(self):
        index = Index([chat("a", "Tarquin Printer & CO Vale", 5), chat("b", "Tarquin Rowe", 9), chat("c", "Valeria Tarquinson", 7)])
        found = self.chats(index, "vale tarquin")
        self.assertEqual([(row["id"], row["match"]) for row in found["chats"]], [("c", "words"), ("a", "words")])
        self.assertNotIn("near_spellings", found)
        self.assertEqual([row["id"] for row in self.chats(index, "Tarquin R")["chats"]], ["b"])

    def test_a_name_in_another_alphabet_is_offered_and_a_found_name_costs_one_reading(self):
        index = Index([chat("k", "Тимофей", 5), chat("n", "Vəndila", 4)])
        found = self.chats(index, "Timofei")
        self.assertEqual((found["chats"], found["near_spellings"]["words"]),
                         ([], [{"asked": "Timofei", "written": "Тимофей", "in": [{"id": "k", "name": "Тимофей"}]}]))
        index.asked.clear()
        for query, match in (("Vendila", "folded"), ("Тимофей", "exact"), ("ven", "prefix")):
            found = self.chats(index, query, since=2)
            self.assertEqual(([row["match"] for row in found["chats"]], set(found)), ([match], {"chats"}))
        self.assertEqual(len(index.asked), 3)

    def test_since_says_which_chats_it_hid(self):
        index = Index([chat("n", "Zebedee", 9), chat("k", "Tarquin", 5), chat("m", "Tarquin Vale", 4)])
        for limit, line in ((10, {"matches": 2}), (1, {"matches": 1, "more": True})):
            found = self.chats(index, "tarquin", since=8, limit=limit)
            self.assertEqual((found["chats"], found["left_out"]), ([], [
                {"why": "since", **line, "with": {"action": "chats", "query": "tarquin", "limit": limit}}]))
            shown = reader.search_chats(index, found["left_out"][0]["with"], [])
            self.assertEqual((len(shown["chats"]), "next_after" in shown), (line["matches"], line.get("more", False)))

    def test_a_hidden_chat_is_never_named_or_counted(self):
        # The owner hid this person under one id; the connector also lists another id of the same person.
        index = Index([chat("h@lid", "Quenby", 5), chat("h@s.whatsapp.net", "Quenby Rowe", 6, ["h@lid"]), chat("s@lid", "Ottoline", 0)],
                      [{"chat_id": identity, "id": "1", "sent_at": 5, "text": "the invoice"} for identity in ("h@lid", "s@lid")])
        for query in ("Quenby", "Quenbi", "Rowe", "Rove"):
            for args in ({}, {"since": 9}):
                self.assertEqual(self.chats(index, query, self.HIDDEN, **args), {"chats": []})
        self.assertEqual(self.chats(index, "Otoline", self.HIDDEN)["near_spellings"]["words"][0]["written"], "Ottoline")
        for limits in ({"chat_id": "o@lid"}, {"sent_from": 8}, {"chat_id": "h@lid"}):
            self.assertEqual(reader.search_messages(index, {"action": "messages", "query": "invoice", **limits}, self.HIDDEN),
                             {"messages": []})

    def test_a_message_search_says_what_its_chat_and_period_left_out(self):
        index = Index(messages=[{"chat_id": "k", "id": str(at), "sent_at": at, "text": "The invoice"} for at in (9, 5, 4)])
        search = lambda **args: reader.search_messages(index, {"action": "messages", "query": "invoice", **args}, [])      # noqa: E731
        for args, lines in (({"sent_from": 10}, [("sent_from", 3, None)]), ({"sent_from": 10, "limit": 2}, [("sent_from", 2, True)]),
                            ({"chat_id": "other"}, [("chat_id", 3, None)]), ({"sent_until": 3}, [("sent_until", 3, None)]),
                            ({"chat_id": "other", "sent_from": 6}, [("chat_id", 1, None)])):
            found = search(**args)
            self.assertEqual((found["messages"], [(line["why"], line["matches"], line.get("more")) for line in found["left_out"]]),
                             ([], lines), args)
            for line in found["left_out"]:
                shown = reader.search_messages(index, line["with"], [])
                self.assertEqual((len(shown["messages"]), "next_before" in shown), (line["matches"], line.get("more", False)))
        index.asked.clear()
        self.assertEqual(set(search(chat_id="k", sent_from=5)), {"messages"})       # found: one read, and nothing more to say
        self.assertEqual(len(index.asked), 1)
        search(sent_from=10)                                                       # the page already read tells it
        self.assertEqual(len(index.asked), 2)


def said(identity, sender, name, text="See you at the gate tonight", **other):
    return {"chat_id": "g@g.us", "id": identity, "sender": sender, "sender_name": name, "from_me": False, "sent_at": 100,
            "kind": "text", "text": text, "state": "active", "edited": False, "source": "live", **other}


def decoded(page):
    """A compact page read back the way the tool's description says to read it."""
    messages = []
    for row in page["messages"]:
        named = dict(zip(page["columns"][:-1], row))
        more = row[len(named)] if len(row) == len(page["columns"]) else {}
        messages.append({**page["shared"], **page["speakers"][named.pop("who")], **named, **more})
    return {"messages": messages,
            **{key: value for key, value in page.items() if key not in ("shared", "speakers", "columns", "messages")}}


class CompactPage(unittest.TestCase):
    """What a page of one chat shares is said once, and every field of every message can still be read back."""

    PAGE = {"messages": [
        said("m6", "a@lid", "Kim"), said("m5", "b@lid", "Kim"), said("m4", "me@lid", "Owner", from_me=True),
        said("m3", "a@lid", "Kim", "", kind="ephemeral_or_view_once", state="omitted"),
        said("m2", "b@lid", "Kim", edited=True),
        said("m1", "a@lid", "Kim", "x" * 180, text_truncated=True, text_offset=0, text_length=900)],
        "next_before": "older"}

    def test_the_page_reads_back_exactly_and_two_people_of_one_name_stay_two(self):
        compact = reader.speaker_page(self.PAGE, 40_000)
        self.assertEqual(decoded(compact), self.PAGE)
        self.assertEqual([row[1] for row in compact["messages"]], ["Other1", "Other2", "Me1", "Other1", "Other2", "Other1"])
        self.assertEqual({label: who["sender"] for label, who in compact["speakers"].items()},
                         {"Other1": "a@lid", "Other2": "b@lid", "Me1": "me@lid"})
        # What most messages have is said once; only the message that differs says its own, such as the one edited.
        self.assertEqual(compact["shared"], {"chat_id": "g@g.us", "state": "active", "edited": False, "source": "live"})
        self.assertEqual({row[4]: row[5] for row in compact["messages"] if len(row) == 6},
                         {"m3": {"state": "omitted"}, "m2": {"edited": True},
                          "m1": {"text_truncated": True, "text_offset": 0, "text_length": 900}})
        self.assertLess(len(json.dumps(compact)), len(json.dumps(self.PAGE)))

    def test_a_tie_goes_to_the_first_message_and_a_field_one_message_lacks_is_not_shared(self):
        for order in ((True, False, False, True), (False, True, True, False)):
            page = {"messages": [said(f"m{i}", "a@lid", "Kim", edited=edited) for i, edited in enumerate(order)]}
            compact = reader.speaker_page(page, 40_000)
            self.assertEqual((compact["shared"]["edited"], decoded(compact)), (order[0], page))
        page = {"messages": [said(f"m{i}", "a@lid", "Kim") for i in range(4)]}
        del page["messages"][2]["source"]
        compact = reader.speaker_page(page, 40_000)
        self.assertNotIn("source", compact["shared"])
        self.assertEqual(decoded(compact), page)

    def test_a_page_of_several_chats_a_short_page_or_one_too_long_to_send_whole_stays_as_it_is(self):
        two = {"messages": [*self.PAGE["messages"], said("m0", "a@lid", "Kim", chat_id="other@g.us")]}
        one = {"messages": self.PAGE["messages"][:1]}
        for page in (two, one, {"messages": []}):
            self.assertIs(reader.speaker_page(page, 40_000), page)
        # Over the limit the transport would shorten the rows themselves, so the page goes out as messages.
        self.assertIs(reader.speaker_page(self.PAGE, 500), self.PAGE)


class TargetedReads(unittest.TestCase):
    def setUp(self):
        self.row = {"chat_id": "chat", "id": "M1", "sent_at": 10, "text": "x" * 23000 + " Apartment " + "y" * 320}
        self.page = {"messages": [self.row], "next_before": "older"}
        self.target = {"action": "messages", "chat_id": "chat", "message_id": "M1", "sent_at": 10}

    def test_search_shows_the_literal_hit_and_preserves_the_whole_page_on_demand(self):
        args = {"action": "messages", "query": "aPARTment", "chat_id": "chat", "limit": 100}
        self.assertEqual(reader.message_request(args), args)
        shown = reader.message_view(args, self.page)
        msg, = shown["messages"]
        self.assertTrue(msg["text_truncated"])
        self.assertIn("Apartment", msg["text"])
        self.assertEqual(len(msg["text"]), 180)
        self.assertEqual(msg["text_length"], len(self.row["text"]))
        self.assertEqual(shown["next_before"], "older")
        args["full_text"] = True
        self.assertEqual(reader.message_view(args, self.page), self.page)
        self.assertNotIn("full_text", reader.message_request(args))
        self.assertEqual(len(self.row["text"]), 23331)

    def test_open_is_exact_with_tied_timestamps_and_never_returns_a_neighbour(self):
        request = check_arguments(reader.message_request(self.target))
        self.assertEqual(request["limit"], 1)
        key = json.loads(base64.urlsafe_b64decode(request["before"] + "=="))
        # Use the native index ordering with both a prefix and a longer message id.
        with sqlite3.connect(":memory:") as db:
            db.execute("create table messages(sent_at integer, chat_id text, id text)")
            db.executemany("insert into messages values(10, 'chat', ?)", [(i,) for i in ("M0", "M1", "M10", "M2")])
            match = db.execute("select id from messages where (sent_at,chat_id,id)<(?,?,?) order by id desc limit 1",
                               (key["Time"], key["Chat"], key["ID"])).fetchone()
        self.assertEqual(match, ("M1",))
        self.assertEqual(reader.message_view(self.target, self.page), {"messages": [self.row]})
        for mismatch in ({"id": "M0"}, {"chat_id": "other"}, {"sent_at": 9}):
            self.assertEqual(reader.message_view(self.target, {"messages": [{**self.row, **mismatch}]}), {"messages": []})

    def test_exact_read_can_resume_after_the_shared_transport_clips_large_text(self):
        from qorqut.transport.mcp_presentation import bound
        row = dict(self.row, text="a" * 69000)
        page = {"messages": [row]}
        first = reader.message_view(self.target, page)
        clipped, notice = bound({"status": "ok", "data": first})
        count = notice["texts"][0]["returned_characters"]
        more = dict(self.target, text_offset=count)
        self.assertEqual(reader.message_request(more), reader.message_request(self.target))
        last, = reader.message_view(more, page)["messages"]
        self.assertEqual(clipped["data"]["messages"][0]["text"][:count] + last["text"], row["text"])
        with self.assertRaises(DomainError):
            reader.message_request({"action": "messages", "chat_id": "chat", "text_offset": 42})

    def test_date_search_keeps_inclusive_start_exclusive_end_and_stops_at_older_rows(self):
        args = {"action": "messages", "query": "rent", "sent_from": 10, "sent_until": "1970-01-01T01:00:12+01:00"}
        req = check_arguments(reader.message_request(args))
        self.assertEqual(json.loads(base64.urlsafe_b64decode(req["before"] + "=="))["Time"], 12)
        page = {"messages": [{"sent_at": s} for s in (12, 11, 10, 9)], "next_before": "older"}
        self.assertEqual(reader.message_view(args, page), {"messages": [{"sent_at": 11}, {"sent_at": 10}]})
        before = cursor(Time=10, Chat="chat", ID="M1")
        self.assertEqual(reader.message_request(dict(args, before=before))["before"], before)
        self.assertEqual(reader.message_view(args, self.page)["next_before"], "older")

    def test_invalid_message_times_name_the_field_and_expected_format(self):
        for field in ("sent_from", "sent_until"):
            with self.subTest(field=field), self.assertRaises(DomainError) as caught:
                reader.message_request({"action": "messages", "chat_id": "chat", field: "1797598000"})
            self.assertEqual(str(caught.exception), f"{field} takes integer Unix seconds or an ISO time with offset")

    def test_changes_keep_the_cursor_and_preview_long_text_only(self):
        args = {"action": "changes", "after": 1}
        result = {"changes": [{"message": self.row}, {"cursor": 2}], "next_after": 2}
        shown = reader.message_view(args, result)
        self.assertEqual(shown["next_after"], 2)
        self.assertTrue(shown["changes"][0]["message"]["text_truncated"])
        self.assertEqual(shown["changes"][1], {"cursor": 2})
        self.assertEqual(reader.message_view(dict(args, full_text=True), result), result)

    def test_invalid_filters_are_rejected_before_io(self):
        for args in (dict(self.target, chat_id=""), dict(self.target, sent_at=True), dict(self.target, query="x"),
                     {"action": "messages", "chat_id": "chat", "message_id": "M1"},
                     {"action": "messages", "sent_from": 10, "sent_until": 9},
                     {"action": "changes", "sent_until": 4}, {"action": "status", "full_text": True}):
            with self.assertRaises(DomainError):
                reader.message_request(args)


class CheckTest(unittest.TestCase):
    """What the connector's read tool refused before asking, this refuses before asking, with the same sentences."""

    def refused(self, args, sentence):
        path, seen = serve(self)
        with self.assertRaises(DomainError) as raised:
            ReadClient(path).read(args)
        self.assertEqual((raised.exception.code, str(raised.exception)), ("validation_error", sentence))
        self.assertEqual(seen, [])

    def test_an_unknown_action(self):
        for args in ({}, {"action": "send"}, {"action": None}, {"action": ["status"]}):
            self.refused(args, "invalid action")

    def test_bounds(self):
        bounds = "invalid query or page bounds"
        for args in ({"action": "chats", "limit": 101}, {"action": "chats", "limit": -1}, {"action": "chats", "after": -1},
                     {"action": "chats", "query": "x" * 257}, {"action": "messages", "chat_id": "c" * 257},
                     {"action": "chats", "after_chat": "x" * 1025}, {"action": "chats", "limit": "5"},
                     {"action": "changes", "after": 1.5}, {"action": "chats", "query": 5},
                     {"action": "messages", "chat_id": "c", "before": "x" * 1025}):
            self.refused(args, bounds)

    def test_since_is_a_chats_bound_of_unix_seconds_or_an_offset_time(self):
        bounds = "invalid query or page bounds"
        for args in ({"action": "chats", "since": True}, {"action": "chats", "since": False},
                     {"action": "chats", "since": -1}, {"action": "chats", "since": 1.5},
                     {"action": "chats", "since": "2026-12-12T03:00:00"}, {"action": "chats", "since": "2026-12-12"},
                     {"action": "chats", "since": "yesterday"}, {"action": "chats", "since": ["2026-12-12T03:00:00Z"]},
                     {"action": "chats", "since": {"at": 1}},
                     {"action": "status", "since": 1797044400}, {"action": "messages", "chat_id": "c", "since": 1},
                     {"action": "changes", "since": "2026-12-12T03:00:00Z"}):
            with self.subTest(args):
                expected = "since takes integer Unix seconds or an ISO time with offset" if args["action"] == "chats" else bounds
                self.refused(args, expected)

    def test_sent_defaults_and_filters(self):
        args = {"action": "sent", "chat_id": "c", "query": "caption", "kind": "video", "since": 12}
        request = check_arguments(args)
        self.assertEqual((request["limit"], request["chat_id"], request["query"], request["kind"], request["since"]),
                         (5, "c", "caption", "video", 12))
        self.assertEqual(check_arguments({"action": "sent"})["limit"], 5)
        self.refused({"action": "sent", "limit": 21}, "invalid query or page bounds")
        self.refused({"action": "sent", "kind": "sticker"}, "invalid query or page bounds")

    def test_messages_need_a_chat_or_a_query(self):
        self.refused({"action": "messages"}, "messages requires chat_id or query")

    def test_a_page_key_that_is_not_the_connectors(self):
        for bad in ("not base64!", cursor(Time=1), cursor(Chat="c", ID=""), cursor(Chat="", ID="i"),
                    base64.urlsafe_b64encode(b"[1]").decode(), cursor(Chat="c", ID="i") + "=="):
            self.refused({"action": "messages", "chat_id": "c", "before": bad}, "invalid before cursor")

    def test_defaults_and_the_bounds_that_pass(self):
        self.assertEqual(check_arguments({"action": "chats"})["limit"], 50)
        self.assertEqual(check_arguments({"action": "chats", "limit": 0})["limit"], 50)
        self.assertEqual(check_arguments({"action": "chats", "limit": 100, "after": 0, "query": "x" * 256})["limit"], 100)
        self.assertEqual(check_arguments({"action": "messages", "query": "q"})["query"], "q")
        self.assertEqual(check_arguments({"action": "chats", "after_chat": "x" * 1024})["after_chat"], "x" * 1024)
        self.assertEqual(check_arguments({"action": "chats", "since": "2026-12-12T03:00:00Z"})["since"], 1797044400)
        self.assertEqual(reader.ACTIONS, ("status", "chats", "messages", "changes", "sent"))


class FailureTest(unittest.TestCase):
    def failing(self, behaviour):
        path, _ = serve(self, behaviour)
        with self.assertRaises(DomainError) as raised:
            ReadClient(path).read({"action": "status"})
        return raised.exception

    def test_a_connector_that_is_not_there(self):
        folder = tempfile.TemporaryDirectory(prefix="wr")
        self.addCleanup(folder.cleanup)
        with self.assertRaises(DomainError) as raised:
            ReadClient(str(Path(folder.name) / "absent.sock")).read({"action": "status"})
        self.assertEqual((raised.exception.code, str(raised.exception)), ("operation_unavailable", reader.UNAVAILABLE))

    def test_an_answer_that_is_not_ok(self):
        for status in (400, 404, 500):
            problem = self.failing(lambda path, status=status: (status, b"read failed"))
            self.assertEqual((problem.code, str(problem)), ("operation_failed", reader.FAILED))

    def test_an_answer_that_is_not_an_object(self):
        for body in (b"not json", b"[1, 2]", b"null", b'"text"'):
            problem = self.failing(lambda path, body=body: (200, body))
            self.assertEqual((problem.code, str(problem)), ("external_result_invalid", reader.INVALID))

    def test_no_failure_carries_the_query(self):
        path, _ = serve(self, lambda target: (500, b"boom"))
        with self.assertRaises(DomainError) as raised:
            ReadClient(path).read({"action": "messages", "query": "secret-search-words"})
        self.assertNotIn("secret-search-words", str(raised.exception))


class TextsTest(unittest.TestCase):
    """The description and the two changed argument texts are word for word what the connector's Go tool says."""

    def test_the_description_carries_the_connectors_exact_chats_sentence(self):
        sentence = (" Chats are listed newest activity first; since (Unix seconds, or an ISO-8601 time with offset) "
                    "keeps only chats whose last message is at or after it.")
        self.assertIn("acknowledge WhatsApp messages." + sentence + " This tool never sends", operations.READ_DESCRIPTION)
        properties = operations.READ_ARGUMENTS["properties"]
        self.assertEqual(properties["since"]["description"],
                         "For chats or sent: only items at or after this time, as Unix seconds or an "
                         "ISO-8601 time with offset.")
        self.assertEqual(properties["after_chat"]["description"],
                         "next_after from chats, keeping the same query and since.")


class GuidanceTest(unittest.TestCase):
    GUIDANCE = (Path(__file__).resolve().parents[3] / "qorqut-agentic/src/qorqut_agentic/resources/defaults/operations"
                / "source-instructions/whatsapp/qorqut_whatsapp/guidance.md")

    def texts(self):
        return (self.GUIDANCE, FOLDER / "plugin" / "skills" / "whatsapp" / "SKILL.md")

    def test_both_texts_say_how_chats_are_listed_and_a_review_is_finished(self):
        for path in self.texts():
            with self.subTest(path.name):
                text = " ".join(path.read_text().split())
                for fragment in ("`chats` lists newest activity first", "`Group: `", "`is_group: true`",
                                 "`since` set to the time of your last finished review", "`next_after` to the end",
                                 "read every returned chat with `messages`",
                                 "the new review time is saved in your private working notes only then"):
                    self.assertIn(fragment, text)
                self.assertNotIn("privacy", text.lower())


if __name__ == "__main__":
    unittest.main()
