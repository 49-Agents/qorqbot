"""The owner's chat privacy rules: the private rule file, ``filter_read`` as the host's second check of a read, the
owner's ``list``/``set`` actions (the receiver reload and the download purge included), the receiver's
``--privacy-file``, and the owner-only route.

A stand-in connector answers ``/chats`` on a real Unix socket in a temporary folder, and a fake helper process records the
command line; nothing contacts WhatsApp. Every id and name here is made up."""
import http.server
import json
import os
import signal
import socketserver
import stat
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

from qorqut_operations.contracts import DomainError, plain
from qorqut_system import private_files
from qorqut.instance_paths import InstancePaths

from whatsapp_runtime import READ, Env, Instance  # noqa: E402,F401  (puts the extension's package first)
from test_whatsapp_media import CHAT as MEDIA_CHAT, MESSAGE as MEDIA_MESSAGE, Base as MediaBase  # noqa: E402
from qorqut_whatsapp import binding, media, privacy  # noqa: E402
from qorqut_whatsapp.extension import create  # noqa: E402
from qorqut_whatsapp.receiver import Receiver  # noqa: E402

HIDDEN = "120363000000000001@lid"
ALIAS = "447700900001@s.whatsapp.net"
SEND = "120363000000000002@lid"
OTHER = "120363000000000003@lid"
MESSAGE = "3EB0A1B2C3D4E5F60718"
RULES = [{"chat_id": HIDDEN, "aliases": [ALIAS], "mode": "hidden", "name": "Dana"},
         {"chat_id": SEND, "aliases": [], "mode": "send_only", "name": "Bank"}]


class Helper:
    """The helper's ``/chats`` on a Unix socket: answers the chats it holds and records every request."""

    def __init__(self, socket_path, chats=(), next_after=""):
        self.chats, self.next_after, self.requests = list(chats), next_after, []
        holder = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                target = urlsplit(self.path)
                holder.requests.append((target.path, {key: values[0] for key, values
                                                      in parse_qs(target.query, keep_blank_values=True).items()}))
                body = json.dumps({"chats": holder.chats, "next_after": holder.next_after}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self.server = Server(str(socket_path), Handler)
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.01), daemon=True)
        self.thread.start()

    def stop(self):
        if self.thread.is_alive():
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(5)


class Reloader:
    """A stand-in receiver that only counts the reloads asked of it."""

    def __init__(self):
        self.reloads = 0

    def reload(self):
        self.reloads += 1
        return True


class Case(unittest.TestCase):
    def setUp(self):
        self.instance = Instance(self)
        self.root = self.instance.root
        self.paths = InstancePaths(self.root, {})
        self.receiver = Reloader()

    def serve(self, chats=(), next_after=""):
        socket = binding.socket_path(self.root)
        private_files.make_private_directory(socket.parent, parents=True)
        helper = Helper(socket, chats, next_after)
        self.addCleanup(helper.stop)
        return helper

    def downloads(self, chat):
        return self.root / "operations" / "agents" / self.instance.agent / "downloads" / "whatsapp" / media.part(chat)

    def save_download(self, chat, name="pixels.jpg"):
        folder = self.downloads(chat)
        private_files.make_private_directory(folder, parents=True)
        path = folder / name
        path.write_bytes(b"PIXELS")
        path.chmod(0o600)
        return path


