from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

from qorqut.native_archive import CaptureError, TranscriptArchive
from qorqut.native_archive._types import encode_component
from qorqut.native_chat import captures
from qorqut_operations.storage.database import labelled

from . import records as records_producer, store, transcripts

LOG = logging.getLogger(__name__)

# What one step may read of transcripts; the rest waits for the next step.
MAX_RECORDS = 6_000
MAX_BYTES = 8 * 1024 * 1024
MAX_SECONDS = 0.5
# Seconds, of the monotonic clock.
FAILURE_PAUSE = (30.0, 120.0, 600.0, 1800.0)
NAMES_EVERY = 60.0
RECORDS_EVERY = 60.0
RECORDS_MIN_SECONDS = 0.1  # what a due records cycle gets even when the transcripts used the whole budget
REJOIN_EVERY = 60.0
REJOIN_PAUSE = (60.0, 600.0, 3600.0, 6 * 3600.0)
REJOIN_LIMIT = 200  # events of one pass
REJOIN_WITHIN = timedelta(hours=48)
TOOL_RESULTS = "tool-results"
PRODUCER = store.PRODUCER_TRANSCRIPT


@dataclass
class StepResult:
    transcripts: int = 0
    records: int = 0
    bytes: int = 0
    events: int = 0          # of the transcripts; those of the records producer are db_events
    more: bool = False       # work remains: step again soon
    errors: int = 0          # transcripts that failed
    record_errors: int = 0   # records no event could be made of
    skipped: dict = field(default_factory=dict)
    backfilled: int = 0      # tool-results files copied into archives
    rejoined: int = 0
    db_events: int = 0
    db_errors: dict = field(default_factory=dict)


def _identity(path):
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _later(tries: dict, key, pauses, now) -> None:
    """Counts one more failed try of ``key`` and sets when it may be tried again: key -> (count, time)."""
    count = tries.get(key, (0,))[0] + 1
    tries[key] = count, now + pauses[min(count, len(pauses)) - 1]


