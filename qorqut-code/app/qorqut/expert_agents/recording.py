from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timezone
import logging
import os
from pathlib import Path
import stat
import time

from qorqut.atomic_write import atomic_write
from qorqut.native_archive import CaptureBinding, CaptureError, TranscriptArchive
from qorqut.native_archive._types import encode_component

from . import found as found_module
from .common import attempt, compact, instant, mapping, parsed, words
from .loop import ServiceLoop

LOG = logging.getLogger(__name__)

AGENT_ID = "expert-agents"      # names the owner in every stored lineage: a changed one could not be captured again
TRANSCRIPTS = "transcripts"
INFO_FILE = "info.json"
CLIENT_NAMES = {"claude": "claude-code", "codex": "codex"}
INTERVAL = 5.0
THROTTLE_SECONDS = 30.0
RETRY_SECONDS = 30.0
RETRY_LIMIT_SECONDS = 900.0
INFO_LIMIT = 4 * 1024 * 1024


@dataclass
class _Read:
    """What the archived records said up to the record boundary ``to`` (None: nothing read by this process yet)."""

    to: int | None = None
    run: dict = field(default_factory=dict)    # what the client's records last said its replies are made with
    stretches: list = field(default_factory=list)
    reply_id: str | None = None                # Claude Code writes one reply in several records
    first_at: str | None = None
    last_at: str | None = None


@dataclass
class _Kept:
    read: _Read = field(default_factory=_Read)
    stamp: tuple | None = None                 # the transcript's size, mtime and inode at the last visit
    size: int = 0                              # the bytes the archive holds
    captured_at: float | None = None
    stored: bytes | None = None                # info.json as read or last written, and its value
    document: dict | None = None
    failed_at: float | None = None
    failures: int = 0
    warned: str | None = None                  # the fault last logged: one line per fault, not one per step


class RecordedConversations(found_module.FoundConversations):
    recent_days = None


class Recorder(ServiceLoop):
    """Archives every conversation below ``root`` (``<operations>/expert-agents``) with an ``info.json`` beside it.
    ``rows()`` answers the store's rows; ``homes`` is the finder's."""

    def __init__(self, root, *, homes=None, rows=None, archive_factory=None, clock=None, interval=INTERVAL):
        super().__init__("qorqut-expert-recording", interval)
        self.root = Path(root)
        self.archive_root = self.root / TRANSCRIPTS
        self._found = RecordedConversations(self.root, homes=homes)
        self._rows = rows
        self._archive_factory = archive_factory or TranscriptArchive
        self._clock = clock or time.monotonic
        self._kept = {}
        self._faults = set()

    def stop(self, timeout=5) -> None:
        if not self.halt(timeout):
            LOG.warning("The expert conversations are still being recorded after %.0f seconds", timeout)

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.step()
            except Exception:  # noqa: BLE001
                LOG.exception("Recording the expert conversations failed")
            self.stop_event.wait(self.interval)

    def step(self) -> None:
        archive = self._archive_factory(str(self.archive_root))
        now, rows = self._clock(), {}
        try:
            for row in (self._rows() or ()) if self._rows is not None else ():
                if isinstance(row, dict) and words(row.get("conversation_id")):
                    rows[row.get("client") or row.get("provider"), row["conversation_id"]] = row
        except Exception as error:  # noqa: BLE001 - the conversations are kept all the same, without their rows
            rows = {}
            self._fault("rows", error)
        try:
            conversations = self._found.scan()
        except Exception as error:  # noqa: BLE001
            self._fault("scan", error)
            return
        for item in conversations:
            if self.stop_event.is_set():
                return
            try:
                self._visit(archive, item, rows.get((item.client, item.conversation_id)), now)
            except Exception:  # noqa: BLE001
                LOG.exception("The expert conversation %s could not be recorded", item.conversation_id)

    def _fault(self, kind, error):
        if kind not in self._faults:
            self._faults.add(kind)
            LOG.warning("The expert conversations could not be read (%s) and are read again on the next step: %s", kind, error)

    def _visit(self, archive, item, row, now):
        """An unchanged conversation costs one ``stat``."""
        key = item.client, item.conversation_id
        kept = self._kept.get(key)
        if kept is None:
            kept = self._kept[key] = _Kept()    # before the path, which raises for an id that is not UTF-8: only once then
            _take_info(self._info_path(item), item.conversation_id, kept)
        stamp = _stamp(item.path)
        if stamp is None:
            return
        if _due(kept, stamp, now):
            self._capture(archive, item, kept)
        kept.stamp = stamp
        if kept.read.to is not None or kept.document is not None:
            self._write_info(item, row, kept)

    def _info_path(self, item):
        return self.archive_root / item.client / encode_component(item.conversation_id) / INFO_FILE

    def _capture(self, archive, item, kept):
        try:
            receipt = archive.capture(CaptureBinding(AGENT_ID, item.client, item.conversation_id, 1, item.cwd, item.path))
        except (CaptureError, ValueError, TypeError, OSError) as error:
            code = (error.code if isinstance(error, CaptureError) else
                    "invalid_binding" if isinstance(error, (ValueError, TypeError)) else "io_error")
            kept.failed_at = self._clock()
            kept.failures += 1
            if kept.warned != code:
                kept.warned = code
                LOG.warning("The expert conversation %s is not in the archive (%s); it is tried again in %d seconds: %s",
                            item.conversation_id, code, _pause(kept.failures), error)
            return
        kept.failures, kept.warned = 0, None
        if receipt.length < kept.size:    # the archive was started again: its records are read anew
            kept.read = _Read()
        kept.size, kept.captured_at = receipt.length, self._clock()
        try:
            from qorqut.native_chat.captures import archive_tool_results
            archive_tool_results(str(self.archive_root), {"provider": item.client, "transcript_path": item.path,
                                                          "conversation_id": item.conversation_id})
        except Exception:  # noqa: BLE001 - the transcript is durable already; the next capture tries again
            LOG.debug("Archiving the tool results of an expert conversation was deferred", exc_info=True)
        if kept.read.to is None:
            kept.read = _Read()           # from the first record, whatever an earlier run left in the note
        start, end = kept.read.to or 0, receipt.record_boundary
        if start < end:
            with archive.iter_records(receipt, offset=start, end=end) as records:
                for record in records:
                    if record.kind == "partial" or record.end > end:
                        break
                    if isinstance(record.value, dict):
                        (_read_codex if item.client == found_module.CODEX else _read_claude)(record.value, kept.read)
        kept.read.to = max(start, end)

    def _write_info(self, item, row, kept):
        known = kept.document or {}
        named = {"expert_type": known.get("expert_type"), "session_id": known.get("session_id"),
                 "session_name": known.get("session_name")} if row is None else {
            "expert_type": row.get("group") or row.get("class"), "session_id": row.get("id"),
            "session_name": row.get("name") or ""}
        document = {"conversation_id": item.conversation_id, "client": CLIENT_NAMES.get(item.client, item.client),
                    "work_folder": item.cwd, "first_message_at": kept.read.first_at, "last_message_at": kept.read.last_at,
                    "made_with": kept.read.stretches, **named}
        payload = compact(document)
        if payload == kept.stored:
            return
        try:
            atomic_write(self._info_path(item), payload, mode=0o600)
        except OSError as error:
            if kept.warned != "info":
                kept.warned = "info"
                LOG.warning("The note beside the expert conversation %s could not be written: %s",
                            item.conversation_id, error)
            return
        kept.stored, kept.document = payload, document