class FileTest(Case):
    """The rule file: absent, valid, invalid, unprivate or a link."""

    def test_a_missing_file_is_no_rules(self):
        self.assertEqual(privacy.read(self.root), [])

    def test_the_rules_round_trip_privately_and_the_whole_file_is_replaced(self):
        privacy.write(self.root, RULES)
        self.assertEqual(privacy.read(self.root), RULES)
        path = privacy.path(self.root)
        self.assertEqual(json.loads(path.read_text()), {"version": 1, "chats": RULES})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual([name for name in os.listdir(path.parent) if name.startswith("." + privacy.NAME)], [])
        privacy.write(self.root, [])
        self.assertEqual(privacy.read(self.root), [])

    def test_an_invalid_file_is_refused_with_a_fixed_sentence(self):
        path = privacy.path(self.root)
        private_files.make_private_directory(path.parent, parents=True)
        bad = {"not json": b"{", "not an object": b"[]", "wrong version": b'{"version": 2, "chats": []}',
               "chats not a list": b'{"version": 1, "chats": {}}',
               "a visible rule": json.dumps({"version": 1, "chats": [{"chat_id": HIDDEN, "aliases": [], "mode": "visible",
                                                                      "name": "Dana"}]}).encode(),
               "aliases not strings": json.dumps({"version": 1, "chats": [{"chat_id": HIDDEN, "aliases": [7],
                                                                           "mode": "hidden", "name": "Dana"}]}).encode(),
               "a missing name": json.dumps({"version": 1, "chats": [{"chat_id": HIDDEN, "aliases": [], "mode": "hidden"}]}).encode()}
        for label, data in bad.items():
            with self.subTest(label):
                path.write_bytes(data)
                path.chmod(0o600)
                with self.assertRaises(DomainError) as caught:
                    privacy.read(self.root)
                self.assertEqual((caught.exception.code, str(caught.exception)), ("invalid_configuration", privacy.INVALID))
                self.assertNotIn(HIDDEN, str(caught.exception))

    def test_an_unprivate_file_and_a_link_are_refused(self):
        path = privacy.path(self.root)
        privacy.write(self.root, RULES)
        path.chmod(0o644)
        with self.assertRaises(DomainError) as caught:
            privacy.read(self.root)
        self.assertEqual(caught.exception.code, "invalid_configuration")
        path.chmod(0o600)
        elsewhere = path.with_name("elsewhere.json")
        elsewhere.write_text(json.dumps({"version": 1, "chats": []}))
        elsewhere.chmod(0o600)
        path.unlink()
        path.symlink_to(elsewhere)
        with self.assertRaises(DomainError) as caught:
            privacy.read(self.root)
        self.assertEqual((caught.exception.code, str(caught.exception)), ("invalid_configuration", privacy.INVALID))

    def test_write_refuses_rules_the_contract_refuses(self):
        for label, rules in (("a visible rule", [{"chat_id": HIDDEN, "aliases": [], "mode": "visible", "name": "Dana"}]),
                             ("a numeric alias", [{"chat_id": HIDDEN, "aliases": [7], "mode": "hidden", "name": "Dana"}]),
                             ("no id", [{"chat_id": "", "aliases": [], "mode": "hidden", "name": "Dana"}])):
            with self.subTest(label):
                with self.assertRaises(DomainError):
                    privacy.write(self.root, rules)
                self.assertFalse(privacy.path(self.root).exists())


class IdsTest(unittest.TestCase):
    def test_rule_ids_cover_chat_id_and_aliases_of_the_modes(self):
        self.assertEqual(privacy.rule_ids(RULES, privacy.PRIVATE_MODES), {HIDDEN, ALIAS, SEND})
        self.assertEqual(privacy.rule_ids(RULES, (privacy.HIDDEN,)), {HIDDEN, ALIAS})
        self.assertEqual(privacy.rule_ids([], privacy.PRIVATE_MODES), set())