class TraceIndexer:
    """``records=None`` leaves the records producer out. ``clock`` is monotonic; ``now`` gives the wall time as the store does."""

    def __init__(self, runtime, *, archive_factory=None, clock=time.monotonic, records=records_producer.index_records,
                 now=store.now_ts):
        self.runtime, self._archive_factory, self._clock, self._records, self._now = runtime, archive_factory, clock, records, now
        self._conn = self._file = None
        self._names, self._names_at = {}, float("-inf")
        self._start_over()

    def _start_over(self) -> None:
        self._seen: dict[str, int] | None = None    # position source -> capture length examined
        self._backfilled: set[str] = set()          # conversations whose tool-results were looked for
        self._failures, self._rejoin_tries = {}, {}
        self._records_at, self._records_more, self._rejoin_at = 0.0, False, 0.0

    @property
    def instance_root(self) -> Path:
        return Path(self.runtime.paths.instance_root)

    def connection(self):
        """The Trace's writer connection; a file that was deleted or replaced is indexed from the start."""
        path = store.trace_path(self.instance_root)
        if self._conn is None or _identity(path) != self._file:
            with suppress(Exception):
                self.close()
            self._conn = store.open_trace(self.instance_root)
            self._file = _identity(path)
            self._start_over()
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _positions(self, conn) -> dict[str, int]:
        if self._seen is None:
            seen = {}
            for source, position in conn.execute("SELECT source, position FROM index_state WHERE producer=?", (PRODUCER,)):
                scheme, _, key = source.partition(":")
                if scheme == TOOL_RESULTS:
                    self._backfilled.add(key)
                elif state := transcripts.State.loads(position):
                    seen[source] = state.seen
            self._seen = seen
        return self._seen

    def _captures(self) -> list:
        with labelled(self.runtime.database, 'trace.indexer.captures'), self.runtime.database.read() as uow:
            return [tuple(row) for row in uow.connection.execute(
                "SELECT agent_id, provider, conversation_id, receipt_id, captured_length FROM native_captures "
                "WHERE receipt_id IS NOT NULL AND captured_length > 0 ORDER BY updated_at DESC, conversation_id")]

    def _directory(self) -> dict[str, str]:
        now = self._clock()
        if now - self._names_at > NAMES_EVERY:
            try:
                with labelled(self.runtime.database, 'trace.indexer.directory'), self.runtime.database.read() as uow:
                    self._names = {str(name).lower(): agent for agent, name in uow.connection.execute(
                        "SELECT agent_id, name FROM agent_profiles") if name}
            except Exception:
                LOG.debug("Trace agent names unavailable", exc_info=True)
            self._names_at = now
        return self._names

    def _native_path(self, agent_id: str, conversation: str) -> str | None:
        try:
            with labelled(self.runtime.database, 'trace.indexer.native_path'), self.runtime.database.read() as uow:
                row = uow.connection.execute(
                    "SELECT transcript_path FROM native_sessions WHERE agent_id=? AND conversation_id=? "
                    "AND transcript_path IS NOT NULL ORDER BY observed_at DESC LIMIT 1", (agent_id, conversation)).fetchone()
        except sqlite3.Error:
            return None
        return row and row[0]

    def archive(self, agent_id: str) -> TranscriptArchive:
        return (self._archive_factory or TranscriptArchive)(str(self.runtime.paths.agent_transcripts(agent_id)))

    def _parser(self, capture, archive, receipt, state, persisted=None):
        agent_id, provider, conversation, *_ = capture

        def fetch(offset, size):
            with archive.iter_records(receipt, offset=offset, end=offset + size) as found:
                return next((record.value if record.kind == "json" else None for record in found), None)

        joins = transcripts.Joins(_Reader(self.runtime), agent_id, provider, conversation, directory=self._directory())
        return transcripts.new_parser(provider, agent_id, conversation, joins, state, fetch=fetch, persisted=persisted, now=self._now())

    def step(self, *, max_records: int = MAX_RECORDS, max_bytes: int = MAX_BYTES, max_seconds: float = MAX_SECONDS) -> StepResult:
        result, conn = StepResult(), self.connection()
        seen, known = self._positions(conn), self._captures()
        due = [capture for capture in known for key in [f"{capture[1]}/{capture[2]}"]
               if seen.get(f"archive:{key}") != capture[4] or capture[1] == "claude" and key not in self._backfilled]
        started = now = self._clock()
        for capture in due:
            if result.records >= max_records or result.bytes >= max_bytes or now - started >= max_seconds:
                result.more = True
                break
            source = f"archive:{capture[1]}/{capture[2]}"
            if self._failures.get(source, (0, now))[1] > now:
                continue
            try:
                more = self._slice(conn, capture, source, result, max_records - result.records, max_bytes - result.bytes,
                                   max_seconds - (now - started))
                result.more = result.more or more
            except Exception as error:
                result.errors += 1
                _later(self._failures, source, FAILURE_PAUSE, self._clock())
                LOG.warning("Trace indexing of %s failed (%s)", source, getattr(error, "code", type(error).__name__),
                            exc_info=not isinstance(error, CaptureError))
            now = self._clock()
        self._run_records(conn, result, max_seconds - (now - started))
        self._rejoin(conn, known, result)
        return result

    def _slice(self, conn, capture, source, result, max_records, max_bytes, max_seconds) -> bool:
        """Indexes the next slice of one transcript; returns whether records remain in it."""
        agent_id, provider, conversation, receipt_id, _ = capture
        archive = self.archive(agent_id)
        receipt = archive.load_receipt(receipt_id)
        key, copied = f"{provider}/{conversation}", None
        state = transcripts.State.loads(store.get_position(conn, PRODUCER, source))
        if provider == "claude" and key not in self._backfilled:
            path = self._native_path(agent_id, conversation)
            copied = captures.archive_tool_results(archive.archive_root, {
                "provider": provider, "conversation_id": conversation, "transcript_path": path}) if path else 0
            result.backfilled += copied
        # Files that came after the first events, like a shorter transcript, make the conversation start again.
        if state is None or state.off > receipt.record_boundary or copied and state.off:
            store.delete_conversation(conn, PRODUCER, conversation)
            state = transcripts.State()
        folder = Path(archive.archive_root, provider, encode_component(conversation), TOOL_RESULTS)
        parser = self._parser(capture, archive, receipt, state, lambda name, limit: _read_file(folder / name, limit))

        end, count, size, deadline = state.off, 0, 0, self._clock() + max(max_seconds, 0.05)
        if end < receipt.record_boundary:
            with archive.iter_records(receipt, offset=end) as records:
                for record in records:
                    if record.kind == "partial" or record.end > receipt.record_boundary:
                        break
                    try:
                        parser.feed(record)
                    except Exception as error:
                        result.record_errors += 1
                        parser.fail(type(error).__name__)
                        LOG.debug("Trace skipped a record of %s: %s", source, error, exc_info=True)
                    end, count, size = record.end, count + 1, size + record.length
                    if count >= max_records or size >= max_bytes or count % 20 == 0 and self._clock() >= deadline:
                        break
        done = end >= receipt.record_boundary
        parser.finish()
        examined = receipt.length if done else state.seen
        saved = parser.state_after(end, examined)
        with store.transaction(conn):
            written = store.upsert(conn, parser.rows, commit=False)
            store.set_position(conn, PRODUCER, source, saved.dumps(), commit=False)
            if copied is not None:
                store.set_position(conn, PRODUCER, f"{TOOL_RESULTS}:{key}", json.dumps({"copied": copied, "at": self._now()}), commit=False)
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

    def _run_records(self, conn, result, seconds_left) -> None:
        now = self._clock()
        if self._records is None or now < self._records_at and not self._records_more:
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

    def _rejoin(self, conn, known, result) -> None:
        """Reads recent inputs again that had no native_inputs row yet when they were indexed."""
        now = self._clock()
        if now < self._rejoin_at:
            return
        self._rejoin_at = now + REJOIN_EVERY
        since = (datetime.fromisoformat(self._now()) - REJOIN_WITHIN).strftime(store.TS_FORMAT)
        todo, taken = {}, 0
        for ident, source, turn, kind, refs in conn.execute(
                "SELECT id, source, turn_id, kind, refs_json FROM events WHERE producer=? AND kind IN ('owner_message', 'nudge', "
                "'bootstrap_recovery', 'system_notice') AND ts>=? AND source LIKE 'archive:claude/%' "
                "AND refs_json NOT LIKE '%\"native_input_id\"%' ORDER BY ts DESC LIMIT 2000", (PRODUCER, since)).fetchall():
            if taken >= REJOIN_LIMIT:
                break
            # Only the update notice has such a row; the other notices still count towards the 2,000.
            if kind == "system_notice" and '"notice": "update"' not in refs:
                continue
            if self._rejoin_tries.get(ident, (0, now))[1] <= now:
                with suppress(ValueError):  # a damaged source, which counts for nothing
                    _, _, conversation, offset, length = store.parse_source(source)
                    todo.setdefault(conversation, {})[offset] = ident, turn, length
                    taken += 1
        captured, fixed = {capture[2]: capture for capture in known if capture[1] == "claude"}, []
        for conversation in todo.keys() & captured.keys():
            try:
                fixed += self._rejoin_conversation(captured[conversation], todo[conversation], now)
            except Exception:
                LOG.debug("Trace re-join of %s failed", conversation, exc_info=True)
        if fixed:
            with store.transaction(conn):
                store.upsert(conn, fixed, commit=False)
            result.rejoined += len(fixed)

    def _rejoin_conversation(self, capture, offsets, now) -> list:
        """The events that found their row; ``offsets`` maps a record's offset to (event id, turn, length)."""
        archive = self.archive(capture[0])
        receipt = archive.load_receipt(capture[3])
        parser = self._parser(capture, archive, receipt, transcripts.State())
        for offset, (_, _, length) in sorted(offsets.items()):
            with archive.iter_records(receipt, offset=offset, end=offset + length) as found:
                for record in found:
                    if record.kind == "json" and record.end == offset + length:
                        parser.feed(record)
        turns = {ident: turn for ident, turn, _ in offsets.values()}
        joined = {}
        for row in parser.rows:
            ident = store.event_id(row["source"], row["kind"], row.get("sub", ""))
            if ident in turns and "native_input_id" in row["refs"]:
                joined[ident] = {**row, "turn_id": turns[ident]}  # a record read alone does not know the turn it came in
        for ident in turns:
            if ident in joined:
                self._rejoin_tries.pop(ident, None)
            else:
                _later(self._rejoin_tries, ident, REJOIN_PAUSE, now)
        return list(joined.values())


class _Reader:
    """The operations database as ``Joins`` reads it: every query is a read unit of its own."""

    def __init__(self, runtime):
        self.runtime = runtime

    def execute(self, sql, params=()):
        with labelled(self.runtime.database, 'trace.indexer.execute'), self.runtime.database.read() as uow:
            rows = uow.connection.execute(sql, params).fetchall()
        return SimpleNamespace(fetchall=lambda: rows)


def _read_file(path: Path, limit: int) -> str | None:
    """The first ``limit`` characters of a regular file."""
    handle = store._open_plain(path)
    if handle is None:
        return None
    with handle:
        try:
            return handle.read(limit * 4).decode("utf-8", "replace")[:limit]
        except OSError:
            return None
