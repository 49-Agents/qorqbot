"""The expert sessions' owner routes, through the real transport dispatch and the real ``ExpertHttp``.

Every route, what it hands the store and the runtime, what it answers, and the owner-only boundary (any ``Authorization``
header is refused before anything runs). The chat state and the older page are read from a real transcript fixture; a
message opens and sends through a fake runtime; an attachment lands in the session's own work folder. Nothing here
starts a host or a client. Needs the service extras (Starlette); without them the module is skipped."""

import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError

try:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    SERVICE = True
except ImportError:  # the service extras are not installed
    SERVICE = False

from qorqut.expert_agents import http
from qorqut.expert_agents.http import ExpertHttp
from qorqut.expert_agents.store import FOUND_FIELDS
from qorqut.managed_runtime import state as layout

OWNER = "owner-principal"
SESSION = "abc234"
OTHER = "def567"
# The host state folder is named by the row's internal uuid, never by the id the owner sees.
SESSION_UUID = "11111111-1111-4111-8111-111111111111"
CONVERSATION = "b0c1d2e3-4f50-4617-8a9b-0c1d2e3f4a5b"
BASE = "/api/root/expert-agents"
JSON = {"Content-Type": "application/json"}
ROW = {"id": SESSION, "uuid": SESSION_UUID, "class": "business-planner", "name": "Quarter plan", "name_by": "owner",
       "summary": "Planning the quarter", "state": "working", "archived": False, "provider": "claude", "model": None,
       "effort": None, "conversation_id": CONVERSATION, "created_at": "2026-12-08T09:00:00.000Z",
       "updated_at": "2026-12-08T10:00:00.000Z", "last_reply_at": "2026-12-08T10:00:00.000Z",
       "seen_at": "2026-12-08T09:30:00.000Z"}
OLDER_ROW = {**ROW, "id": OTHER, "uuid": "22222222-2222-4222-8222-222222222222", "name": "First",
             "last_reply_at": None, "seen_at": None, "updated_at": "2026-12-08T09:10:00.000Z"}


class FakeStore:
    """The session store as the routes use it: records every call and answers its rows."""

    def __init__(self, work_folder):
        self.calls, self.rows, self.work_folder_path = [], {SESSION: dict(ROW), OTHER: dict(OLDER_ROW)}, work_folder

    def _row(self, session_id):
        row = self.rows.get(session_id)
        if row is None:
            raise DomainError("not_found", "That expert session does not exist")
        return row

    def list(self, include_archived=False):
        self.calls.append(("list", (), {"include_archived": include_archived}))
        return [dict(row) for row in self.rows.values() if include_archived or not row.get("archived")]

    def get(self, session_id):
        self.calls.append(("get", (session_id,), {}))
        return dict(self._row(session_id))

    def create(self, class_id, provider, name=None):
        self.calls.append(("create", (class_id, provider, name), {}))
        return {**dict(ROW), "id": "new234", "class": class_id, "provider": provider, "name": name, "name_by": "owner" if name else None}

    def rename(self, session_id, name):
        self.calls.append(("rename", (session_id, name), {}))
        row = self._row(session_id)
        row.update(name=name)
        if "name_by" in row:                      # a store row of Qorqbot's own; a found row has no such field
            row["name_by"] = "owner"
        return dict(row)

    def set_state(self, session_id, state):
        self.calls.append(("set_state", (session_id, state), {}))
        row = self._row(session_id)
        row.update(state=state)
        return dict(row)

    def archive(self, session_id):
        self.calls.append(("archive", (session_id,), {}))
        row = self._row(session_id)
        row.update(archived=True)
        return dict(row)

    def set_options(self, session_id, changes):
        self.calls.append(("set_options", (session_id, changes), {}))
        row = self._row(session_id)
        row.update(changes)
        return dict(row)

    def mark_seen(self, session_id, at):
        self.calls.append(("mark_seen", (session_id, at), {}))
        row = self._row(session_id)
        row.update(seen_at=at)
        return dict(row)

    def work_folder(self, session_id):
        self.calls.append(("work_folder", (session_id,), {}))
        return self.work_folder_path

    def names(self):
        return [name for name, _, _ in self.calls]