class FilterTest(unittest.TestCase):
    """``filter_read``: the host's second check of the helper's answer."""

    def test_chats_loses_a_hidden_chat_and_keeps_a_send_only_one(self):
        answer = {"chats": [{"id": HIDDEN, "name": "Dana"}, {"id": ALIAS, "name": "Dana"},
                            {"id": SEND, "name": "Bank", "send_only": True}, {"id": OTHER, "name": "Team"}],
                  "next_after": "cursor"}
        filtered = privacy.filter_read("chats", answer, RULES)
        self.assertEqual([chat["id"] for chat in filtered["chats"]], [SEND, OTHER])
        self.assertEqual(filtered["next_after"], "cursor")

    def test_messages_lose_a_hidden_or_send_only_chat_and_keep_the_cursor(self):
        answer = {"messages": [{"chat_id": HIDDEN, "id": "1"}, {"chat_id": ALIAS, "id": "2"},
                               {"chat_id": SEND, "id": "3"}, {"chat_id": OTHER, "id": "4"}], "next_before": "cursor"}
        filtered = privacy.filter_read("messages", answer, RULES)
        self.assertEqual([message["id"] for message in filtered["messages"]], ["4"])
        self.assertEqual(filtered["next_before"], "cursor")

    def test_sent_hides_private_messages_and_copies(self):
        answer = {"messages": [{"chat_id": HIDDEN, "id": "secret"},
                               {"chat_id": SEND, "id": "silent"},
                               {"chat_id": OTHER, "id": "visible", "copies": [
                                   {"chat_id": ALIAS, "message_id": "secret"},
                                   {"chat_id": SEND, "message_id": "silent"},
                                   {"chat_id": OTHER, "message_id": "allowed"}]}]}
        filtered = privacy.filter_read("sent", answer, RULES)
        self.assertEqual([m["id"] for m in filtered["messages"]], ["visible"])
        self.assertEqual(filtered["messages"][0]["copies"], [{"chat_id": OTHER, "message_id": "allowed"}])

    def test_changes_lose_items_by_their_message_chat_id(self):
        answer = {"changes": [{"cursor": 1, "message": {"chat_id": HIDDEN, "id": "1"}},
                              {"cursor": 2, "message": {"chat_id": SEND, "id": "3"}},
                              {"cursor": 3, "message": {"chat_id": OTHER, "id": "4"}}], "next_after": 3,
                  "has_more": False}
        filtered = privacy.filter_read("changes", answer, RULES)
        self.assertEqual([change["cursor"] for change in filtered["changes"]], [3])
        self.assertEqual((filtered["next_after"], filtered["has_more"]), (3, False))

    def test_status_and_an_empty_rule_file_are_left_alone(self):
        answer = {"connected": True, "indexed_messages": 3}
        self.assertIs(privacy.filter_read("status", answer, RULES), answer)
        page = {"chats": [{"id": HIDDEN}]}
        self.assertIs(privacy.filter_read("chats", page, []), page)


