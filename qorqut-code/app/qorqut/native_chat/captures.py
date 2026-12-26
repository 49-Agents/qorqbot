from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from itertools import islice
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import uuid

from qorqut_operations.contracts import utc_now
from qorqut_operations.inbox_nudges import source_key, state as nudge_state
from qorqut_system import private_files
from qorqut_system.errors import LayerError

from qorqut.native_archive import CaptureBinding, CaptureError, FinalCaptureEvidence, TranscriptArchive
from qorqut.native_archive._types import encode_component
from qorqut.inbox.delivery import InboxDelivery

from . import direct_inputs, store
from .contracts import aware_time, parse_time
from .delivery_reconciliation import DeliveryReconciler
from .projection import Lineage, ORIGIN_USER, Projector, ProjectorState, PROVENANCE_VERSION, SPEAKER_USER
from .reader import proven_type, whole_records

LOG = logging.getLogger(__name__)
BATCH_RECORDS = 20_000
FINAL_ATTEMPTS = 5
# No retry repairs these.
PERMANENT = frozenset({"source_unavailable", "source_replaced", "source_shrunk", "source_prefix_changed", "source_path_changed",
                       "session_mismatch", "workspace_mismatch", "agent_mismatch", "no_identity_evidence", "archive_integrity",
                       "unsafe_path", "archive_root_missing", "receipt_too_large", "final_evidence_conflict",
                       "final_evidence_mismatch", "not_found"})
TOOL_RESULTS = "tool-results"
MAX_TOOL_RESULT_BYTES = 64 * 1024 * 1024
MAX_TOOL_RESULT_FILES = 5000
_TOOL_RESULT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,254}")


def archive_tool_results(archive_root, session: dict) -> int:
    """Copy the new or changed tool-result files beside a Claude transcript into its archive; returns how many. Never raises."""
    try:
        if session["provider"] != "claude":
            return 0
        source = Path(session["transcript_path"]).parent / session["conversation_id"] / TOOL_RESULTS
        lineage = Path(archive_root) / session["provider"] / encode_component(session["conversation_id"])
        if lineage.is_symlink() or not lineage.is_dir():
            return 0
        with closing(private_files.open_folder(source, follow_link=True)) as folder, private_files.scan_folder(folder) as entries:
            return sum(_copy_tool_result(folder, entry, lineage / TOOL_RESULTS) for entry in islice(entries, MAX_TOOL_RESULT_FILES))
    except (OSError, KeyError, ValueError, LayerError):
        LOG.debug("Archiving tool results was deferred", exc_info=True)
        return 0


def _version(info):
    return info.st_size, info.st_mtime_ns


def _copy_tool_result(folder, entry, destination: Path) -> bool:
    if not _TOOL_RESULT_NAME.fullmatch(entry.name) or not entry.is_file(follow_symlinks=False):
        return False
    info = entry.stat(follow_symlinks=False)
    if info.st_size > MAX_TOOL_RESULT_BYTES or destination.is_symlink():
        return False
    try:
        if _version(os.lstat(destination / entry.name)) == _version(info):
            return False
    except FileNotFoundError:
        pass
    temporary = f".tmp-{uuid.uuid4().hex}"
    with closing(private_files.open_folder(destination, create=True)) as inside:
        try:
            with os.fdopen(private_files.open_read(folder, entry.name, nonblock=True), "rb") as origin, \
                    os.fdopen(private_files.create_file(inside, temporary), "wb") as copy:
                private_files.set_private(copy.fileno())
                shutil.copyfileobj(origin, copy, 1024 * 1024)
            if _version(private_files.stat_entry(folder, entry.name)) != _version(info):
                return False  # still being written
            os.utime(destination / temporary, ns=(info.st_atime_ns, info.st_mtime_ns))
            private_files.rename_entry(inside, temporary, entry.name)
            return True
        finally:
            private_files.remove_entry(inside, temporary, missing_ok=True)


@dataclass
class StepResult:
    captured: bool = False
    completions: int = 0
    more: bool = False
    error: str | None = None
    retryable: bool = False
    finalized: bool = False
    receipt_id: str | None = None


def _stamp(path):
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return (info.st_dev, info.st_ino, *_version(info)) if stat.S_ISREG(info.st_mode) else None


