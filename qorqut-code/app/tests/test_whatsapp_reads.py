"""Reading through the host: ``whatsapp_read`` has the connector's own read tool's four actions, schema and answers, and asks
the connector the way that tool did, over the connector's read socket. A stand-in connector listens on a real Unix socket in
a temporary folder and answers canned data; nothing contacts WhatsApp."""
import base64
import http.server
import json
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

from qorqut_operations.contracts import DomainError

from whatsapp_runtime import READ  # noqa: F401  (puts the extension's package first on the import path)
from qorqut_whatsapp import reader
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
                     {"action": "chats", "after_chat": "x" * 257}, {"action": "chats", "limit": "5"},
                     {"action": "changes", "after": 1.5}, {"action": "chats", "query": 5},
                     {"action": "messages", "chat_id": "c", "before": "x" * 1025}):
            self.refused(args, bounds)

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
        self.assertEqual(reader.ACTIONS, ("status", "chats", "messages", "changes"))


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


if __name__ == "__main__":
    unittest.main()