class PanelTest(Case):
    """The owner's ``list`` and ``set`` over the helper's chat list and the rule file."""

    def setUp(self):
        super().setUp()
        self.instance.new_layout(version=1)
        self.helper = self.serve(())
        self.helper.chats = [{"id": OTHER, "name": "Team", "aliases": []},
                             {"id": SEND, "name": "Bank", "aliases": [], "send_only": True}]

    def test_list_answers_one_page_and_the_whole_rule_file(self):
        privacy.write(self.root, RULES)
        answer = privacy.list(self.paths)
        self.assertEqual(answer, {"chats": [{"id": OTHER, "name": "Team", "aliases": [], "mode": "visible"},
                                            {"id": SEND, "name": "Bank", "aliases": [], "mode": "send_only"}],
                                  "next_after": "", "rules": [{"chat_id": HIDDEN, "name": "Dana", "mode": "hidden"},
                                                              {"chat_id": SEND, "name": "Bank", "mode": "send_only"}],
                                  "connected": True})
        self.assertEqual(self.helper.requests[0][0], "/chats")
        self.assertEqual((self.helper.requests[0][1]["query"], self.helper.requests[0][1]["limit"]), ("", "50"))

    def test_list_without_a_reachable_helper_still_returns_the_rules(self):
        privacy.write(self.root, RULES)
        self.helper.stop()
        self.assertEqual(privacy.list(self.paths)["connected"], False)
        self.assertEqual(len(privacy.list(self.paths)["rules"]), 2)

    def test_list_without_a_binding_returns_the_rules_disconnected(self):
        privacy.write(self.root, RULES)
        binding.root_binding(self.root).unlink()
        self.assertEqual(privacy.list(self.paths)["connected"], False)
        self.assertEqual(len(privacy.list(self.paths)["rules"]), 2)

    def test_set_hidden_writes_reloads_and_purges_every_id_of_the_rule(self):
        self.helper.chats = [{"id": HIDDEN, "name": "Dana", "aliases": [ALIAS]}]
        for chat in (HIDDEN, ALIAS, OTHER):
            self.save_download(chat)
        self.save_download(ALIAS, "voice.ogg.transcript.txt")
        answer = privacy.set(self.paths, self.receiver, HIDDEN, "hidden")
        self.assertEqual(privacy.read(self.root), [{"chat_id": HIDDEN, "aliases": [ALIAS], "mode": "hidden",
                                                    "name": "Dana"}])
        self.assertFalse(self.downloads(HIDDEN).exists())
        self.assertFalse(self.downloads(ALIAS).exists())
        self.assertTrue((self.downloads(OTHER) / "pixels.jpg").is_file())
        self.assertEqual(self.receiver.reloads, 1)
        self.assertEqual(answer["rules"], [{"chat_id": HIDDEN, "name": "Dana", "mode": "hidden"}])
        self.assertEqual(answer["connected"], True)
        self.assertEqual(self.helper.requests[0], ("/chats", {"chat_id": "", "query": HIDDEN, "before": "",
                                                              "after_chat": "", "after": "0", "limit": "50"}))

    def test_set_send_only_then_visible(self):
        self.helper.chats = [{"id": SEND, "name": "Bank", "aliases": []}]
        answer = privacy.set(self.paths, self.receiver, SEND, "send_only")
        self.assertEqual(privacy.read(self.root), [{"chat_id": SEND, "aliases": [], "mode": "send_only", "name": "Bank"}])
        self.assertEqual(answer["rules"], [{"chat_id": SEND, "name": "Bank", "mode": "send_only"}])
        self.assertEqual(privacy.set(self.paths, self.receiver, SEND, "visible")["rules"], [])
        self.assertEqual(privacy.read(self.root), [])
        self.assertEqual(self.receiver.reloads, 2)

    def test_set_hidden_scopes_the_rule_and_purges_no_folder_when_none_was_saved(self):
        self.helper.chats = [{"id": HIDDEN, "name": "Dana", "aliases": [ALIAS, HIDDEN]}]
        answer = privacy.set(self.paths, self.receiver, HIDDEN, "hidden")
        self.assertEqual(privacy.read(self.root)[0]["aliases"], [ALIAS])
        self.assertEqual(answer["rules"][0]["chat_id"], HIDDEN)
        self.assertEqual(self.receiver.reloads, 1)

    def test_set_an_unknown_chat_is_refused_with_a_quiet_fixed_sentence(self):
        with self.assertRaises(DomainError) as caught:
            privacy.set(self.paths, self.receiver, HIDDEN, "hidden")
        error = caught.exception
        self.assertEqual((error.code, str(error)), ("not_found", privacy.NOT_FOUND))
        for value in (HIDDEN, ALIAS, "Dana", "Bank"):
            self.assertNotIn(value, str(error))
        self.assertFalse(privacy.path(self.root).exists())
        self.assertEqual(self.receiver.reloads, 0)

    def test_set_matches_the_helper_chat_by_its_exact_id_only(self):
        self.helper.chats = [{"id": OTHER, "name": HIDDEN, "aliases": []}]
        with self.assertRaises(DomainError) as caught:
            privacy.set(self.paths, self.receiver, HIDDEN, "hidden")
        self.assertEqual(caught.exception.code, "not_found")

    def test_set_refuses_an_unknown_mode_or_an_oversized_chat_id(self):
        with self.assertRaises(DomainError) as caught:
            privacy.set(self.paths, self.receiver, HIDDEN, "secret")
        self.assertEqual((caught.exception.code, str(caught.exception)), ("validation_error", privacy.INVALID_MODE))
        with self.assertRaises(DomainError) as caught:
            privacy.set(self.paths, self.receiver, "x" * (privacy.ID_LIMIT + 1), "hidden")
        self.assertEqual((caught.exception.code, str(caught.exception)), ("validation_error", privacy.INVALID_ID))
        self.assertEqual(self.receiver.reloads, 0)

    def test_a_stored_rule_changes_mode_with_the_helper_unreachable(self):
        privacy.write(self.root, [{"chat_id": HIDDEN, "aliases": [ALIAS], "mode": "hidden", "name": "Dana"}])
        self.helper.stop()
        answer = privacy.set(self.paths, self.receiver, ALIAS, "send_only")
        self.assertEqual(privacy.read(self.root), [{"chat_id": HIDDEN, "aliases": [ALIAS], "mode": "send_only",
                                                    "name": "Dana"}])
        self.assertEqual(answer["connected"], False)
        self.assertEqual(self.receiver.reloads, 1)


