"""A version bump too many costs one extra read; a missing one serves stale data."""

from collections import deque
from contextlib import closing
import itertools
import json
import logging
import queue
import threading

from qorqut_operations.contracts import new_id
from qorqut_operations.storage.assembly import TABLE_NAME

LOGGER = logging.getLogger(__name__)

RING_SIZE = 1000
HEARTBEAT_SECONDS = 15
EXTERNAL_WRITER_POLL_SECONDS = 1
GLOBAL_SCOPE = "global"
ANY_SCOPE = object()  # every scope known for a kind

KIND_BY_TABLE = {
    "tasks": "tasks",
    "signoffs": "signoffs", "signoff_attention": "signoffs", "signoff_notes": "signoffs",
    "documents": "documents", "context_entities": "documents",
    "action_logs": "action_logs", "action_projects": "action_logs",
    "agent_profiles": "agents", "principals": "agents", "project_person_details": "agents",
    "data_tables": "tables", "data_rows": "tables",
    "timeline_entries": "timeline", "timeline_questions": "timeline",
    "crm_entries": "tables", "crm_activity_events": "tasks",
}
ITEM_RECORD_TABLES = frozenset({"thread_messages", "thread_follows", "item_tags"})
ITEM_KIND_BY_TYPE = {"task": "tasks", "action": "action_logs", "table": "tables"}
RELATIONSHIP_ENDPOINT_KIND = {"task": "tasks", "signoff": "signoffs", "material": "documents",
                              "topic": "documents", "person": "documents", "agent": "agents"}
# For tables without a capture trigger; the first match counts.
COARSE_KIND_BY_OPERATION_PREFIX = (
    (("routine", "job", "schedules_script", "schedules_run_now", "schedule_engine"), "jobs_routines"),
    (("learning",), "learnings"),
    (("signoffs_notification",), "signoffs"),
    (("settings_set",), "owner_settings"),
)
CONTEXT_QUEUE_KIND = "context_queue"
CONTEXT_QUEUE_OPERATION_PREFIXES = ("context_", "actions_", "notes_upload", "journal_upload_to_filer", "job", "learning", "signoff")
ATTENTION_KIND = "attention"
# Kinds never raised at a project's scope, and kinds with some sources that carry no project.
GLOBAL_ONLY_KINDS = frozenset({"jobs_routines", "learnings", "owner_settings", CONTEXT_QUEUE_KIND})
ALSO_GLOBAL_KINDS = frozenset({"signoffs", "tasks", "agents", "action_logs", "timeline"})
# A Signoff may have dependants in any project.
_SIGNOFF_TABLES = frozenset({"signoffs", "signoff_source_links", "signoff_report_tasks", "signoff_about_tasks"})


def _kinds_for_row(table, data):
    if table == "relationships":
        kinds = {RELATIONSHIP_ENDPOINT_KIND.get(data.get(end)) for end in ("from_type", "to_type")}
    elif table in ITEM_RECORD_TABLES:
        kinds = {ITEM_KIND_BY_TYPE.get(data.get("item_type"))}
    else:
        kinds = {KIND_BY_TABLE.get(table)}
    return kinds - {None}


def _coarse_kinds_for_operation(operation):
    if not operation:
        return set()
    kinds = [kind for prefixes, kind in COARSE_KIND_BY_OPERATION_PREFIX if operation.startswith(prefixes)][:1]
    if operation.startswith(CONTEXT_QUEUE_OPERATION_PREFIXES):
        kinds.append(CONTEXT_QUEUE_KIND)
    return set(kinds)


class Subscriber:
    __slots__ = ("queue", "dropped", "wake")

    def __init__(self, wake):
        self.queue, self.dropped, self.wake = queue.Queue(maxsize=256), False, wake

    def offer(self, event):
        try:
            self.queue.put_nowait(event)
        except queue.Full:
            self.dropped = True
        if self.wake is not None:
            self.wake()