def _turn_time(text, fallback: str) -> str:
    """In the stored UTC form, so that turns compare as text."""
    moment = aware_time(text)
    return store.utc_stamp(moment) if moment else fallback


def _conversation(session) -> tuple[str, str, str]:
    return session["agent_id"], session["provider"], session["conversation_id"]


def _compact(state) -> str:
    return json.dumps(state, separators=(",", ":"))


class Indexer:
    def __init__(self, runtime, *, archive_factory=None):
        self.runtime, self._archive_factory = runtime, archive_factory
        self._seen: dict[tuple, tuple] = {}
        self._attempts: dict[str, int] = {}
        self._deliveries = DeliveryReconciler(runtime)

    @property
    def database(self):
        return self.runtime.database

    def archive(self, profile: dict) -> TranscriptArchive:
        return (self._archive_factory or TranscriptArchive)(str(self.runtime.paths.agent_transcripts(profile["agent_id"])))

    @staticmethod
    def binding(profile: dict, session: dict) -> CaptureBinding:
        return CaptureBinding(*_conversation(session), session["generation"], profile["workspace"], session["transcript_path"])

    def step(self, profile: dict, session: dict, *, final: bool = False) -> StepResult:
        key, archive, result, receipt = _conversation(session), self.archive(profile), StepResult(), None
        capture = self._cursor(session)
        if capture["receipt_id"]:
            try:
                receipt = archive.load_receipt(capture["receipt_id"])
            except ValueError as error:
                LOG.warning("Native capture receipt for %s is unavailable: %s", key[0], getattr(error, "code", error))
        stamp = _stamp(session["transcript_path"])
        try:
            if final or receipt is None or stamp != self._seen.get(key):
                receipt = self._capture(archive, profile, session, final)
                self._seen[key], result.captured = stamp, True
                root = getattr(archive, "archive_root", None)
                if root is not None:
                    archive_tool_results(root, session)
            result.receipt_id = receipt.receipt_id
            self._index(archive, capture, session, receipt, final, result)
            self._deliveries.step(archive, session, receipt)
        except CaptureError as error:
            if error.code == "no_identity_evidence":
                self._seen[key] = stamp  # nothing to retry until the file changes
            return self._failed(capture, error, result)
        retention = getattr(self.runtime, "overseer_retention", None)
        if retention is not None:
            try:
                retention.queue_capture(profile, session, receipt)
            except Exception:
                LOG.warning("Overseer capture observation remains pending")
        return result

    def _capture(self, archive, profile, session, final):
        try:
            evidence = FinalCaptureEvidence(*_conversation(session), session["generation"],
                                            f"{session['process_pid']}:{session['process_started']}",
                                            (aware_time(session["ended_at"]) or datetime.now(timezone.utc)).astimezone(timezone.utc)
                                            ) if final else None
            return archive.capture(self.binding(profile, session), final_evidence=evidence)
        except CaptureError:
            raise
        except ValueError as error:
            raise CaptureError("invalid_binding", str(error)) from error

    def _cursor(self, session: dict) -> dict:
        """Raises while writes are closed, before anything is archived."""
        with self.database.read() as uow:
            self.runtime.application.ensure_writes_open(uow)
            capture = store.get_capture(uow.connection, *_conversation(session))
        if capture is None:
            with store.writes(self.runtime, "native_chat.capture_cursor") as uow:
                capture = (store.get_capture(uow.connection, *_conversation(session))
                           or store.ensure_capture(uow.connection, session))
        return capture

    def _failed(self, capture, error, result):
        result.error, result.retryable = error.code, error.retryable
        if capture["error_code"] != error.code:
            with self.database.transaction(operation="native_chat.capture_error") as uow:
                _write_changes(uow.connection, store.get_capture(uow.connection, *_conversation(capture)), error_code=error.code)
        return result

    def _projector(self, session, state, **options) -> Projector:
        def resolve(marker: str, declared: str | None) -> str | None:
            with self.database.read() as uow:
                found = store.conversation_markers(uow.connection, *_conversation(session), [marker], session["transcript_path"])
            return proven_type(found.get(marker), declared)
        return Projector(session["provider"], session["conversation_id"], ProjectorState.load(state), resolve, **options)

    def _index(self, archive, capture, session, receipt, final, result):
        start, saved = capture["indexed_offset"], json.loads(capture["index_state_json"])
        if start and saved.get("provenance_version") != PROVENANCE_VERSION:
            self._refresh_provenance(archive, capture, session, receipt, saved, result)
            return
        projector, boundary, consumed = self._projector(session, saved), receipt.record_boundary, start
        hidden_from, hidden_until = saved.get("hidden_from"), saved.get("hidden_until")
        completions, turns, silent = [], [], []
        for record in whole_records(archive, receipt, boundary, most=BATCH_RECORDS, offset=start) if start < boundary else ():
            outcome, consumed = projector.feed(record), record.end
            if outcome.handoff_start and hidden_from is None:
                hidden_from = record.offset
            if outcome.handoff_end and hidden_from is not None and hidden_until is None:
                hidden_until = record.offset
            if outcome.completion:
                completions.append(outcome.completion)
            if outcome.silent_end:
                silent.append(outcome.silent_at)
            turns += [(entry.timestamp, {"kind": entry.identity_kind, "key": entry.key, "offset": entry.offset, "length": entry.length,
                                         "digest": store.text_digest(entry.text), "chars": len(entry.text)})
                      for entry in outcome.entries if entry.speaker == SPEAKER_USER and not entry.command and not entry.partial]
        result.more = consumed < boundary
        finalized = bool(final and receipt.final is not None and not result.more)
        state = projector.state.dump()
        if hidden_from is not None:
            state.update(hidden_from=hidden_from, hidden_until=hidden_until)

        def proposal(row):
            return {"session_id": session["id"], "receipt_id": receipt.receipt_id,
                    "receipt_sequence": max(receipt.sequence, row["receipt_sequence"]),
                    "captured_length": max(receipt.length, row["captured_length"]), "indexed_offset": consumed,
                    "index_state_json": _compact(state), "complete": int(bool(receipt.complete)), "error_code": None,
                    "finalized": int(bool(finalized or row["finalized"]))}

        # A resumed conversation's row may be finalized already; this binding's own end is still recorded once.
        unmarked = finalized and session.get("final_captured_at") is None
        if not (completions or turns or silent or unmarked or store.capture_changes(capture, **proposal(capture))):
            result.finalized = finalized
            return
        unread, missed = self._unread(archive, session, receipt) if unmarked else ([], [])
        with store.writes(self.runtime, "native_chat.index") as uow:
            conn, now = uow.connection, utc_now()
            fresh = store.get_capture(conn, *_conversation(session))
            if fresh["indexed_offset"] != start:  # another step advanced this cursor
                result.more = True
                return
            lineage = Lineage(*_conversation(session), receipt.archive_id)
            source = {"lineage": lineage, "session_id": session["id"], "receipt_id": receipt.receipt_id}
            for completion in completions:
                stamp = completion.timestamp
                if store.insert_reply(conn, **source, kind=completion.identity_kind, key=completion.key, offset=completion.offset,
                                      length=completion.length, completed_at=stamp if parse_time(stamp) else now,
                                      preview=completion.preview, origin=completion.origin, user_work=completion.user_work):
                    result.completions += 1
                    self._record_activity(uow, session, completion)
            ends = [(_turn_time(completion.timestamp, now), lineage.reply_id(completion.identity_kind, completion.key))
                    for completion in completions] + [(_turn_time(at, now), None) for at in silent]
            self._settle_replies(uow, session, ends, finalized, now)
            for stamp, turn in turns:
                store.insert_owner_turn(conn, **source, **turn, occurred_at=_turn_time(stamp, now))
            changed = _write_changes(conn, fresh, **proposal(fresh))
            if finalized:
                store.mark_final_captured(conn, session["id"], now)
                for attempt_id in unread:
                    nudge_state.unread(uow, attempt_id, now)
                    InboxDelivery.forget(uow, session["agent_id"], session["conversation_id"], attempt_id)
                for input_id in missed:     # the inbox notices tell its event again
                    store.annotate_input(conn, input_id, "ended_unread", {"unread": True})
            if (receipt.sequence != fresh["receipt_sequence"] or consumed != start) and (changed or result.completions):
                store.bump(conn, session["agent_id"])
            result.finalized = finalized
        notice = getattr(self.runtime, "owed_notice", None)
        if notice is not None and (completions or silent) and not final:
            times = [completion.timestamp for completion in completions] + silent
            notice.turn_ended(session, max(_turn_time(at, now) for at in times))

    def _record_activity(self, uow, session, completion) -> None:
        stamp = aware_time(completion.timestamp)
        if stamp is None or not (completion.origin == ORIGIN_USER or completion.user_work):
            return
        from qorqut.agents.attention import enrolled_board
        if enrolled_board(uow, session["agent_id"]):
            from qorqut.agents.attention_delivery import record_attention_activity
            key = hashlib.sha256(f"{session['conversation_id']}:{completion.identity_kind}:{completion.key}".encode()).hexdigest()
            record_attention_activity(uow, session["agent_id"], "agent_activity", stamp.isoformat(), "native-reply:" + key,
                                      attention=self.runtime.application.ordubashy_attention)

    def _settle_replies(self, uow, session, ends, session_over, now) -> None:
        """``ends``: ``(time, reply id or None)`` of each turn that ended."""
        pending = getattr(self.runtime, "pending_replies", None)
        if pending is not None:
            over = [(_turn_time(session.get("ended_at"), now), None)] if session_over else []
            pending.settle(uow, session["agent_id"], ends + over)

    def _unread(self, archive, session, receipt) -> tuple[list[str], list[str]]:
        """What this ended session was given that its transcript does not hold: the attempts of inbox notices, and the direct
        owner inputs (``direct_inputs``) whose event is still pending."""
        sent = {}
        with self.database.read() as uow:
            conn = uow.connection
            for attempt_id in nudge_state.open_notices(uow, session["agent_id"], session["id"]):
                row = store.input_by_key(conn, session["agent_id"], source_key(attempt_id))
                if row is not None:
                    sent[row["marker"]] = attempt_id
            typed = direct_inputs.unmatched(conn, session)
            start = store.reply_end_before(conn, session, session["observed_at"]) if sent or typed else 0
        if sent or typed:
            projector = Projector(session["provider"], session["conversation_id"], ProjectorState(bound=True))
            for record in whole_records(archive, receipt, receipt.record_boundary, offset=start):
                for entry in projector.feed(record).entries:
                    sent.pop(entry.marker, None)
                    if entry.speaker == SPEAKER_USER:
                        typed.pop(store.text_digest(entry.text), None)
        return list(sent.values()), [input_id for inputs in typed.values() for input_id in inputs]

    def _refresh_provenance(self, archive, capture, session, receipt, saved, result) -> None:
        """Replay an old cursor's records for its state only, in resumable batches."""
        replay, target = saved.get("compaction_replay") or {}, capture["indexed_offset"]
        projector = self._projector(session, replay.get("state"), hide_handoff=False)
        consumed = start = replay.get("offset", 0)
        for record in whole_records(archive, receipt, min(target, receipt.record_boundary), most=BATCH_RECORDS, offset=start):
            projector.feed(record)
            consumed = record.end
        state = projector.state.dump()
        if consumed != target:
            state = {**saved, "compaction_replay": {"offset": consumed, "state": state}}
        with store.writes(self.runtime, "native_chat.compaction_provenance") as uow:
            fresh = store.get_capture(uow.connection, *_conversation(session))
            if (fresh["indexed_offset"], fresh["index_state_json"]) == (target, capture["index_state_json"]):
                _write_changes(uow.connection, fresh, index_state_json=_compact(state))
        result.more = True

    def give_up_final(self, session: dict, code: str) -> None:
        with self.database.transaction(operation="native_chat.final_unavailable") as uow:
            conn, now = uow.connection, utc_now()
            store.update_capture(conn, store.ensure_capture(conn, session), error_code=f"final_unavailable:{code}"[:120])
            store.mark_final_captured(conn, session["id"], now)
            store.bump(conn, session["agent_id"])
            self._settle_replies(uow, session, [], True, now)
        self._attempts.pop(session["id"], None)

    def final_failed(self, session: dict, result: StepResult) -> bool:
        """Counts the attempt; True once to give up."""
        attempts = self._attempts[session["id"]] = self._attempts.get(session["id"], 0) + 1
        return result.error in PERMANENT or not result.retryable or attempts >= FINAL_ATTEMPTS


def _write_changes(conn, row, **values) -> dict:
    changes = store.capture_changes(row, **values)
    if changes:
        store.update_capture(conn, row, **changes)
    return changes