class FakeRuntime:
    """The runtime as the routes use it: a status the test sets, and recorded opens, sends and stops."""

    def __init__(self):
        self.calls, self.ticks = [], 0
        self.status_view = {"open": True, "turn_running": False, "client": "claude", "conversation_id": CONVERSATION}
        self.option_defaults_view = None        # a found conversation's transcript model, when a test sets one

    def status(self, session_id):
        self.calls.append(("status", (session_id,), {}))
        return dict(self.status_view)

    def open(self, session_id):
        self.calls.append(("open", (session_id,), {}))
        self.status_view["open"] = True
        return {"open": True}

    def send(self, session_id, text, message_uuid):
        self.calls.append(("send", (session_id, text, message_uuid), {}))
        self.status_view["turn_running"] = True
        return {"sent": True}

    def interrupt(self, session_id):
        self.calls.append(("interrupt", (session_id,), {}))
        self.status_view["turn_running"] = False
        return {"stopped": True}

    def close(self, session_id):
        self.calls.append(("close", (session_id,), {}))
        self.status_view["open"] = False
        return {"closing": True}

    def tick(self):
        self.ticks += 1

    def option_defaults(self, row):
        self.calls.append(("option_defaults", (), {"row": row}))
        if self.option_defaults_view is not None:
            return self.option_defaults_view
        provider = row.get("provider") or row.get("client")
        return {"claude": ("opus", "medium"), "codex": ("gpt-6-luna", "high")}.get(provider, (None, None))

    def apply_options(self, session_id, model=None, effort=None):
        self.calls.append(("apply_options", (session_id, model, effort), {}))
        # As the runtime does: nothing set is not handed to a host, and a value only reaches an open one.
        return self.status_view.get("open") is True and (model is not None or effort is not None)

    def names(self):
        return [name for name, _, _ in self.calls]


PROVIDERS = {"providers": [{"id": "claude", "name": "Claude Code", "ready": True},
                           {"id": "codex", "name": "Codex", "ready": False}],
             "default_provider": "claude"}