class ReadSecondDefenseTest(unittest.TestCase):
    """``whatsapp_read`` applies the rules to what the helper answered, whatever the helper left in."""

    class Fixed:
        ANSWERS = {
            "chats": {"chats": [{"id": HIDDEN, "name": "Dana"}, {"id": SEND, "name": "Bank", "send_only": True},
                                {"id": OTHER, "name": "Team"}], "next_after": "c1"},
            "messages": {"messages": [{"chat_id": HIDDEN, "id": "1"}, {"chat_id": SEND, "id": "2"},
                                      {"chat_id": OTHER, "id": "3"}], "next_before": "m1"},
            "changes": {"changes": [{"cursor": 1, "message": {"chat_id": HIDDEN}}, {"cursor": 2, "message": {"chat_id": OTHER}}],
                        "next_after": 2, "has_more": False},
            "status": {"connected": True},
        }

        def __init__(self):
            self.asked = []

        def read(self, args):
            self.asked.append(dict(args))
            return dict(self.ANSWERS[args["action"]])

    def test_a_read_drops_what_the_rules_hide(self):
        env = Env(self)
        privacy.write(env.root, RULES)
        fixed = self.Fixed()
        env.operations.reader_factory = lambda socket: fixed
        self.assertEqual([chat["id"] for chat in env.ok(READ, {"action": "chats"})["chats"]], [SEND, OTHER])
        self.assertEqual(env.ok(READ, {"action": "chats"})["next_after"], "c1")
        self.assertEqual([message["id"] for message in env.ok(READ, {"action": "messages", "chat_id": OTHER})["messages"]], ["3"])
        changes = env.ok(READ, {"action": "changes"})
        self.assertEqual([change["cursor"] for change in changes["changes"]], [2])
        self.assertEqual((changes["next_after"], changes["has_more"]), (2, False))
        self.assertEqual(env.ok(READ, {"action": "status"}), {"connected": True})

    def test_the_compact_page_is_made_from_the_filtered_one_and_one_message_opens_whole(self):
        env = Env(self)
        privacy.write(env.root, RULES)

        def row(chat, identity, sender):
            return {"chat_id": chat, "id": identity, "sender": sender, "sender_name": sender, "from_me": False, "sent_at": 5,
                    "kind": "text", "text": "the invoice of " + sender, "state": "active", "edited": False, "source": "live"}

        rows = [row(HIDDEN, "0", "quenby"), *(row(OTHER, str(number), "tarquin") for number in range(1, 7))]
        env.operations.reader_factory = lambda socket: type("Fixed", (), {"read": lambda self, args: {"messages": rows}})()
        found = env.ok(READ, {"action": "messages", "query": "invoice"})
        self.assertEqual(found["speakers"], {"Other1": {"sender": "tarquin", "sender_name": "tarquin", "from_me": False}})
        self.assertEqual([entry[4] for entry in found["messages"]], ["1", "2", "3", "4", "5", "6"])
        self.assertNotIn("quenby", json.dumps(found))
        opened = env.ok(READ, {"action": "messages", "chat_id": OTHER, "message_id": "1", "sent_at": 5})
        self.assertEqual(opened, {"messages": [rows[1]]})

    def test_a_since_bounded_ordered_page_still_loses_the_hidden_chat(self):
        env = Env(self)
        privacy.write(env.root, RULES)
        fixed = self.Fixed()
        env.operations.reader_factory = lambda socket: fixed
        answer = env.ok(READ, {"action": "chats", "since": 1797044400})
        self.assertEqual([chat["id"] for chat in answer["chats"]], [SEND, OTHER])     # the helper's newest-first order
        self.assertEqual(answer["next_after"], "c1")
        self.assertEqual(fixed.asked[-1]["since"], 1797044400)
        self.assertEqual(env.ok(READ, {"action": "chats", "since": "2026-12-12T03:00:00Z"})["next_after"], "c1")
        self.assertEqual(fixed.asked[-1]["since"], "2026-12-12T03:00:00Z")