def _due(kept, stamp, now):
    if kept.failures and now - kept.failed_at < _pause(kept.failures):
        return False
    if kept.stamp is None or kept.captured_at is None:
        return True
    return kept.size != stamp[0] if stamp == kept.stamp else now - kept.captured_at >= THROTTLE_SECONDS


def _pause(failures):
    return min(RETRY_SECONDS * 2 ** min(failures - 1, 9), RETRY_LIMIT_SECONDS)


def _stamp(path) -> tuple | None:
    info = attempt(None, os.lstat, path)
    return (info.st_size, info.st_mtime_ns, info.st_ino) if info and stat.S_ISREG(info.st_mode) else None


def _take_info(path, conversation_id, kept):
    stamp = _stamp(path)
    data = attempt(b"", path.read_bytes) if stamp and stamp[0] <= INFO_LIMIT else b""
    document = parsed(data)
    if document.get("conversation_id") != conversation_id:
        return
    made = document.get("made_with")
    kept.read = _Read(stretches=[dict(item) for item in made if isinstance(item, dict)] if isinstance(made, list) else [],
                      first_at=words(document.get("first_message_at")), last_at=words(document.get("last_message_at")))
    kept.stored, kept.document = data, document


def _read_claude(value, read):
    kind, at = value.get("type"), value.get("timestamp")
    if kind == "session-owner":
        read.run["account"] = value.get("accountUuid")
    elif kind == "api-request-route":
        read.run["provider"] = None if value.get("provider") == "unrecorded" else value.get("provider")
    elif kind in ("user", "assistant") and not value.get("isSidechain") and not value.get("isMeta"):
        message = mapping(value.get("message"))
        if message.get("model") == "<synthetic>":    # Claude Code's own lines, for example "Login expired"
            return
        _message(read, at)
        if kind == "assistant":
            _reply(read, at, {**read.run, "model": message.get("model"), "effort": value.get("effort")},
                   words(message.get("id")))


def _read_codex(value, read):
    kind, payload, at = value.get("type"), value.get("payload"), value.get("timestamp")
    if not isinstance(payload, dict):
        return
    said = kind, payload.get("type")
    if kind == "session_meta":
        read.run["provider"] = payload.get("model_provider")
    elif kind == "turn_context":
        read.run.update(model=payload.get("model"), effort=payload.get("effort"))
    elif said in (("event_msg", "user_message"), ("event_msg", "agent_message")):
        _message(read, at)
    elif said == ("response_item", "message") and payload.get("role") in ("user", "assistant"):
        _message(read, at)
        if payload["role"] == "assistant" and payload.get("channel") != "analysis":
            _reply(read, at, read.run)


def _message(read, at):
    at = _utc(at)
    if at is not None:
        read.first_at, read.last_at = min(read.first_at or at, at), max(read.last_at or at, at)


def _reply(read, at, made_with, reply_id=None):
    at = _utc(at)
    made = {name: value for name, value in made_with.items() if value}
    last = read.stretches[-1] if read.stretches else None
    if last is not None and reply_id is not None and reply_id == read.reply_id:
        last["last_at"] = at or last.get("last_at")
        return
    read.reply_id = reply_id
    if last is None or any(last.get(name) != value for name, value in made.items()):
        read.stretches.append({**made, "first_at": at, "last_at": at, "replies": 1})
        return
    last["replies"] = int(last.get("replies") or 0) + 1
    if last.get("first_at") is None:
        last["first_at"] = at
    if at is not None:
        last["last_at"] = at


def _utc(at) -> str | None:
    """One UTC form, so that times compare as text; None for a time without an offset."""
    moment = instant(at)
    if moment is None or moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