class ChangeFeed:
    def __init__(self):
        self._lock = threading.Lock()
        self._seq = itertools.count(1)
        self._ring = deque(maxlen=RING_SIZE)
        self._left_ring = 0  # the newest sequence the ring no longer holds
        self._versions = {}  # (kind, scope) -> seq
        self._watched = {}  # table -> the kinds it raises
        self._watched_names = frozenset()
        self._global_kinds = set(GLOBAL_ONLY_KINDS)
        self._table_versions = {}
        self._wildcard_seq = self._last_seq = 0
        self._commits = self._writes = 0  # commits, and those that changed a row
        self._subscribers = set()
        self._listeners, self._commit_listeners, self._wildcard_listeners = [], [], []
        self.publish_failures = 0
        self._ticker_stop = self._ticker_thread = None
        self.nonce = new_id()  # for ETags: the versions start again with each process

    @staticmethod
    def capture(connection):
        """Runs inside the caller's transaction, before ``finalize_events`` deletes the rows, so it never raises."""
        try:
            captured = []
            for row in connection.execute(
                    "SELECT source_type, before_json, after_json FROM inbox_changes ORDER BY id").fetchall():
                after, before = (json.loads(value) if isinstance(value, str) else value
                                 for value in (row["after_json"], row["before_json"]))
                data = after or before or {}
                captured.append({"table": row["source_type"],
                                 "scope": data.get("project_id", data.get("review_project_id")) or GLOBAL_SCOPE,
                                 "kinds": _kinds_for_row(row["source_type"], data)})
            return captured
        except Exception:
            LOGGER.exception("change_feed_capture_failed")
            return []

    def _failed(self, *log):
        with self._lock:
            self.publish_failures += 1
        LOGGER.exception(*log)

    def _call(self, listeners, failure):
        for listener in listeners:
            try:
                listener()
            except Exception:
                self._failed(failure)

    def publish_commit(self, *, captured, operation, project_id, wrote=True, touched_tables=()):
        """Call it after every writable commit, also one with nothing to publish: the ticker compares the count."""
        with self._lock:
            self._commits += 1
            if wrote:
                self._writes += 1
            listeners = list(self._commit_listeners) if wrote else ()
        self._call(listeners, "commit_listener_failed")
        try:
            self._publish(captured, operation, project_id, wrote, frozenset(touched_tables))
        except Exception:
            self._failed("change_feed_publish_failed operation=%s", operation)

    def _publish(self, captured, operation, project_id, wrote, touched):
        tables = {row["table"] for row in captured}
        raised = {(kind, row["scope"]) for row in captured for kind in row["kinds"]}
        coarse = _coarse_kinds_for_operation(operation) if wrote else set()
        shared = coarse | {"tasks", "signoffs"} if tables & _SIGNOFF_TABLES else coarse
        if not (tables or coarse or touched):
            return
        with self._lock:
            seq = self._last_seq = next(self._seq)
            self._table_versions.update(dict.fromkeys(touched, seq))
            watched = {kind for name in touched for kind in self._watched.get(name, ())}
            if not (tables or coarse or watched):
                return
            raised.update((kind, GLOBAL_SCOPE) for kind in shared | watched)
            self._versions.update(dict.fromkeys(raised, seq))
            scopes = {kind: sorted(scope for known, scope in raised if known == kind) for kind in sorted({kind for kind, _ in raised})}
            event, subscribers = self._record(seq, sorted(tables), list(scopes), project_id, operation, scopes=scopes)
            listeners = list(self._listeners)
        for subscriber in subscribers:
            subscriber.offer(event)
        for listener in listeners:
            listener(event)

    def _record(self, seq, tables, kinds, project_id, operation, **more):
        """With the lock held, so that a new subscriber finds an event either in the ring or in its queue. ``project_id`` is that of the
        transaction, which most operations leave open; ``scopes`` names for each kind the projects, or ``global``, of what changed."""
        event = {"seq": seq, "tables": tables, "kinds": kinds, "project_id": project_id, "operation": operation, **more}
        if len(self._ring) == self._ring.maxlen:
            self._left_ring = self._ring[0]["seq"]
        self._ring.append(event)
        return event, list(self._subscribers)

    def publish_wildcard(self):
        """Another process wrote the database."""
        with self._lock:
            seq = self._wildcard_seq = self._last_seq = next(self._seq)
            self._versions = dict.fromkeys(self._versions, seq)
            event, subscribers = self._record(seq, ["*"], ["*"], None, "external_write")
            listeners = list(self._wildcard_listeners)
        for subscriber in subscribers:
            subscriber.offer(event)
        self._call(listeners, "wildcard_listener_failed")

    def version(self, kind, scope):
        return self.versions((kind,), scope)[kind]

    def versions(self, kinds, scope):
        with self._lock:
            return {kind: self._versions.get((kind, scope or GLOBAL_SCOPE), 0) for kind in kinds}

    def database_version(self):
        """Read it, like ``tables_version``, before the data it versions."""
        with self._lock:
            return self._writes, self._wildcard_seq

    def watch_tables(self, names, kind=None):
        """``kind`` is raised with these tables at GLOBAL_SCOPE; repeated calls add up."""
        names = frozenset(names)
        if not all(isinstance(name, str) and TABLE_NAME.fullmatch(name) for name in names):
            raise ValueError("A watched table is a plain table name")
        kinds = {kind} if kind else set()
        with self._lock:
            for name in names:
                self._watched.setdefault(name, set()).update(kinds)
            self._global_kinds |= kinds
            if not names <= self._watched_names:
                self._watched_names |= names

    def watched_tables(self):
        """A new object only when a table was added: connections compare it by identity."""
        return self._watched_names

    def tables_version(self, names):
        """An unwatched name makes it move with every write."""
        names = sorted(set(names))
        with self._lock:
            watched = all(name in self._watched for name in names)
            return (self._wildcard_seq, 0 if watched else self._writes, *(self._table_versions.get(name, 0) for name in names))

    def position(self):
        """The latest published sequence, for ``unchanged_since``."""
        return self._last_seq

    def mark(self):
        """The position as a page gets it: read before what the page reads, ``resume`` goes on from there."""
        return {"seq": self._last_seq, "nonce": self.nonce}

    def unchanged_since(self, names, position):
        """Whether nothing published after ``position`` wrote one of these tables; an unwatched name says no."""
        with self._lock:
            return self._wildcard_seq <= position and all(
                name in self._watched and self._table_versions.get(name, 0) <= position for name in names)

    def route_versions(self, kinds, scope):
        with self._lock:
            if scope is ANY_SCOPE:
                return {(kind, "any"): max([self._wildcard_seq, *(seq for (known, _), seq in self._versions.items() if known == kind)])
                        for kind in kinds}
            versions, scope = {}, scope or GLOBAL_SCOPE
            for kind in kinds:
                scopes = (GLOBAL_SCOPE,) if kind in self._global_kinds else (
                    dict.fromkeys((scope, GLOBAL_SCOPE)) if kind in ALSO_GLOBAL_KINDS else (scope,))
                for one in scopes:
                    versions[kind, one] = max(self._versions.get((kind, one), 0), self._wildcard_seq)
            return versions

    def _add(self, listeners, listener):
        with self._lock:
            if listener not in listeners:
                listeners.append(listener)

    def add_commit_listener(self, listener):
        """``listener()`` may only schedule work, like every listener."""
        self._add(self._commit_listeners, listener)

    def add_wildcard_listener(self, listener):
        self._add(self._wildcard_listeners, listener)

    def add_listener(self, listener):
        """``listener(event)`` runs on the committing thread and must not call back into the feed."""
        self._add(self._listeners, listener)

    def remove_listener(self, listener):
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def subscribe(self, wake=None):
        """``wake()`` is called after each event, on the committing thread."""
        subscriber = Subscriber(wake)
        with self._lock:
            self._subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber):
        with self._lock:
            self._subscribers.discard(subscriber)

    def replay_since(self, last_event_id):
        """None when later events have left the ring and the client must read everything again."""
        with self._lock:
            ring = list(self._ring)
        if last_event_id is None:
            return []
        if last_event_id < ring[0]["seq"] - 1 if ring else last_event_id != 0:
            return None
        return [event for event in ring if event["seq"] > last_event_id]

    def resume(self, nonce, position):
        """The events after a ``position`` that this process gave out with its ``nonce``; None like ``replay_since``. Unlike an event's
        id, a position may be that of a commit without an event."""
        with self._lock:
            if nonce != self.nonce or position < self._left_ring:
                return None
            return [event for event in self._ring if event["seq"] > position]

    def start_external_writer_ticker(self, connect):
        """``connect()`` opens a connection for this thread alone."""
        if self._ticker_thread is not None and self._ticker_thread.is_alive():
            return
        stop = self._ticker_stop = threading.Event()

        def run():
            with closing(connect()) as connection:
                def data_version():
                    return connection.execute("PRAGMA data_version").fetchone()[0]

                seen, commits = data_version(), self._commits
                while not stop.wait(EXTERNAL_WRITER_POLL_SECONDS):
                    try:
                        current = data_version()
                    except Exception:
                        LOGGER.exception("change_feed_ticker_read_failed")
                        continue
                    if current != seen:
                        seen = current
                        if self._commits == commits:
                            self.publish_wildcard()
                        commits = self._commits

        self._ticker_thread = threading.Thread(target=run, name="change-feed-external-writer", daemon=True)
        self._ticker_thread.start()

    def stop(self):
        if self._ticker_stop is not None:
            self._ticker_stop.set()
        if self._ticker_thread is not None:
            self._ticker_thread.join(timeout=5)
            if self._ticker_thread.is_alive():
                raise TimeoutError("Change feed external-writer ticker is still draining")
            self._ticker_thread = None