class MediaTest(MediaBase):
    """``whatsapp_media`` refuses a hidden or send-only chat exactly as it refuses an unknown one, before any work."""

    def test_a_rule_chat_is_refused_and_nothing_is_downloaded(self):
        alias = "447700900002@s.whatsapp.net"
        self.helper.add(MEDIA_CHAT, MEDIA_MESSAGE)
        for mode in (privacy.HIDDEN, privacy.SEND_ONLY):
            for chat in (MEDIA_CHAT, alias):
                with self.subTest(mode=mode, chat=chat):
                    privacy.write(self.root, [{"chat_id": MEDIA_CHAT, "aliases": [alias], "mode": mode, "name": "Dana"}])
                    caught = self.refused(chat=chat)
                    self.assertEqual((caught.code, str(caught)), media.REFUSALS["not_found"])
                    self.assertEqual(self.helper.calls, [])
                    self.assertFalse(self.downloads_folder(MEDIA_CHAT).exists())


class ReportingProcess:
    """A child process that only records what was asked of it."""

    def __init__(self, args, **options):
        self.args, self.options, self.code, self.signals = list(args), options, None, []

    def poll(self):
        return self.code

    def send_signal(self, number):
        self.signals.append(number)

    def terminate(self):
        self.code = 1

    def wait(self, timeout=None):
        return self.code


class ReceiverTest(unittest.TestCase):
    def setUp(self):
        self.instance = Instance(self)
        self.paths = InstancePaths(self.instance.root, {})
        self.processes = []

    def popen(self, args, **options):
        process = ReportingProcess(args, **options)
        self.processes.append(process)
        return process

    def start(self):
        self.instance.new_layout(version=1)
        receiver = Receiver(self.paths, popen=self.popen)
        receiver.start()
        self.addCleanup(receiver.stop)
        return receiver

    def test_the_receiver_always_names_the_privacy_file(self):
        self.start()
        [process] = self.processes
        self.assertEqual(process.args[process.args.index("--privacy-file") + 1], str(privacy.path(self.instance.root)))
        self.assertNotIn("--pair", process.args)

    def test_reload_signals_only_a_running_child(self):
        if not hasattr(signal, "SIGHUP"):
            self.skipTest("this system has no SIGHUP")
        receiver = self.start()
        self.assertFalse(Receiver(self.paths, popen=self.popen).reload())     # nothing runs: no-op
        self.assertTrue(receiver.reload())
        [process] = self.processes
        self.assertEqual(process.signals, [signal.SIGHUP])
        process.code = 0                                                      # it exited since
        self.assertFalse(receiver.reload())
        self.assertEqual(process.signals, [signal.SIGHUP])


class RouteTest(unittest.TestCase):
    def test_the_owner_route_is_the_exact_path_and_no_tool_is_added(self):
        extension = create()
        routes = extension.owner_routes()
        self.assertEqual([(route.method, route.path) for route in routes],
                         [("POST", ("root", "extensions", "whatsapp", "privacy"))])
        self.assertTrue(callable(routes[0].handler))
        self.assertEqual([entry.name for entry in extension.catalog()[0].entries],
                         ["whatsapp_send", "whatsapp_send_file", "whatsapp_read", "whatsapp_media"])
        self.assertEqual(set(extension.policy_rules()),
                         {"whatsapp_send", "whatsapp_send_file", "whatsapp_read", "whatsapp_media"})