def claude(kind, uuid, text=None, *, stop=None, timestamp="2026-12-08T10:00:00.000Z"):
    return {"type": kind, "uuid": uuid, "sessionId": CONVERSATION, "timestamp": timestamp,
            "message": {"role": kind, "content": [{"type": "text", "text": text}] if text is not None else [],
                        "model": "claude-test", "stop_reason": stop}}


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class RouteTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.folder = Path(holder.name)
        self.classes_root = self.folder / "operations" / "expert-agents"
        self.work_folder = self.classes_root / "work" / "business-planner" / SESSION
        self.work_folder.mkdir(parents=True)
        self.store, self.runtime = FakeStore(self.work_folder), FakeRuntime()
        self.surface = ExpertHttp(store=self.store, runtime=self.runtime, classes_root=self.classes_root,
                                  providers=lambda: PROVIDERS)
        self.surface.interval = 3600            # the tick is not part of a request
        from qorqut.transport.http import HTTPAPI

        @contextmanager
        def read():
            repository = SimpleNamespace(get=lambda name: {"owner_principal_id": OWNER})
            yield SimpleNamespace(repository=lambda name, **options: repository)

        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = SimpleNamespace(database=SimpleNamespace(read=read), require_authority=lambda: None,
                                      expert_agents=self.surface, paths=SimpleNamespace(runtime="/nonexistent"))
        api.authentication = SimpleNamespace(installation_owner=lambda: (SimpleNamespace(id=OWNER, display_name="Owner"),))
        api.origins = SimpleNamespace(validate=lambda request, mutation=False: None)
        api.statuses, api.owner_routes = {}, {}
        api.route_counters = SimpleNamespace(record=lambda *args, **options: None)
        api.context = lambda actor, slug=None: (SimpleNamespace(principal_kind="human", principal_id=OWNER), None)
        self.api = api

        async def handler(request):
            return await api(request)
        self.client = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])]))
        self.addCleanup(self.client.close)

    # ----- helpers ---------------------------------------------------------------------------------------------------

    def get(self, tail, headers=None, **options):
        return self.client.get(f"{BASE}/{tail}", params=options.pop("params", None), headers=headers or {})

    def post(self, tail, body=None, headers=None):
        content = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body))
        return self.client.post(f"{BASE}/{tail}", content=content, headers={**JSON, **(headers or {})})

    def data(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def host_record(self, transcript, client="claude", conversation=CONVERSATION):
        """The host's own record: it is where the transcript of this session's conversation is."""
        folder = self.classes_root.parent / ".runtime" / "expert-agents" / SESSION_UUID
        folder.mkdir(parents=True, exist_ok=True)
        layout.write_json_private(folder / "host.json", {"schema_version": 1, "state": "ready", "client": client,
                                                        "session_id": conversation, "transcript_path": str(transcript)})

    def found_row(self, **overrides):
        """One conversation found on disk, in the main folder: movable, in the group of everything else, no model of its own."""
        row = {"id": "fnd234", "uuid": "33333333-3333-4333-8333-333333333333", "client": "claude",
               "conversation_id": CONVERSATION, "home": str(self.folder / "claude"), "default_home": True,
               "path": str(self.folder / "conversation.jsonl"), "cwd": str(self.classes_root), "class": None,
               "group": None, "name": "", "title": "From the terminal", "first_message": "Hello", "state": "open",
               "archived": False, "model": None, "effort": None, "created_at": "2026-12-08T09:00:00.000Z",
               "updated_at": "2026-12-08T09:00:00.000Z", "last_active_at": "2026-12-08T10:00:00.000Z",
               "last_reply_at": None, "seen_at": None}
        row.update(overrides)
        self.assertEqual(set(row), set(FOUND_FIELDS))
        return row

    def transcript(self, records):
        path = self.folder / "transcript.jsonl"
        path.write_text("".join(json.dumps(record) + "\n" for record in records))
        self.host_record(path)
        return path

    # ----- who may call ----------------------------------------------------------------------------------------------

    def test_every_route_refuses_an_authorization_header_before_anything_runs(self):
        for method, tail, body in (("GET", "classes", None), ("GET", "sessions", None), ("GET", f"sessions/{SESSION}/chat", None),
                                   ("GET", f"sessions/{SESSION}/chat/history?before=0", None),
                                   ("GET", f"sessions/{SESSION}/chat/events", None),
                                   ("POST", "sessions", {"class": "business-planner"}),
                                   ("POST", f"sessions/{SESSION}", {"name": "New"}),
                                   ("POST", f"sessions/{SESSION}/archive", None), ("POST", f"sessions/{SESSION}/seen", None),
                                   ("POST", f"sessions/{SESSION}/chat/messages", {"text": "hi", "idempotency_key": "key-000001"}),
                                   ("POST", f"sessions/{SESSION}/chat/interrupt", None),
                                   ("GET", f"sessions/{SESSION}/chat/options", None),
                                   ("GET", f"sessions/{SESSION}/chat/models", None),
                                   ("POST", f"sessions/{SESSION}/chat/options", {"model": "sonnet"}),
                                   ("POST", f"sessions/{SESSION}/chat/attachments", b"bytes")):
            with self.subTest(method=method, tail=tail):
                headers = {"Authorization": "Bearer agent-credential"}
                response = (self.get(tail, headers=headers) if method == "GET" else self.post(tail, body, headers=headers))
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "forbidden"))
        self.assertEqual((self.store.calls, self.runtime.calls), ([], []))

    def test_every_change_is_refused_whole_while_writes_are_paused_and_no_read_is(self):
        self.runtime.status_view["open"] = False
        self.surface.session_work.hold("backup")
        for tail, body in (("sessions", {"class": "business-planner", "provider": "claude"}),
                           (f"sessions/{SESSION}", {"name": "New", "state": "done"}),
                           (f"sessions/{SESSION}/archive", None), (f"sessions/{SESSION}/seen", None),
                           (f"sessions/{SESSION}/chat/messages", {"text": "hi", "idempotency_key": "key-000001"}),
                           (f"sessions/{SESSION}/chat/interrupt", None),
                           (f"sessions/{SESSION}/chat/options", {"model": "sonnet"})):
            with self.subTest(tail=tail):
                error = self.post(tail, body).json()["error"]
                self.assertEqual((error["code"], error["message"]), ("maintenance", "Writes are unavailable during maintenance"))
        error = self.post(f"sessions/{SESSION}/chat/attachments", b"bytes",
                          headers={"X-File-Name": "note.txt", "Idempotency-Key": "key-000001"}).json()["error"]
        self.assertEqual(error["code"], "maintenance")
        self.assertFalse((self.work_folder / "uploads").exists())
        self.assertEqual((set(self.store.names()) - {"get"}, set(self.runtime.names())), (set(), set()))
        self.assertEqual(self.get("sessions").status_code, 200)
        self.surface.session_work.release("backup")
        self.assertEqual(self.post(f"sessions/{SESSION}/seen").status_code, 200)

    def test_an_installation_without_the_surface_is_not_found(self):
        self.api.runtime.expert_agents = None
        self.assertEqual(self.get("classes").status_code, 404)

    # ----- GET classes -----------------------------------------------------------------------------------------------

    def test_classes_lists_what_loaded_what_was_refused_and_the_clients(self):
        classes = SimpleNamespace(id="business-planner", title="Business planner", description="Plans work")
        refused = [{"folder": "broken", "reason": "instructions.md is missing"}]
        loader = SimpleNamespace(load=lambda root: ([classes], refused))
        with mock.patch.object(http, "_classes_module", lambda: loader):
            data = self.data(self.get("classes"))
        self.assertEqual(data, {"classes": [{"id": "business-planner", "title": "Business planner", "description": "Plans work"}],
                                "refused": refused, "providers": PROVIDERS["providers"], "default_provider": "claude"})

    # ----- sessions --------------------------------------------------------------------------------------------------

    def test_sessions_lists_rows_newest_first_with_the_dot_and_the_hosts_state(self):
        self.runtime.status_view = {"open": True, "turn_running": True, "client": "claude", "conversation_id": CONVERSATION}
        data = self.data(self.get("sessions"))
        self.assertEqual([row["id"] for row in data["sessions"]], [SESSION, OTHER])
        self.assertEqual(self.store.calls[0], ("list", (), {"include_archived": False}))
        newest, oldest = data["sessions"]
        self.assertEqual((newest["unread"], newest["open"], newest["turn_running"]), (True, True, True))
        self.assertEqual((oldest["unread"], oldest["open"], oldest["turn_running"]), (False, True, True))
        self.assertEqual(newest["name"], "Quarter plan")

    def test_a_new_session_takes_the_default_provider_unless_it_names_one(self):
        created = self.data(self.post("sessions", {"class": "business-planner", "name": "Quarter plan"}))
        self.assertEqual(self.store.calls[-1], ("create", ("business-planner", "claude", "Quarter plan"), {}))
        self.assertEqual((created["class"], created["provider"], created["name"]),
                         ("business-planner", "claude", "Quarter plan"))
        self.data(self.post("sessions", {"class": "business-planner", "provider": "codex"}))
        self.assertEqual(self.store.calls[-1], ("create", ("business-planner", "codex", None), {}))

    def test_a_new_session_needs_a_class_and_known_fields(self):
        for body in ({}, {"provider": "claude"}, {"class": "business-planner", "provider": "other"},
                     {"class": "business-planner", "model": "opus"}, {"class": 4}):
            with self.subTest(body=body):
                response = self.post("sessions", body)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "validation_error"), body)
        self.assertEqual(self.store.calls, [])

    def test_a_session_is_renamed_and_its_state_set(self):
        renamed = self.data(self.post(f"sessions/{SESSION}", {"name": "The plan"}))
        self.assertEqual((renamed["name"], renamed["name_by"]), ("The plan", "owner"))
        restated = self.data(self.post(f"sessions/{SESSION}", {"state": "done"}))
        self.assertEqual(restated["state"], "done")
        self.assertEqual(self.store.names(), ["rename", "set_state"])
        # Both fields in one body apply in that order, and the answer is the row as it is afterwards.
        row = self.data(self.post(f"sessions/{SESSION}", {"name": "Again", "state": "blocked"}))
        self.assertEqual((row["name"], row["state"]), ("Again", "blocked"))
        for body in ({"summary": "x"}, {"name": 3}, {"state": None}):
            self.assertEqual(self.post(f"sessions/{SESSION}", body).status_code, 422, body)

    def test_archive_closes_the_host_first_and_answers_the_row(self):
        self.runtime.status_view["open"] = True
        row = self.data(self.post(f"sessions/{SESSION}/archive"))
        self.assertEqual(self.runtime.names(), ["close", "status"])
        self.assertEqual(self.store.names(), ["archive"])
        self.assertTrue(row["archived"])
        self.assertEqual(row["display_name"], "Quarter plan", "the answer is the row the list draws")

    def test_every_change_answers_the_row_the_list_draws(self):
        # The dashboard updates its row from this answer alone: it carries the presented fields, not the store's bare record.
        fields = {"unread", "open", "turn_running", "origin", "group", "display_name", "folder", "active_at", "movable",
                  "elsewhere"}
        renamed = self.data(self.post(f"sessions/{SESSION}", {"name": "The plan"}))
        self.assertLessEqual(fields, set(renamed), sorted(fields - set(renamed)))
        self.assertEqual((renamed["display_name"], renamed["group"], renamed["origin"], renamed["movable"]),
                         ("The plan", "business-planner", "own", False))
        created = self.data(self.post("sessions", {"class": "business-planner", "name": "New"}))
        self.assertLessEqual(fields, set(created))
        self.assertEqual(created["display_name"], "New")
        seen = self.data(self.post(f"sessions/{SESSION}/seen"))
        self.assertLessEqual(fields, set(seen))
        self.assertFalse(seen["unread"])
        archived = self.data(self.post(f"sessions/{SESSION}/archive"))
        self.assertLessEqual(fields, set(archived))
        # A conversation found on disk answers with its own presentation: where it came from and whether it can move.
        self.store.rows["fnd234"] = self.found_row()
        found = self.data(self.post("sessions/fnd234", {"name": "From the terminal"}))
        self.assertLessEqual(fields, set(found))
        self.assertEqual((found["origin"], found["movable"], found["display_name"], found["group"]),
                         ("found", True, "From the terminal", None))

    def test_seen_marks_the_row_seen_now(self):
        row = self.data(self.post(f"sessions/{SESSION}/seen"))
        name, (session_id, at), _ = self.store.calls[-1]
        self.assertEqual((name, session_id), ("mark_seen", SESSION))
        self.assertTrue(at.endswith("Z") and at > "2026-01-01")
        self.assertEqual(row["seen_at"], at)

    # ----- chat ------------------------------------------------------------------------------------------------------

    def test_the_chat_state_reads_the_transcript_of_the_hosts_conversation(self):
        self.transcript([claude("user", "u1", "Plan the quarter"),
                         claude("assistant", "a1", "Reading the projects"),
                         claude("assistant", "a2", "Here is the plan.", stop="end_turn")])
        self.runtime.status_view.update(turn_running=True)
        data = self.data(self.get(f"sessions/{SESSION}/chat", params={"limit": "30"}))
        self.assertEqual((data["state"], data["working"], data["provider"], data["conversation_id"]),
                         ("live", True, "claude", CONVERSATION))
        self.assertEqual((data["session"]["id"], data["session"]["unread"]), (SESSION, True))
        self.assertEqual([(entry["speaker"], entry["text"]) for entry in data["entries"]],
                         [("user", "Plan the quarter"), ("agent", "Reading the projects"), ("agent", "Here is the plan.")])
        self.assertEqual([entry["partial"] for entry in data["entries"]], [None, True, False])
        self.assertIsNone(data["older"])

    def test_a_closed_session_shows_its_history_and_says_it_is_offline(self):
        self.transcript([claude("user", "u1", "Plan the quarter")])
        self.runtime.status_view["open"] = False
        data = self.data(self.get(f"sessions/{SESSION}/chat"))
        self.assertEqual((data["state"], data["conversation_id"]), ("offline", CONVERSATION))
        self.assertEqual([entry["text"] for entry in data["entries"]], ["Plan the quarter"])

    def test_a_codex_session_reads_its_own_clients_transcript(self):
        conversation = "019ad0c1-2d3e-7f40-8a51-6b7c8d9e0f11"
        records = [{"type": "session_meta", "timestamp": "2026-12-08T10:00:00.000Z",
                    "payload": {"type": "session_meta", "id": conversation}},
                   {"type": "event_msg", "timestamp": "2026-12-08T10:00:00.000Z",
                    "payload": {"type": "user_message", "message": "Plan the quarter"}},
                   {"type": "response_item", "timestamp": "2026-12-08T10:00:01.000Z",
                    "payload": {"type": "message", "role": "assistant", "id": "m1", "phase": "final_answer",
                                "content": [{"type": "output_text", "text": "Here is the plan."}]}},
                   {"type": "event_msg", "timestamp": "2026-12-08T10:00:01.000Z", "payload": {"type": "task_complete"}}]
        path = self.folder / "rollout.jsonl"
        path.write_text("".join(json.dumps(record) + "\n" for record in records))
        self.host_record(path, client="codex", conversation=conversation)
        self.runtime.status_view.update(conversation_id=conversation)
        self.store.rows[SESSION].update(provider="codex")
        data = self.data(self.get(f"sessions/{SESSION}/chat"))
        self.assertEqual(data["provider"], "codex")
        self.assertEqual([(entry["speaker"], entry["text"], entry["partial"]) for entry in data["entries"]],
                         [("user", "Plan the quarter", None), ("agent", "Here is the plan.", False)])

    def test_a_session_whose_host_has_not_written_a_transcript_yet_is_empty(self):
        data = self.data(self.get(f"sessions/{SESSION}/chat"))
        self.assertEqual((data["entries"], data["older"]), ([], None))

    def test_history_reads_the_page_before_the_one_the_page_holds(self):
        records = []
        for index in range(4):
            records += [claude("user", f"u{index}", f"message {index}"),
                        claude("assistant", f"a{index}", f"reply {index}", stop="end_turn")]
        self.transcript(records)
        newest = self.data(self.get(f"sessions/{SESSION}/chat", params={"limit": "2"}))
        self.assertEqual([entry["text"] for entry in newest["entries"]], ["message 3", "reply 3"])
        older = self.data(self.get(f"sessions/{SESSION}/chat/history", params={"before": newest["older"], "limit": "2"}))
        self.assertEqual([entry["text"] for entry in older["entries"]], ["message 2", "reply 2"])
        self.assertIsNotNone(older["older"])
        self.assertEqual(self.get(f"sessions/{SESSION}/chat/history").json()["error"]["code"], "validation_error")
        self.assertEqual(self.get(f"sessions/{SESSION}/chat/history", params={"before": "x"}).json()["error"]["code"],
                         "validation_error")

    def test_a_message_opens_the_session_it_has_none_open_and_sends_it(self):
        self.runtime.status_view["open"] = False
        data = self.data(self.post(f"sessions/{SESSION}/chat/messages", {"text": "  Plan the quarter ", "idempotency_key": "key-000001"}))
        self.assertEqual(self.runtime.names()[:3], ["status", "open", "send"])
        name, (session_id, text, message_uuid), _ = [call for call in self.runtime.calls if call[0] == "send"][0]
        self.assertEqual((session_id, text), (SESSION, "  Plan the quarter "))
        self.assertEqual(data["message_uuid"], message_uuid)
        self.assertTrue(data["created"])
        self.assertTrue(data["working"])
        # The same key in the same session is the same message: a retried request names it again, and opens nothing.
        again = self.data(self.post(f"sessions/{SESSION}/chat/messages", {"text": "  Plan the quarter ", "idempotency_key": "key-000001"}))
        self.assertEqual(again["message_uuid"], message_uuid)
        self.assertFalse(again["created"])
        other = self.data(self.post(f"sessions/{SESSION}/chat/messages", {"text": "hi", "idempotency_key": "key-000002"}))
        self.assertNotEqual(other["message_uuid"], message_uuid)

    def test_a_message_is_refused_without_text_a_key_or_a_known_session(self):
        for body in ({}, {"text": "hi"}, {"idempotency_key": "key-000001"}, {"text": "  ", "idempotency_key": "key-000001"},
                     {"text": "hi", "idempotency_key": "short"}, {"text": "hi", "idempotency_key": "key-000001", "steer": True},
                     {"text": 3, "idempotency_key": "key-000001"}):
            with self.subTest(body=body):
                self.assertEqual(self.post(f"sessions/{SESSION}/chat/messages", body).status_code, 422, body)
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.post("sessions/zzz999/chat/messages", {"text": "hi", "idempotency_key": "key-000001"}).status_code, 404)

    def test_interrupt_stops_the_running_turn(self):
        self.runtime.status_view["turn_running"] = True
        data = self.data(self.post(f"sessions/{SESSION}/chat/interrupt"))
        self.assertEqual(self.runtime.names(), ["interrupt", "status"])
        self.assertEqual((data["stopped"], data["working"]), (True, False))

    # ----- the model and effort (the composer's model pill) ----------------------------------------------------------

    def test_the_options_view_names_the_sessions_own_client_and_the_defaults_a_session_starts_with(self):
        data = self.data(self.get(f"sessions/{SESSION}/chat/options"))
        self.assertEqual(data, {"client": "claude", "model": None, "effort": None,
                                "default_model": "opus", "default_effort": "medium", "applied": False})
        self.assertEqual(self.runtime.names(), ["option_defaults"])
        self.assertEqual(self.store.names(), ["get"])
        # The client is the row's own, fixed at creation: a Codex session is offered Codex's defaults.
        self.store.rows[SESSION].update(provider="codex", model="gpt-6-astra", effort="low")
        codex = self.data(self.get(f"sessions/{SESSION}/chat/options"))
        self.assertEqual(codex, {"client": "codex", "model": "gpt-6-astra", "effort": "low",
                                 "default_model": "gpt-6-luna", "default_effort": "high", "applied": False})
        # A conversation found on disk with no model of its own answers the model its transcript used last, by the same
        # rule the start uses: the role's default is not the model it runs on.
        self.store.rows["fnd234"] = self.found_row()
        self.runtime.option_defaults_view = ("haiku", "medium")
        found = self.data(self.get("sessions/fnd234/chat/options"))
        self.assertEqual((found["client"], found["model"], found["default_model"], found["default_effort"]),
                         ("claude", None, "haiku", "medium"))

    def test_a_set_model_and_effort_are_stored_and_handed_to_the_open_session(self):
        row = self.data(self.post(f"sessions/{SESSION}/chat/options", {"model": "sonnet", "effort": "high"}))
        self.assertEqual(self.store.calls, [("get", (SESSION,), {}),
                                           ("set_options", (SESSION, {"model": "sonnet", "effort": "high"}), {})])
        self.assertEqual((row["client"], row["model"], row["effort"]), ("claude", "sonnet", "high"))
        self.assertEqual((row["default_model"], row["default_effort"]), ("opus", "medium"))
        self.assertTrue(row["applied"])
        self.assertIn(("apply_options", (SESSION, "sonnet", "high"), {}), self.runtime.calls)

    def test_a_cleared_value_is_stored_and_applies_from_the_next_start(self):
        self.store.rows[SESSION].update(model="haiku", effort="low")
        row = self.data(self.post(f"sessions/{SESSION}/chat/options", {"model": None}))
        self.assertEqual((row["model"], row["effort"]), (None, "low"))
        self.assertFalse(row["applied"])
        self.assertEqual(self.store.calls[-1], ("set_options", (SESSION, {"model": None}), {}))
        self.assertIn(("apply_options", (SESSION, None, None), {}), self.runtime.calls)
        # An emptied box clears the stored effort too, as the agent chat's own route reads it.
        emptied = self.data(self.post(f"sessions/{SESSION}/chat/options", {"effort": "  "}))
        self.assertIsNone(emptied["effort"])

    def test_a_closed_session_keeps_the_choice_for_its_next_start(self):
        self.runtime.status_view["open"] = False
        row = self.data(self.post(f"sessions/{SESSION}/chat/options", {"effort": "max"}))
        self.assertEqual((row["effort"], row["applied"]), ("max", False))
        self.assertEqual(self.store.calls[-1], ("set_options", (SESSION, {"effort": "max"}), {}))
        # An empty body changes nothing and answers the view as it is.
        same = self.data(self.post(f"sessions/{SESSION}/chat/options", {}))
        self.assertEqual((same["model"], same["effort"], same["applied"]), (None, "max", False))
        self.assertEqual(self.store.names(), ["get", "set_options", "get"])

    def test_the_other_clients_model_is_refused_with_a_sentence_and_nothing_is_stored(self):
        refused = self.post(f"sessions/{SESSION}/chat/options", {"model": "gpt-6-luna"})
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (422, "validation_error"))
        self.assertEqual(refused.json()["error"]["message"], "gpt-6-luna is a Codex model, and Quarter plan uses Claude Code. "
                                                           "Choose a Claude Code model, or leave it on default.")
        self.assertEqual(self.runtime.names(), [])
        self.assertEqual([name for name in self.store.names() if name != "get"], [])
        # Every other invalid value is refused too, and a refused change writes nothing: not the client, which the
        # session fixed at creation, and not a value the client's own options refuse.
        for body in ({"client": "codex"}, {"model": 3}, {"model": "-opus"}, {"effort": "extreme"}, {"effort": "opus"}):
            with self.subTest(body=body):
                self.assertEqual(self.post(f"sessions/{SESSION}/chat/options", body).status_code, 422, body)
        self.assertEqual([name for name in self.store.names() if name != "get"], [])
        self.assertEqual(self.post("sessions/zzz999/chat/options", {"model": "sonnet"}).status_code, 404)
        self.assertEqual(self.get("sessions/zzz999/chat/options").status_code, 404)

    def test_models_asks_the_sessions_own_client_and_answers_its_list(self):
        from qorqut.managed_runtime import model_catalog
        catalog = {"client": "claude",
                   "models": [{"id": "opus", "label": "Opus", "description": "Deep", "efforts": ["low", "high"],
                               "default_effort": "high", "default": True, "older": False, "resolved": None}],
                   "current": {"model": "claude-test-1", "effort": "high", "efforts": {"claude-test-1": "high"}}}
        asked = []
        with mock.patch.object(model_catalog, "catalog", lambda client: asked.append(client) or catalog):
            data = self.data(self.get(f"sessions/{SESSION}/chat/models"))
        self.assertEqual(asked, ["claude"])
        self.assertEqual(data["client"], "claude")
        self.assertEqual([model["id"] for model in data["models"]], ["opus"])
        self.assertEqual(data["current"]["model"], "claude-test-1")
        # A conversation found on disk without a model of its own shows the model its transcript used last, so the pill
        # names the model the session goes on with.
        self.store.rows["fnd234"] = self.found_row()
        self.runtime.option_defaults_view = ("haiku", "medium")
        with mock.patch.object(model_catalog, "catalog", lambda client: catalog):
            found = self.data(self.get("sessions/fnd234/chat/models"))
        self.assertEqual(found["current"]["model"], "haiku")
        # A client that could not be asked has no list, and nothing is made up for it.
        with mock.patch.object(model_catalog, "catalog", lambda client: None):
            empty = self.data(self.get(f"sessions/{SESSION}/chat/models"))
        self.assertEqual(empty, {"client": "claude", "models": [], "current": dict(model_catalog.NO_CURRENT)})
        # A Codex session asks Codex, never the other client.
        self.store.rows[SESSION]["provider"] = "codex"
        with mock.patch.object(model_catalog, "catalog", lambda client: asked.append(client) or catalog):
            self.data(self.get(f"sessions/{SESSION}/chat/models"))
        self.assertEqual(asked[-1], "codex")

    def test_the_real_session_store_keeps_the_model_and_effort_on_the_row(self):
        from qorqut.expert_agents.store import SessionStore
        root = self.folder / "operations" / "expert-agents"
        store = SessionStore(root)
        session_id = store.create("business-planner", "claude")["id"]
        self.api.runtime.expert_agents = ExpertHttp(store=store, runtime=self.runtime, classes_root=root,
                                                    providers=lambda: PROVIDERS)
        data = self.data(self.get(f"sessions/{session_id}/chat/options"))
        self.assertEqual((data["client"], data["model"], data["effort"]), ("claude", None, None))
        stored = self.data(self.post(f"sessions/{session_id}/chat/options", {"model": "sonnet", "effort": "high"}))
        self.assertEqual((stored["model"], stored["effort"], stored["applied"]), ("sonnet", "high", True))
        self.assertEqual((store.get(session_id)["model"], store.get(session_id)["effort"]), ("sonnet", "high"))
        # The other client's model is refused and the row keeps what it had.
        self.assertEqual(self.post(f"sessions/{session_id}/chat/options", {"model": "gpt-6-luna"}).status_code, 422)
        self.assertEqual(store.get(session_id)["model"], "sonnet")
        # A cleared value is stored as no value.
        cleared = self.data(self.post(f"sessions/{session_id}/chat/options", {"model": None}))
        self.assertEqual((cleared["model"], cleared["effort"]), (None, "high"))
        self.assertIsNone(store.get(session_id)["model"])
        self.assertEqual(store.get(session_id)["effort"], "high")

    # ----- attachments -----------------------------------------------------------------------------------------------

    def attachment(self, name, data, key="upload-key-0001"):
        encoded = name.replace("%", "%25").replace("<", "%3C").replace(">", "%3E")
        return self.post(f"sessions/{SESSION}/chat/attachments", data,
                         headers={"Content-Type": "application/octet-stream", "X-File-Name": encoded,
                                  "Idempotency-Key": key})

    def test_an_attachment_is_saved_in_the_sessions_own_uploads_folder(self):
        answer = self.data(self.attachment("plan.md", b"# The plan\n"))
        saved = self.work_folder / "uploads" / "plan.md"
        self.assertEqual(saved.read_bytes(), b"# The plan\n")
        self.assertEqual(answer["path"], str(saved))
        self.assertEqual(answer["reference"], f"[plan.md](<{saved}>)")
        self.assertIn("/files/view?path=", answer["url"])
        self.assertEqual(answer["size"], 11)

    def test_an_upload_is_reused_for_the_same_bytes_and_refused_for_other_bytes(self):
        first = self.data(self.attachment("plan.md", b"# The plan\n"))
        again = self.data(self.attachment("plan.md", b"# The plan\n"))
        self.assertEqual((first["path"], again["path"]), (first["path"], first["path"]))
        conflict = self.attachment("plan.md", b"# Another plan\n")
        self.assertEqual((conflict.status_code, conflict.json()["error"]["code"]), (409, "idempotency_conflict"))

    def test_an_upload_needs_a_name_and_a_key_and_never_leaves_the_folder(self):
        for name, key in (("../escape.md", "upload-key-0001"), ("plan.md", None), ("", "upload-key-0001")):
            with self.subTest(name=name, key=key):
                encoded = name.replace("%", "%25").replace("/", "%2F")
                headers = {"Content-Type": "application/octet-stream", "X-File-Name": encoded}
                if key:
                    headers["Idempotency-Key"] = key
                response = self.client.post(f"{BASE}/sessions/{SESSION}/chat/attachments", content=b"x", headers=headers)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "validation_error"))
        self.assertFalse((self.work_folder / "uploads").exists())

    # ----- what is not a route ---------------------------------------------------------------------------------------

    def test_an_unknown_path_or_a_route_with_the_wrong_method_is_not_found(self):
        self.assertEqual(self.get("nonsense").status_code, 404)
        self.assertEqual(self.get("sessions/not-a-session/chat").status_code, 404)
        self.assertEqual(self.get(f"sessions/{SESSION}/chat/whatever").status_code, 404)
        self.assertEqual(self.get(f"sessions/{SESSION}").status_code, 404)
        self.assertEqual(self.post(f"sessions/{SESSION}/chat", {}).status_code, 404)
        self.assertEqual(self.store.calls, [])


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class EventStreamTest(unittest.TestCase):
    """The stream says that something changed, and nothing else: the page reads the state on the event."""

    def stream(self, surface, runtime, session_id=SESSION):
        async def run():
            state = {"disconnected": False}

            async def is_disconnected():
                return state["disconnected"]
            request = SimpleNamespace(headers={}, query_params={}, is_disconnected=is_disconnected)
            response = await surface._events(request, session_id)
            iterator = response.body_iterator

            async def change():
                await asyncio.sleep(0.05)
                runtime.status_view.update(open=False, turn_running=False)
            flipper = asyncio.ensure_future(change())
            try:
                return await asyncio.wait_for(iterator.__anext__(), 10)
            finally:
                state["disconnected"] = True
                await iterator.aclose()
                flipper.cancel()
        return asyncio.run(run())

    def surface(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        classes_root = Path(holder.name) / "operations" / "expert-agents"
        (classes_root / "work" / "business-planner" / SESSION).mkdir(parents=True)
        store = FakeStore(classes_root / "work" / "business-planner" / SESSION)
        runtime = FakeRuntime()
        return ExpertHttp(store=store, runtime=runtime, classes_root=classes_root, providers=lambda: PROVIDERS), runtime

    def test_the_stream_reports_the_change_and_keeps_reporting_nothing_else(self):
        surface, runtime = self.surface()
        with mock.patch.object(http, "POLL_SECONDS", 0.01):
            chunk = self.stream(surface, runtime).decode()
        lines = dict(line.split(": ", 1) for line in chunk.strip().splitlines())
        self.assertEqual(lines["event"], "changed")
        event = json.loads(lines["data"])
        self.assertEqual((event["kind"], event["state"]), ("changed", "offline"))
        self.assertEqual((event["session_state"], event["unread"]), ("working", True))

    def test_a_stream_of_a_session_that_is_not_there_ends(self):
        surface, runtime = self.surface()

        async def run():
            async def is_disconnected():
                return False
            request = SimpleNamespace(headers={}, query_params={}, is_disconnected=is_disconnected)
            response = await surface._events(request, "zzz999")
            iterator = response.body_iterator
            try:
                return await asyncio.wait_for(iterator.__anext__(), 10)
            finally:
                await iterator.aclose()
        with self.assertRaises(DomainError):
            asyncio.run(run())


if __name__ == "__main__":
    unittest.main()