"""The paced, incremental indexing step of the Trace (``docs/TRACE.md`` section 7).

``TraceIndexer.step()`` runs on the native Chat backend's pass, beside the capture ``Indexer`` (``native_chat/service.py``).
One step does, in this order and within one budget (records, bytes, seconds):

1. **The transcript slice.** It indexes what is new in the archived transcripts of every agent, Claude Code and Codex, current
   and earlier conversations.

   * The work list is the ``native_captures`` table (one row per captured conversation, with its committed receipt). A
     conversation is due when its committed length differs from the length the Trace last examined; an idle step reads one
     table and touches no transcript.
   * A transcript is read by byte offset from where its last slice ended, through the Archive (``iter_records`` bounded by the
     committed receipt), so only complete, committed records are indexed. An unterminated last line waits for the next step.
   * The first build of a large installation therefore proceeds in slices over many steps; the newest conversations come first.
     Each slice parses outside the Trace's write lock and commits its events and position in one short transaction.
   * A failure is isolated per transcript (and per record): the rest is indexed, and the failing transcript is tried again
     after a growing pause.
   * Once per Claude conversation, before its first slice, the files of its native ``tool-results/`` folder are copied into the
     conversation's archive folder when that native folder still exists (``captures.archive_tool_results``; the capture does it
     for what a conversation writes from now on). A conversation that was indexed before the copy is read again from byte 0, so
     its calls marked ``result_persisted_missing`` find their files. The copy is recorded in ``index_state``
     (``tool-results:<provider>/<conversation>``).
2. **The records producer** (``records.index_records``): the operations database's own rows, within the time that is left (at
   least one source per run) and at most every ``RECORDS_EVERY`` seconds while nothing is waiting; a cycle cut short by its
   budget goes on at the next step.
3. **The re-join pass.** An owner message, nudge, recovery or update notice of the last 48 hours whose ``native_inputs`` row was
   not yet written when its record was indexed is read again, so that it gets its time and ids. At most ``REJOIN_LIMIT`` events
   every ``REJOIN_EVERY`` seconds; an input that never gets a row (one typed in a terminal) is looked for again at growing
   intervals.

It only reads the operations database (``native_captures``, ``native_inputs``, ``native_sessions``, ``native_replies``,
``compactions``, ``inbox_nudge_attempts``, ``agent_profiles`` and what the records producer reads) through
``runtime.database.read()`` and never writes it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import sqlite3
import time

from qorqut.native_archive import CaptureError, TranscriptArchive
from qorqut.native_archive._types import encode_component
from qorqut.native_chat import captures
from qorqut_operations.storage.database import labelled

from . import records as records_producer, store, transcripts

LOG = logging.getLogger(__name__)

# One step: at most this much work, then the rest waits for the next step.
MAX_RECORDS = 6_000
MAX_BYTES = 8 * 1024 * 1024
MAX_SECONDS = 0.5
FAILURE_PAUSE = (30.0, 120.0, 600.0, 1800.0)   # seconds before a failing transcript is tried again
NAMES_REFRESH_SECONDS = 60.0
RECORDS_EVERY = 60.0                # seconds between two cycles of the records producer while nothing is waiting (a cycle costs 0.6 to 0.8 s)
RECORDS_MIN_SECONDS = 0.1           # the time a due records cycle gets even when the transcript slice used the whole budget
REJOIN_HOURS = 48
REJOIN_EVERY = 60.0                 # seconds between two re-join passes
REJOIN_LIMIT = 200                  # events one re-join pass reads again
REJOIN_PAUSE = (60.0, 600.0, 3600.0, 6 * 3600.0)   # seconds before an input that still has no row is looked for again
REJOIN_KINDS = ("owner_message", "nudge", "bootstrap_recovery", "system_notice")
TOOL_RESULTS = "tool-results"


@dataclass
class StepResult:
    transcripts: int = 0       # transcripts a slice was indexed for
    records: int = 0           # archive records read
    bytes: int = 0             # archive bytes read
    events: int = 0            # events written by the transcript slice
    more: bool = False         # work remains (the caller should step again soon)
    errors: int = 0            # transcripts that failed in this step
    record_errors: int = 0     # records that could not be turned into events
    skipped: dict = field(default_factory=dict)
    backfilled: int = 0        # tool-result files copied into archive folders
    rejoined: int = 0          # events completed by the re-join pass
    db_events: int = 0         # events written by the records producer
    db_errors: dict = field(default_factory=dict)   # records sources that failed, with the reason


class TraceIndexer:
    """``records`` is the records producer's driver (``records.index_records``); ``None`` leaves the records out (a test of the
    transcript side alone). ``clock`` is the monotonic clock of the budgets and pauses, ``now`` the wall time (UTC, the store's
    time form) that "the last 48 hours" and "a young conversation" are measured against."""

    def __init__(self, runtime, *, archive_factory=None, clock=time.monotonic, records=records_producer.index_records,
                 now=store.now_ts):
        self.runtime = runtime
        self._now = now
        self._archive_factory = archive_factory
        self._clock = clock
        self._records = records
        self._conn = None
        self._file = None
        self._seen: dict[str, int] | None = None     # position source -> committed length examined
        self._backfilled: set[str] = set()           # conversations whose tool-results files were looked for
        self._failures: dict[str, tuple[int, float]] = {}
        self._names: dict[str, str] = {}
        self._names_at = -1e9
        self._records_at = 0.0
        self._records_more = False
        self._rejoin_at = 0.0
        self._rejoin_tries: dict[str, tuple[int, float]] = {}

    # ----- store -----------------------------------------------------------------------------------------------------

    @property
    def instance_root(self) -> Path:
        return Path(self.runtime.paths.instance_root)

    def connection(self):
        """The Trace's writer connection. A deleted or replaced file is created and indexed again from the start."""
        path = store.trace_path(self.instance_root)
        try:
            info = os.stat(path)
            identity = (info.st_dev, info.st_ino)
        except OSError:
            identity = None
        if self._conn is not None and identity is not None and identity == self._file:
            return self._conn
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
        self._conn = store.open_trace(self.instance_root)
        info = os.stat(path)
        self._file = (info.st_dev, info.st_ino)
        self._seen = None
        self._backfilled = set()
        self._failures.clear()
        self._records_at, self._records_more = 0.0, False
        self._rejoin_at, self._rejoin_tries = 0.0, {}
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _positions(self, conn) -> dict[str, int]:
        if self._seen is None:
            seen = {}
            for source, position in conn.execute("SELECT source, position FROM index_state WHERE producer=?",
                                                 (store.PRODUCER_TRANSCRIPT,)):
                if source.startswith(TOOL_RESULTS + ":"):
                    self._backfilled.add(source[len(TOOL_RESULTS) + 1:])
                    continue
                state = transcripts.State.loads(position)
                if state is not None:
                    seen[source] = state.seen
            self._seen = seen
        return self._seen

    # ----- the operations database (read only) ---------------------------------------------------------------------------

    def _captures(self) -> list:
        with labelled(self.runtime.database, 'trace.indexer.captures'), self.runtime.database.read() as uow:
            return [tuple(row) for row in uow.connection.execute(
                "SELECT agent_id, provider, conversation_id, receipt_id, captured_length FROM native_captures "
                "WHERE receipt_id IS NOT NULL AND captured_length > 0 ORDER BY updated_at DESC, conversation_id")]

    def _directory(self) -> dict[str, str]:
        """Lower-case agent name -> agent id, for agent messages that name their recipient only by name."""
        now = self._clock()
        if now - self._names_at > NAMES_REFRESH_SECONDS:
            try:
                with labelled(self.runtime.database, 'trace.indexer.directory'), self.runtime.database.read() as uow:
                    self._names = {str(name).lower(): agent for agent, name in uow.connection.execute(
                        "SELECT agent_id, name FROM agent_profiles") if name}
            except Exception:
                LOG.debug("Trace agent names unavailable", exc_info=True)
            self._names_at = now
        return self._names

    def _native_path(self, agent_id: str, conversation: str) -> str | None:
        """The native transcript path the app last bound this conversation to (its ``tool-results/`` folder lies beside it)."""
        try:
            with labelled(self.runtime.database, 'trace.indexer.native_path'), self.runtime.database.read() as uow:
                row = uow.connection.execute(
                    "SELECT transcript_path FROM native_sessions WHERE agent_id=? AND conversation_id=? "
                    "AND transcript_path IS NOT NULL ORDER BY observed_at DESC LIMIT 1", (agent_id, conversation)).fetchone()
        except sqlite3.Error:
            return None
        return row[0] if row else None

    def archive(self, agent_id: str) -> TranscriptArchive:
        root = str(self.runtime.paths.agent_transcripts(agent_id))
        return self._archive_factory(root) if self._archive_factory else TranscriptArchive(root)

    # ----- one step ------------------------------------------------------------------------------------------------------

    def step(self, *, max_records: int = MAX_RECORDS, max_bytes: int = MAX_BYTES, max_seconds: float = MAX_SECONDS) -> StepResult:
        result = StepResult()
        conn = self.connection()
        seen = self._positions(conn)
        captures_now = self._captures()
        due = []
        for capture in captures_now:
            source = f"archive:{capture[1]}/{capture[2]}"
            if seen.get(source) != capture[4] or (capture[1] == "claude" and f"{capture[1]}/{capture[2]}" not in self._backfilled):
                due.append((capture, source))
        started = self._clock()
        now = started
        for capture, source in due:
            if result.records >= max_records or result.bytes >= max_bytes or now - started >= max_seconds:
                result.more = True
                break
            failure = self._failures.get(source)
            if failure and failure[1] > now:
                continue
            try:
                more = self._index_one(conn, capture, source, result, max_records - result.records,
                                       max_bytes - result.bytes, max_seconds - (now - started))
            except Exception as error:   # one bad transcript never stops the rest
                result.errors += 1
                self._failed(source, error)
                more = False
            result.more = result.more or more
            now = self._clock()
        self._run_records(conn, result, max_seconds - (now - started))
        self._rejoin(conn, captures_now, result)
        return result

    def _failed(self, source, error) -> None:
        count = self._failures.get(source, (0, 0.0))[0] + 1
        self._failures[source] = (count, self._clock() + FAILURE_PAUSE[min(count, len(FAILURE_PAUSE)) - 1])
        code = getattr(error, "code", type(error).__name__)
        LOG.warning("Trace indexing of %s failed (%s)", source, code, exc_info=not isinstance(error, CaptureError))

    def _fetcher(self, archive, receipt):
        def fetch(offset, size):
            with archive.iter_records(receipt, offset=offset, end=offset + size) as found:
                for record in found:
                    return record.value if record.kind == "json" else None
            return None
        return fetch

    def _index_one(self, conn, capture, source, result, records_left, bytes_left, seconds_left) -> bool:
        """One slice of one transcript. Returns whether records remain in it."""
        agent_id, provider, conversation, receipt_id, length = capture
        archive = self.archive(agent_id)
        receipt = archive.load_receipt(receipt_id)
        folder = Path(archive.archive_root) / provider / encode_component(conversation)
        stored = store.get_position(conn, store.PRODUCER_TRANSCRIPT, source)
        state = transcripts.State.loads(stored)
        key = f"{provider}/{conversation}"
        copied = None
        if provider == "claude" and key not in self._backfilled:
            path = self._native_path(agent_id, conversation)
            copied = captures.archive_tool_results(archive.archive_root, {
                "provider": provider, "conversation_id": conversation, "transcript_path": path}) if path else 0
            result.backfilled += copied
        if state is None or state.off > receipt.record_boundary or (copied and state.off):
            # No state, a state of an older version, a shorter transcript, or tool results that were not there when it was
            # indexed: start over from byte 0.
            store.delete_conversation(conn, store.PRODUCER_TRANSCRIPT, conversation)
            state = transcripts.State()

        def persisted(name, limit):
            return _read_file(folder / TOOL_RESULTS / name, limit)

        joins = transcripts.Joins(self._read_connection(), agent_id, provider, conversation, directory=self._directory())
        parser = transcripts.new_parser(provider, agent_id, conversation, joins, state, fetch=self._fetcher(archive, receipt),
                                        persisted=persisted, now=self._now())
        consumed, count, size, deadline = state.off, 0, 0, self._clock() + max(seconds_left, 0.05)
        if state.off < receipt.record_boundary:
            with archive.iter_records(receipt, offset=state.off) as records:
                for record in records:
                    if record.kind == "partial" or record.end > receipt.record_boundary:
                        break
                    try:
                        parser.feed(record)
                    except Exception as error:   # one odd record never stops its transcript
                        result.record_errors += 1
                        parser.fail(type(error).__name__)
                        LOG.debug("Trace skipped a record of %s: %s", source, error, exc_info=True)
                    consumed = record.end
                    count += 1
                    size += record.length
                    if count >= records_left or size >= bytes_left or (count % 20 == 0 and self._clock() >= deadline):
                        break
        done = consumed >= receipt.record_boundary
        pending = parser.finish()
        examined = receipt.length if done else state.seen
        saved = parser.state_after(consumed, examined)
        saved.pending = pending
        with store.transaction(conn):
            written = store.upsert(conn, parser.rows, commit=False)
            store.set_position(conn, store.PRODUCER_TRANSCRIPT, source, saved.dumps(), commit=False)
            if copied is not None:
                store.set_position(conn, store.PRODUCER_TRANSCRIPT, f"{TOOL_RESULTS}:{key}",
                                   json.dumps({"copied": copied, "at": self._now()}), commit=False)
        if copied is not None:
            self._backfilled.add(key)
        self._seen[source] = examined
        self._failures.pop(source, None)
        result.transcripts += 1
        result.records += count
        result.bytes += size
        result.events += written
        for label, number in parser.stats.items():
            if label.startswith(("skipped:", "unjoined:", "error:", "persisted")):
                result.skipped[label] = result.skipped.get(label, 0) + number
        return not done

    def _read_connection(self):
        """A connection that reads the operations tables (inside the read unit the caller of ``step`` is already in)."""
        return _Reader(self.runtime)

    # ----- the records producer --------------------------------------------------------------------------------------------

    def _run_records(self, conn, result, seconds_left) -> None:
        """One run of the records producer, after the transcript slice, with the time that is left (at least
        ``RECORDS_MIN_SECONDS``, which gives every run at least one source)."""
        now = self._clock()
        if self._records is None or (now < self._records_at and not self._records_more):
            return
        try:
            ran = self._records(self.runtime.database, conn, budget_seconds=max(seconds_left, RECORDS_MIN_SECONDS))
        except Exception:
            LOG.warning("The Trace records producer failed", exc_info=True)
            self._records_at, self._records_more = now + RECORDS_EVERY, False
            return
        result.db_events += ran.written
        result.db_errors.update(ran.errors)
        self._records_more = bool(ran.more)
        self._records_at = self._clock() + (0.0 if ran.more else RECORDS_EVERY)
        result.more = result.more or self._records_more

    # ----- the re-join pass ----------------------------------------------------------------------------------------------

    def _rejoin(self, conn, captures_now, result) -> None:
        """Read again the recent inputs that had no ``native_inputs`` row when they were indexed (see the module docstring)."""
        now = self._clock()
        if now < self._rejoin_at:
            return
        self._rejoin_at = now + REJOIN_EVERY
        wall = datetime.strptime(self._now(), "%Y-%m-%dT%H:%M:%S.%fZ")
        cutoff = (wall - timedelta(hours=REJOIN_HOURS)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        marks = ",".join("?" * len(REJOIN_KINDS))
        rows = conn.execute(
            f"SELECT id, source, turn_id, kind, refs_json FROM events WHERE producer=? AND kind IN ({marks}) AND ts>=? "
            "AND source LIKE 'archive:claude/%' AND refs_json NOT LIKE '%\"native_input_id\"%' ORDER BY ts DESC LIMIT 2000",
            (store.PRODUCER_TRANSCRIPT, *REJOIN_KINDS, cutoff)).fetchall()
        todo: dict[str, dict[int, tuple]] = {}
        taken = 0
        for ident, source, turn, kind, refs_json in rows:
            if taken >= REJOIN_LIMIT:
                break
            if kind == "system_notice" and '"notice": "update"' not in refs_json:
                continue                      # only the update notice goes through native_inputs
            tries = self._rejoin_tries.get(ident)
            if tries and tries[1] > now:
                continue
            try:
                _, _, conversation, offset, length = store.parse_source(source)
            except ValueError:
                continue
            todo.setdefault(conversation, {})[offset] = (ident, turn, length)
            taken += 1
        if not todo:
            return
        by_conversation = {capture[2]: capture for capture in captures_now if capture[1] == "claude"}
        fixed = []
        for conversation, offsets in todo.items():
            capture = by_conversation.get(conversation)
            if capture is None:
                continue
            try:
                fixed.extend(self._rejoin_conversation(capture, offsets, now))
            except Exception:
                LOG.debug("Trace re-join of %s failed", conversation, exc_info=True)
        if fixed:
            with store.transaction(conn):
                store.upsert(conn, fixed, commit=False)
            result.rejoined += len(fixed)

    def _rejoin_conversation(self, capture, offsets, now) -> list:
        agent_id, provider, conversation, receipt_id, _ = capture
        archive = self.archive(agent_id)
        receipt = archive.load_receipt(receipt_id)
        joins = transcripts.Joins(self._read_connection(), agent_id, provider, conversation, directory=self._directory())
        parser = transcripts.new_parser(provider, agent_id, conversation, joins, transcripts.State(),
                                        fetch=self._fetcher(archive, receipt), now=self._now())
        for offset in sorted(offsets):
            ident, turn, length = offsets[offset]
            with archive.iter_records(receipt, offset=offset, end=offset + length) as found:
                for record in found:
                    if record.kind == "json" and record.end == offset + length:
                        parser.feed(record)
        by_id = {ident: (turn, offset) for offset, (ident, turn, _) in offsets.items()}
        keep, joined = [], set()
        for row in parser.rows:
            ident = store.event_id(row["source"], row["kind"], row.get("sub", ""))
            if ident in by_id and "native_input_id" in row["refs"]:
                row["turn_id"] = by_id[ident][0]    # a record read on its own cannot know the turn of a mid-turn arrival
                keep.append(row)
                joined.add(ident)
        for ident in by_id:
            if ident not in joined:
                count = self._rejoin_tries.get(ident, (0, 0.0))[0] + 1
                self._rejoin_tries[ident] = (count, now + REJOIN_PAUSE[min(count, len(REJOIN_PAUSE)) - 1])
            else:
                self._rejoin_tries.pop(ident, None)
        return keep


class _Reader:
    """The operations database as the joins use it: each query is its own short read unit."""

    def __init__(self, runtime):
        self.runtime = runtime

    def execute(self, sql, params=()):
        with labelled(self.runtime.database, 'trace.indexer.execute'), self.runtime.database.read() as uow:
            return _Rows(uow.connection.execute(sql, params).fetchall())


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


def _read_file(path: Path, limit: int) -> str | None:
    """The first ``limit`` characters of a regular file (never through a symlink), or ``None``."""
    handle = store._open_plain(path)
    if handle is None:
        return None
    with handle:
        try:
            data = handle.read(limit * 4)
        except OSError:
            return None
    return data.decode("utf-8", "replace")[:limit]


__all__ = ["StepResult", "TraceIndexer"]
