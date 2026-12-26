"""Append-only raw transcript archive.

<root>/<provider>/<encoded conversation>/ holds lineage.json, payload.raw, index.bin, receipts/, latest.json,
staging/ and .lock. Writes are ordered staging, payload, index, receipt, pointer.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from typing import Callable

from qorqut import file_identity
from qorqut_system import private_files

from . import _files, _providers
from ._proven import PROOFS
from ._types import (INDEX_KINDS, MAX_ENCODED_CONVERSATION, PROVIDERS, REASONS, REASON_PARTIAL_TAIL, REASON_UNSTABLE,
                     CaptureBinding, CaptureError, CaptureReceipt, FinalCaptureEvidence, IndexEntry, RawRange,
                     RawRecord, absolute_path, decode_component, encode_component)

CHUNK = 1024 * 1024
MAX_READ_BYTES = 16 * 1024 * 1024
DEFAULT_LOCK_TIMEOUT = 10.0
HEADER, PAYLOAD, INDEX, POINTER, LOCK = "lineage.json", "payload.raw", "index.bin", "latest.json", ".lock"
RECEIPTS, STAGING = "receipts", "staging"
NO_FILE = -1

RECORD_SIZE = 4096  # every receipt: JSON line, "sha256=" line, space padding, newline
SMALL_LIMIT = 4096
RECEIPT_FORMAT = "qorqut.native-archive.receipt/1"
POINTER_FORMAT = "qorqut.native-archive.pointer/1"
HEADER_FORMAT = "qorqut.native-archive.lineage/1"
RELOCATION_FORMAT = "qorqut.native-archive.relocation/1"
HEX = re.compile(r"[0-9a-f]{64}")
_RECEIPT_ID = re.compile(rf"(claude|codex):([A-Za-z0-9_%-]{{1,{MAX_ENCODED_CONVERSATION}}}):([1-9][0-9]{{0,11}})")
_STR_FIELDS = ("agent_id", "provider", "conversation_id", "workspace", "source_path", "observed_at")
_INT_FIELDS = ("generation", "source_device", "source_inode", "source_size", "source_size_end", "length",
               "appended", "records", "malformed", "record_boundary", "partial_tail_bytes", "index_entries")
_KEYS = {*_STR_FIELDS, *_INT_FIELDS, "format", "archive_id", "sequence", "predecessor_sha256", "prefix_sha256",
         "complete", "incomplete_reasons", "final", "index_sha256"}


def _require(condition, message):
    if not condition:
        raise CaptureError("archive_integrity", message)


def _io_error(error, latest=None):
    return CaptureError("io_error", f"Archive file access failed: {error.strerror or error}", retryable=True,
                        latest=latest)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _line(value):
    return _canonical(value) + b"\n"


def _json(data, message):
    try:
        return json.loads(data.decode("utf-8"))
    except ValueError as error:
        raise CaptureError("archive_integrity", message) from error


def _timestamp(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _checksum(body):
    return b"sha256=" + hashlib.sha256(body).hexdigest().encode("ascii")


def _seal(body):
    """The record of ``body``; longer than RECORD_SIZE when it does not fit."""
    head = body + b"\n" + _checksum(body) + b"\n"
    return head + b" " * (RECORD_SIZE - len(head) - 1) + b"\n"


def _fields(binding, final, reasons=(), **observed):
    return {"format": RECEIPT_FORMAT, "archive_id": binding.archive_id, **vars(binding), "complete": not reasons,
            "incomplete_reasons": list(reasons),
            "final": final and {"process_token": final.process_token, "exited_at": _timestamp(final.exited_at)},
            **observed}


def _decode_receipt(data, archive_id, sequence):
    _require(len(data) == RECORD_SIZE, "receipt record has the wrong size")
    parts = data.split(b"\n", 2)
    _require(len(parts) == 3, "receipt record has no checksum line")
    body, check, padding = parts
    _require(check == _checksum(body), "receipt record checksum mismatch")
    _require(padding == b" " * (len(padding) - 1) + b"\n", "receipt record padding is not canonical")
    values = _json(body, "receipt record is not JSON")
    _require(isinstance(values, dict) and _canonical(values) == body, "receipt record is not canonical JSON")
    _require(set(values) == _KEYS and values["format"] == RECEIPT_FORMAT, "receipt record has unexpected fields")
    _require(values["archive_id"] == archive_id and values["sequence"] == sequence,
             "receipt record does not match the place it was found")
    for name in (*_INT_FIELDS, "sequence"):
        _require(type(values[name]) is int and values[name] >= 0, f"receipt field {name} is invalid")
    for name in _STR_FIELDS:
        _require(isinstance(values[name], str) and values[name], f"receipt field {name} is invalid")
    predecessor = values["predecessor_sha256"]
    _require((sequence == 1) == (predecessor is None) and (predecessor is None or HEX.fullmatch(str(predecessor))),
             "receipt predecessor is invalid")
    _require(HEX.fullmatch(str(values["prefix_sha256"])) and HEX.fullmatch(str(values["index_sha256"])),
             "receipt digest is invalid")
    reasons = values["incomplete_reasons"]
    _require(isinstance(reasons, list) and all(reason in REASONS for reason in reasons)
             and len(set(reasons)) == len(reasons) and isinstance(values["complete"], bool)
             and values["complete"] != bool(reasons), "receipt completeness is inconsistent")
    _require(values["provider"] in PROVIDERS and values["generation"] >= 1, "receipt identity is invalid")
    _require(archive_id == f"{values['provider']}:{encode_component(values['conversation_id'])}",
             "receipt archive ID does not match its identity")
    _require(values["partial_tail_bytes"] == values["length"] - values["record_boundary"]
             and values["record_boundary"] <= values["length"], "receipt tail cursor is inconsistent")
    final, evidence = values["final"], None
    if final is not None:
        invalid = "receipt final evidence is invalid"
        _require(isinstance(final, dict) and set(final) == {"process_token", "exited_at"} and values["complete"],
                 invalid)
        try:
            evidence = FinalCaptureEvidence(
                values["agent_id"], values["provider"], values["conversation_id"], values["generation"],
                final["process_token"], datetime.fromisoformat(final["exited_at"]))
        except (ValueError, TypeError) as error:
            raise CaptureError("archive_integrity", invalid) from error
    del values["format"]
    values.update(incomplete_reasons=tuple(reasons), final=evidence)
    return CaptureReceipt(
        receipt_id=f"{archive_id}:{sequence}", record_sha256=hashlib.sha256(data).hexdigest(),
        predecessor_id=f"{archive_id}:{sequence - 1}" if sequence > 1 else None, **values)


def _decode_pointer(data, archive_id):
    value = _json(data, "latest pointer is not JSON")
    valid = isinstance(value, dict)
    if valid:
        sequence, digest = value.get("sequence"), value.get("receipt_sha256")
        valid = (type(sequence) is int and sequence >= 1 and HEX.fullmatch(str(digest)) and data == _line(
            {"format": POINTER_FORMAT, "archive_id": archive_id, "sequence": sequence, "receipt_sha256": digest}))
    _require(valid, "latest pointer is invalid")
    return sequence, digest


def _header(archive_id, agent_id, provider, conversation_id):
    return _line({"format": HEADER_FORMAT, "agent_id": agent_id, "provider": provider,
                  "conversation_id": conversation_id, "archive_id": archive_id})


def _decode_header(data, archive_id):
    value = _json(data, "lineage header is not JSON")
    _require(isinstance(value, dict)
             and data == _header(archive_id, *map(value.get, ("agent_id", "provider", "conversation_id"))),
             "lineage header is invalid")
    _require(archive_id == f"{value['provider']}:{encode_component(str(value['conversation_id']))}",
             "lineage header does not match its location")
    return value


def _relocation_name(previous):
    return f"relocation-{previous.sequence:012d}.json"


def _relocation(previous, path, device, inode, generation):
    return _line({"format": RELOCATION_FORMAT, "receipt_id": previous.receipt_id,
                  "receipt_sha256": previous.record_sha256, "length": previous.length,
                  "prefix_sha256": previous.prefix_sha256, "source_path": path, "source_device": device,
                  "source_inode": inode, "generation": generation})


def _permits(lineage, previous, path, device, inode, generation):
    raw = _files.read_small(lineage.fd, _relocation_name(previous), SMALL_LIMIT)
    if raw is None:
        return False
    try:
        minimum = json.loads(raw)["generation"]
        return (type(minimum) is int and previous.generation < minimum <= generation
                and raw == _relocation(previous, path, device, inode, minimum))
    except (ValueError, KeyError, TypeError):
        return False


def _index_bytes(receipt):
    return (receipt.index_entries if receipt else 0) * _providers.ENTRY_SIZE


class _Lineage:

    def __init__(self, stack, folder, archive_id):
        self.stack, self.fd, self.archive_id = stack, folder, archive_id
        self.children = {}

    def child(self, name, *, create=False):
        if name not in self.children:
            try:
                folder = _files.open_dir(self.fd, name, create)
            except FileNotFoundError:
                return None
            self.stack.callback(folder.close)
            self.children[name] = folder
        return self.children[name]


@dataclass
class _State:
    header: dict | None
    pointer: CaptureReceipt | None
    chain: list  # receipts whose digests to verify; the last one is the candidate
    ahead: bool  # a receipt is published beyond the pointer
    payload_size: int
    index_size: int

    @property
    def candidate(self):
        return self.chain[-1] if self.chain else None

    @property
    def committed(self):
        return self.candidate.length if self.candidate else 0


class _Staged:
    def __init__(self, directory, name, fd):
        self.directory, self.name, self.fd = directory, name, fd

    def discard(self):
        if self.fd != NO_FILE:
            os.close(self.fd)
            self.fd = NO_FILE
        _files.unlink_quietly(self.directory, self.name)


class _Scan:

    def __init__(self, binding, base):
        self.binding, self.bound = binding, base is not None
        self.start = base.record_boundary if base else 0
        self.scanner = _providers.FrameScanner(self.start)
        self.records, self.malformed = (base.records, base.malformed) if base else (0, 0)
        self.entries = bytearray()

    def feed(self, data):
        for frame in self.scanner.feed(data):
            if frame.kind == "json":
                self.bound = _providers.identify(self.binding, frame.value, self.bound)
                self.records += 1
            elif frame.kind in INDEX_KINDS.values():
                self.malformed += 1
                self.entries += _providers.pack_entry(frame)


def _records(stack, fd, scanner, position, end):
    while position < end:
        data = _files.pread_full(fd, min(CHUNK, end - position), position)
        if not data:
            stack.close()
            raise CaptureError("archive_integrity", "The payload ended inside a committed receipt")
        position += len(data)
        for frame in scanner.feed(data):
            yield RawRecord(**vars(frame))
    stack.close()
    start, size = scanner.pending()
    if size:
        yield RawRecord(start, size, "partial")


class RecordIterator:
    """Owns its descriptors: exhaust it, close() it or use it as a context manager."""

    def __init__(self, stack: ExitStack, payload_fd: int, receipt: CaptureReceipt, offset: int, end: int | None = None):
        end = receipt.length if end is None else min(end, receipt.length)
        self._stack = stack
        self._items = _records(stack, payload_fd, _providers.FrameScanner(offset), offset, end)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._items)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        self.close()

    def close(self) -> None:
        self._items.close()
        self._stack.close()


class TranscriptArchive:
    """Only capture and relocate_source write; the parent of ``archive_root`` must already exist."""

    _COPY_CHUNK = CHUNK

    def __init__(self, archive_root, *, clock: Callable[[], datetime] | None = None,
                 lock_timeout: float = DEFAULT_LOCK_TIMEOUT):
        self._root = absolute_path(archive_root, "archive_root")
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock_timeout = lock_timeout

    @property
    def archive_root(self):
        return self._root

    def _crash_point(self, name: str) -> None:
        """Overridden by subclasses to interrupt after a durable step."""

    def capture(self, binding: CaptureBinding, *,
                final_evidence: FinalCaptureEvidence | None = None) -> CaptureReceipt:
        self._require_binding(binding)
        if final_evidence is not None:
            if not isinstance(final_evidence, FinalCaptureEvidence):
                raise TypeError("final_evidence must be FinalCaptureEvidence")
            if any(getattr(final_evidence, name) != getattr(binding, name)
                   for name in ("agent_id", "provider", "conversation_id", "generation")):
                raise CaptureError("final_evidence_mismatch",
                                   "Final evidence names another agent, conversation or generation")
        self._check_fits(binding, final_evidence)
        with self._guarded(), self._open(binding.provider, encode_component(binding.conversation_id),
                                         create=True) as lineage, \
                _files.exclusive_lock(lineage.fd, LOCK, self._lock_timeout):
            return self._capture_locked(lineage, binding, final_evidence)

    def relocate_source(self, binding: CaptureBinding, *, expected: CaptureReceipt) -> CaptureReceipt:
        self._require_binding(binding)
        if not isinstance(expected, CaptureReceipt):
            raise TypeError("expected must be a CaptureReceipt")
        self._check_fits(binding, None)
        with self._guarded(), self._open(binding.provider, encode_component(binding.conversation_id),
                                         create=False) as lineage, \
                _files.exclusive_lock(lineage.fd, LOCK, self._lock_timeout):
            self._authorize(lineage, binding, expected)
            return self._capture_locked(lineage, binding, None)

    def latest(self, binding: CaptureBinding) -> CaptureReceipt | None:
        self._require_binding(binding)
        with self._reading(binding.provider, encode_component(binding.conversation_id)) as lineage:
            if lineage is None:
                return None
            header = self._read_header(lineage)
            if header is None:
                _require(self._pointer(lineage) is None, "The lineage header is missing")
                return None
            self._check_identity(header, binding)
            return self._committed(lineage)

    def load_receipt(self, receipt_id: str) -> CaptureReceipt:
        match = _RECEIPT_ID.fullmatch(receipt_id) if isinstance(receipt_id, str) else None
        try:
            if match is None:
                raise ValueError
            decode_component(match[2])
        except ValueError:
            raise ValueError("receipt_id is not a receipt ID") from None
        with self._reading(match[1], match[2]) as lineage:
            if lineage is None:
                raise CaptureError("not_found", "No such archive")
            return self._load_committed(lineage, int(match[3]))

    def read_raw(self, receipt: CaptureReceipt | str, *, offset: int, limit: int) -> RawRange:
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 0 < limit <= MAX_READ_BYTES:
            raise ValueError(f"offset must be nonnegative and limit between 1 and {MAX_READ_BYTES}")
        committed = self._resolve(receipt)
        if offset > committed.length:
            raise ValueError("offset is beyond the receipt's committed boundary")
        with ExitStack() as stack:
            payload = self._open_verified_payload(stack, committed)
            data = _files.pread_full(payload, min(limit, committed.length - offset), offset)
        end = offset + len(data)
        return RawRange(committed.receipt_id, data, offset, end if end < committed.length else None, committed.length)

    def iter_records(self, receipt: CaptureReceipt | str, *, offset: int = 0,
                     end: int | None = None) -> RecordIterator:
        """``offset`` must be a record boundary; no byte at or after ``end`` is read."""
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        if end is not None and (type(end) is not int or end < offset):
            raise ValueError("end must be an integer at or after offset")
        committed = self._resolve(receipt)
        if offset > committed.length:
            raise ValueError("offset is beyond the receipt's committed boundary")
        stack = ExitStack()
        try:
            payload = self._open_verified_payload(stack, committed)
            if offset and _files.pread_full(payload, 1, offset - 1) != b"\n":
                raise ValueError("offset is not a record boundary")
        except BaseException:
            stack.close()
            raise
        return RecordIterator(stack, payload, committed, offset, end)

    def index_entries(self, receipt: CaptureReceipt | str, *, start: int = 0,
                      limit: int = 1024) -> tuple[IndexEntry, ...]:
        if type(start) is not int or start < 0 or type(limit) is not int or not 0 < limit <= 65536:
            raise ValueError("start must be nonnegative and limit between 1 and 65536")
        committed = self._resolve(receipt)
        size = _index_bytes(committed)
        if not size:
            return ()
        with self._reading(committed.provider, encode_component(committed.conversation_id)) as lineage:
            _require(lineage is not None, "The archive disappeared")
            try:
                index = _files.open_regular(lineage.fd, INDEX)
            except FileNotFoundError:
                raise CaptureError("archive_integrity", "The record index is missing") from None
            try:
                self._stream(index, size, [(size, committed.index_sha256)])
                count = max(min(limit, committed.index_entries - start), 0)
                data = _files.pread_full(index, count * _providers.ENTRY_SIZE, start * _providers.ENTRY_SIZE)
            finally:
                os.close(index)
        return tuple(IndexEntry(*entry) for entry in _providers.unpack_entries(data))

    @contextmanager
    def _guarded(self):
        try:
            yield
        except _files.UnsafePath as error:
            raise CaptureError("unsafe_path", f"Archive path is unsafe: {error}") from error
        except OSError as error:
            raise _io_error(error) from error

    @contextmanager
    def _open(self, provider, encoded, *, create):
        with ExitStack() as stack:
            try:
                folder = _files.open_directory_chain(self._root, create)
            except FileNotFoundError:
                if create:
                    raise CaptureError("archive_root_missing",
                                       "The archive root's parent directory does not exist") from None
                raise
            stack.callback(folder.close)
            for name in (provider, encoded):
                folder = _files.open_dir(folder, name, create)
                stack.callback(folder.close)
            yield _Lineage(stack, folder, f"{provider}:{encoded}")

    @contextmanager
    def _reading(self, provider, encoded):
        """Yields None for an absent lineage; creates nothing."""
        with self._guarded(), ExitStack() as stack:
            try:
                lineage = stack.enter_context(self._open(provider, encoded, create=False))
            except FileNotFoundError:
                lineage = None
            yield lineage

    @staticmethod
    def _require_binding(binding):
        if not isinstance(binding, CaptureBinding):
            raise TypeError("binding must be a CaptureBinding")

    def _read_header(self, lineage):
        data = _files.read_small(lineage.fd, HEADER, SMALL_LIMIT)
        return None if data is None else _decode_header(data, lineage.archive_id)

    @staticmethod
    def _check_identity(header, binding):
        if header["agent_id"] != binding.agent_id:
            raise CaptureError("agent_mismatch", "This archive lineage belongs to another agent")
        _require((header["provider"], header["conversation_id"]) == (binding.provider, binding.conversation_id),
                 "The lineage header names another conversation")

    def _receipt(self, lineage, sequence):
        receipts = lineage.child(RECEIPTS)
        if receipts is None:
            return None
        try:
            with _files.opened(receipts, f"{sequence:012d}.rcpt") as fd:
                data = _files.pread_full(fd, RECORD_SIZE + 1, 0)
        except FileNotFoundError:
            return None
        try:
            return _decode_receipt(data, lineage.archive_id, sequence)
        except CaptureError as error:
            raise CaptureError("archive_integrity", f"Receipt {sequence}: {error}") from error

    def _pointer(self, lineage):
        data = _files.read_small(lineage.fd, POINTER, SMALL_LIMIT)
        return None if data is None else _decode_pointer(data, lineage.archive_id)

    def _committed(self, lineage):
        pointer = self._pointer(lineage)
        if pointer is None:
            return None
        receipt = self._receipt(lineage, pointer[0])
        _require(receipt is not None and receipt.record_sha256 == pointer[1],
                 "The latest pointer does not match its receipt")
        return receipt

    def _load_committed(self, lineage, sequence):
        head = self._committed(lineage)
        receipt = self._receipt(lineage, sequence)
        if head is None or sequence > head.sequence:
            if receipt is None:
                raise CaptureError("not_found", "No such receipt")
            raise CaptureError("receipt_uncommitted",
                               "That receipt is published but not committed by the latest pointer")
        _require(receipt is not None, "A committed receipt is missing")
        if sequence < head.sequence:
            following = self._receipt(lineage, sequence + 1)
            _require(following is not None and following.predecessor_sha256 == receipt.record_sha256,
                     "A committed receipt does not match its successor's citation")
        return receipt

    def _resolve(self, receipt):
        if not isinstance(receipt, CaptureReceipt):
            return self.load_receipt(receipt)
        loaded = self.load_receipt(receipt.receipt_id)
        if loaded != receipt:
            raise CaptureError("receipt_mismatch", "The receipt value differs from the committed receipt")
        return loaded

    def _open_verified_payload(self, stack, receipt):
        with self._guarded():
            lineage = stack.enter_context(
                self._open(receipt.provider, encode_component(receipt.conversation_id), create=False))
            try:
                fd = _files.open_regular(lineage.fd, PAYLOAD)
            except FileNotFoundError:
                raise CaptureError("archive_integrity", "The archive payload is missing") from None
            stack.callback(os.close, fd)
            self._stream(fd, receipt.length, [(receipt.length, receipt.prefix_sha256)], lineage=lineage.archive_id)
        return fd

    def _stream(self, fd, total, checkpoints, source=None, *, lineage=None,
                fresh=False):
        """Hash ``fd[:total]``, checking each (length, digest) checkpoint.

        Returns (hash state, length agreeing with ``source``). ``lineage`` lets the pass resume from PROOFS
        unless ``fresh``; the state is None when ``total`` is below the proven length.
        """
        expected = {}
        for length, digest in checkpoints:
            _require(expected.setdefault(length, digest) == digest,
                     "Receipts disagree about the digest of one prefix length")
        key = identity = proof = None
        if lineage is not None and fd != NO_FILE:
            info = os.fstat(fd)
            key, identity = (self._root, lineage), (info.st_dev, info.st_ino)
            if not fresh:
                proof = PROOFS.resume(key, identity, info.st_size)
            if proof and (source is not None and proof.length > total or any(
                    length <= proof.length and proof.marks.get(length) != digest
                    for length, digest in expected.items())):
                proof = None
        proven = proof.length if proof else 0
        hasher = proof.hasher if proof else hashlib.sha256()
        position = 0 if source is not None else min(proven, total)
        agreed, marks = None, {}
        try:
            for stop in sorted({*expected, total}):
                _require(stop <= total, "A receipt extends beyond the stored bytes")
                while position < stop:
                    # Past a divergence only the checkpoints still matter.
                    if agreed is not None and position >= max(expected, default=0):
                        return hasher, agreed
                    size = min(CHUNK, stop - position, proven - position if position < proven else CHUNK)
                    data = _files.pread_full(fd, size, position)
                    _require(len(data) == size, "The stored bytes are shorter than their receipts")
                    if position >= proven:
                        hasher.update(data)
                    if source is not None and agreed is None:
                        other = _files.pread_full(source, size, position)
                        if other != data:
                            agreed = position + len(os.path.commonprefix((data, other)))
                    position += size
                if stop > proven or proof is None:
                    marks[stop] = hasher.hexdigest()
                    _require(expected.get(stop, marks[stop]) == marks[stop],
                             f"The stored bytes do not match the receipt digest at {stop}")
        except CaptureError:
            if key:
                PROOFS.forget(key)
            raise
        if total < proven:
            return None, total
        if key:
            PROOFS.record(key, identity, total, hasher, marks, continued=proof)
        return hasher, total if agreed is None else agreed

    @staticmethod
    def _check_link(lineage, header, previous, current):
        def check(condition, problem):
            _require(condition, f"Receipt {current.sequence}: {problem}")

        check(all(getattr(current, name) == header[name] for name in ("agent_id", "provider", "conversation_id")),
              "identity differs from the lineage header")
        check(current.malformed == current.index_entries, "index entry count differs from the malformed count")
        check(current.appended == current.length - (previous.length if previous else 0),
              "appended bytes differ from the committed length change")
        if previous is None:
            return
        check(current.predecessor_sha256 == previous.record_sha256,
              "predecessor citation does not match the previous record")
        check(all(getattr(current, name) >= getattr(previous, name)
                  for name in ("length", "records", "malformed", "record_boundary")),
              "committed progress moves backwards")
        check(current.workspace == previous.workspace, "workspace changed within a lineage")
        # Devices are not compared: their numbers can change across a restart.
        check((current.source_path, current.source_inode) == (previous.source_path, previous.source_inode)
              or _permits(lineage, previous, current.source_path, current.source_device, current.source_inode,
                          current.generation), "source binding changed within a lineage")

    def _load_state(self, lineage, header):
        payload_size, index_size = (_files.file_size(lineage.fd, name) for name in (PAYLOAD, INDEX))
        has_pointer = self._pointer(lineage) is not None
        if header is None:
            _require(not (has_pointer or payload_size or index_size or lineage.child(RECEIPTS) is not None),
                     "The lineage header is missing")
            return _State(None, None, [], False, 0, 0)
        pointer = self._committed(lineage) if has_pointer else None
        head = pointer.sequence if pointer else 0
        ahead = []
        while receipt := self._receipt(lineage, head + len(ahead) + 1):
            ahead.append(receipt)
        chain = [pointer] if pointer else []
        if ahead:
            # A crashed writer or a lost pointer: validate the complete chain before adopting it.
            chain = []
            for number in range(1, head + 1):
                chain.append(self._receipt(lineage, number))
                _require(chain[-1] is not None, f"Receipt {number} is missing from the chain")
            chain += ahead
            for previous, current in zip([None, *chain], chain):
                self._check_link(lineage, header, previous, current)
        elif pointer:
            previous = self._receipt(lineage, head - 1) if head > 1 else None
            _require(head <= 1 or previous is not None, "The receipt before the latest is missing")
            self._check_link(lineage, header, previous, pointer)
        return _State(header, pointer, chain, bool(ahead), payload_size, index_size)

    def _check_fits(self, binding, final):
        """Refuses before any write a binding whose largest possible receipt does not fit."""
        counters = dict.fromkeys(_INT_FIELDS[1:], (1 << 64) - 1)
        fields = _fields(binding, final, sequence=999999999999, predecessor_sha256="f" * 64, observed_at="x" * 27,
                         prefix_sha256="f" * 64, index_sha256="f" * 64, **counters)
        if len(_seal(_canonical(fields))) != RECORD_SIZE:
            raise CaptureError("receipt_too_large",
                               "The binding's identifiers and paths do not fit one fixed-size receipt")

    def _authorize(self, lineage, binding, expected):
        header = self._read_header(lineage)
        if header is None:
            raise CaptureError("not_found", "There is no archived conversation to relocate")
        self._check_identity(header, binding)
        state = self._load_state(lineage, header)
        previous = state.pointer
        if previous is None or previous != expected:
            raise CaptureError("receipt_mismatch",
                               "The archive advanced; inspect its latest receipt before relocating")
        if binding.workspace != previous.workspace:
            raise CaptureError("workspace_mismatch", "Source relocation cannot change the registered workspace")
        if binding.generation <= previous.generation:
            raise CaptureError("invalid_binding", "Relocation requires a later verified native session generation")
        if state.ahead or state.payload_size != previous.length or state.index_size != _index_bytes(previous):
            raise CaptureError("unresolved_tail", "Recover the outstanding capture before relocating its source")
        with ExitStack() as stack:
            source = _files.Source(binding.source_path)
            stack.callback(source.close)
            first = source.stat()
            payload = self._existing(stack, lineage, PAYLOAD)
            _, agreed = self._stream(payload, previous.length, [(previous.length, previous.prefix_sha256)], source.fd)
            if agreed != previous.length:
                raise CaptureError("source_prefix_changed",
                                   "The copied transcript does not contain the entire archived prefix")
            self._verify_index(self._existing(stack, lineage, INDEX), state)
            last = source.stat()
            if source.path_identity() != (first.st_dev, first.st_ino) or last.st_size < first.st_size:
                raise CaptureError("source_changed", "The copied transcript changed during verification",
                                   retryable=True)
            raw = _relocation(previous, binding.source_path, first.st_dev, first.st_ino, binding.generation)
            if len(raw) > SMALL_LIMIT:
                raise CaptureError("receipt_too_large", "Source relocation evidence exceeds its bound")
            name = _relocation_name(previous)
            existing = _files.read_small(lineage.fd, name, SMALL_LIMIT)
            if existing is None:
                temporary = _files.stage_temporary(lineage.fd, raw)
                _files.publish_immutable(lineage.fd, temporary, lineage.fd, name)
            elif existing != raw:
                raise CaptureError("relocation_conflict", "This receipt already has a different source relocation")

    def _capture_locked(self, lineage, binding,
                        final):
        header = self._read_header(lineage)
        if header is not None:
            self._check_identity(header, binding)  # before any error could carry another agent's receipt
        state = None
        try:
            state = self._load_state(lineage, header)
            _files.remove_files(lineage.fd, _files.TEMP_PREFIX)
            staging = lineage.child(STAGING, create=True)
            if state.payload_size == state.committed:
                _files.remove_files(staging)
            return self._advance(lineage, binding, final, state, staging)
        except (CaptureError, OSError) as error:
            latest = state.pointer if state else None
            if state is None and getattr(error, "latest", None) is None:
                try:
                    latest = self._committed(lineage)
                except CaptureError:
                    pass
            if isinstance(error, OSError):
                raise _io_error(error, latest) from error
            error.latest = error.latest or latest
            raise

    def _advance(self, lineage, binding, final,
                 state, staging):
        candidate = state.candidate
        if candidate and candidate.workspace != binding.workspace:
            raise CaptureError("workspace_mismatch", "The binding's workspace differs from the archive lineage's")
        committed, payload_size = state.committed, state.payload_size
        _require(payload_size >= committed, "The payload is shorter than the newest receipt")
        try:
            source = _files.Source(binding.source_path)
        except _files.UnsafePath as error:
            raise CaptureError("unsafe_path", f"Transcript source is unsafe: {error}") from error
        except FileNotFoundError:
            raise CaptureError("source_unavailable", "The transcript source does not exist", retryable=True) from None
        with ExitStack() as stack:
            stack.callback(source.close)
            first = source.stat()
            if candidate:
                moved = candidate.source_path != binding.source_path
                replaced = not file_identity.matches(
                    {"device": candidate.source_device, "inode": candidate.source_inode},
                    {"device": first.st_dev, "inode": first.st_ino}, private_files.stat_folder(source.parent).st_dev)
                if (moved or replaced) and not _permits(
                        lineage, candidate, binding.source_path, first.st_dev, first.st_ino, binding.generation):
                    raise CaptureError("source_path_changed" if moved else "source_replaced",
                                       "The transcript source differs from the archive lineage's verified binding")
            payload = self._existing(stack, lineage, PAYLOAD)
            hasher, agreed = self._stream(
                payload, payload_size, [(r.length, r.prefix_sha256) for r in state.chain], source.fd,
                lineage=lineage.archive_id, fresh=final is not None)
            if agreed < committed:
                if first.st_size < committed:
                    raise CaptureError("source_shrunk", "The transcript source is shorter than the archived prefix")
                raise CaptureError("source_prefix_changed",
                                   "The transcript source no longer contains the archived prefix")
            index = self._existing(stack, lineage, INDEX)
            index_hasher = self._verify_index(index, state)
            if state.ahead:
                self._publish_pointer(lineage, candidate)
                state.pointer, state.ahead = candidate, False
            if payload_size > committed and agreed < payload_size:
                raise CaptureError("unresolved_tail",
                                   "The payload has uncommitted bytes the transcript source cannot confirm",
                                   latest=candidate)

            observed = max(first.st_size, payload_size)
            scan = _Scan(binding, candidate)
            self._reframe(scan, payload, candidate, payload_size)
            staged = None
            try:
                if observed > payload_size:
                    staged = self._stage_suffix(staging, source, payload_size, observed, hasher, scan)
                self._crash_point("suffix_read")
                last = source.stat()
                if source.path_identity() != (first.st_dev, first.st_ino):
                    raise CaptureError("source_replaced", "The transcript source path was replaced during capture",
                                       retryable=True)
                if last.st_size < observed:
                    raise CaptureError("source_changed", "The transcript source shrank during capture", retryable=True)
                if staged and not all(
                        _files.pread_full(staged.fd, min(CHUNK, observed - at), at - payload_size)
                        == _files.pread_full(source.fd, min(CHUNK, observed - at), at)
                        for at in range(payload_size, observed, CHUNK)):
                    raise CaptureError("source_changed", "The transcript source changed during capture",
                                       retryable=True)
                if not scan.bound:
                    raise CaptureError("no_identity_evidence",
                                       "The transcript has no complete matching session/workspace evidence",
                                       retryable=True)
                self._crash_point("staged")

                stable = (last.st_size, last.st_mtime_ns) == (first.st_size, first.st_mtime_ns)
                boundary, tail = scan.scanner.pending()
                final = final if stable else None
                reasons = ([REASON_PARTIAL_TAIL] if tail and not final else []) + ([] if stable else [REASON_UNSTABLE])
                added = observed - committed
                if not added and not self._new_evidence(candidate, binding, final, not reasons):
                    if staged:
                        staged.discard()
                    return candidate

                if state.header is None:
                    self._ensure_header(lineage, binding)
                if staged:
                    if payload == NO_FILE:
                        payload = self._create(lineage, PAYLOAD, stack)
                    self._append(payload, staged.fd, payload_size)
                if added:
                    os.fsync(payload)  # also for bytes a crashed writer left
                self._crash_point("payload_appended")
                entries = bytes(scan.entries)
                if entries and index == NO_FILE:
                    index = self._create(lineage, INDEX, stack)
                if self._append_index(index, state, entries):
                    self._crash_point("index_appended")
                if payload_size > committed or state.index_size > _index_bytes(candidate):
                    private_files.sync_folder(lineage.fd)
                index_hasher.update(entries)
                receipt = self._publish_receipt(lineage, staging, _fields(
                    binding, final, reasons, sequence=(candidate.sequence if candidate else 0) + 1,
                    predecessor_sha256=candidate.record_sha256 if candidate else None, source_device=first.st_dev,
                    source_inode=first.st_ino, observed_at=_timestamp(self._clock()), source_size=first.st_size,
                    source_size_end=last.st_size, length=observed, prefix_sha256=hasher.hexdigest(), appended=added,
                    records=scan.records, malformed=scan.malformed, record_boundary=boundary, partial_tail_bytes=tail,
                    index_entries=scan.malformed, index_sha256=index_hasher.hexdigest()))
                self._publish_pointer(lineage, receipt)
                if staged:
                    staged.discard()
                _files.remove_files(staging)
                return receipt
            except (CaptureError, OSError):
                if staged:
                    staged.discard()
                raise

    @staticmethod
    def _reframe(scan, payload, candidate, payload_size):
        """Scans the stored bytes after the claimed record boundary, checking the claim against them."""
        if candidate and scan.start:
            _require(_files.pread_full(payload, 1, scan.start - 1) == b"\n",
                     "The newest receipt's record boundary is not a record boundary")
        committed = candidate.length if candidate else 0
        position = scan.start
        while position < payload_size:
            stop = committed if position < committed else payload_size
            data = _files.pread_full(payload, min(CHUNK, stop - position), position)
            scan.feed(data)
            position += len(data)
            _require(position != committed or scan.scanner.pending() == (scan.start, committed - scan.start),
                     "The newest receipt's tail cursor does not match the stored bytes")

    @staticmethod
    def _new_evidence(candidate, binding, final,
                      complete):
        changed = final is not None and candidate.final != final
        if changed and candidate.final is not None and candidate.generation == binding.generation:
            raise CaptureError("final_evidence_conflict",
                               "Different final evidence was already recorded for this generation")
        return binding.generation != candidate.generation or changed or complete and not candidate.complete

    @staticmethod
    def _existing(stack, lineage, name, flags=os.O_RDWR):
        """NO_FILE when the file has not been created."""
        try:
            fd = _files.open_regular(lineage.fd, name, flags)
        except FileNotFoundError:
            return NO_FILE
        stack.callback(os.close, fd)
        return fd

    def _create(self, lineage, name, stack):
        fd = self._existing(stack, lineage, name, os.O_RDWR | os.O_CREAT)
        private_files.sync_folder(lineage.fd)
        return fd

    def _verify_index(self, index, state):
        committed = _index_bytes(state.candidate)
        _require(state.index_size >= committed, "The record index is shorter than the newest receipt")
        _require(state.index_size <= committed or state.payload_size != state.committed,
                 "The record index is ahead of the payload")
        return self._stream(index, committed, [(_index_bytes(r), r.index_sha256) for r in state.chain])[0]

    def _stage_suffix(self, staging, source, start, stop, hasher, scan):
        name = f"{os.urandom(8).hex()}.suffix"
        staged = _Staged(staging, name,
                         private_files.open_entry(staging, name, os.O_RDWR | os.O_CREAT | os.O_EXCL, mode=0o600))
        try:
            position = start
            while position < stop:
                data = _files.pread_full(source.fd, min(CHUNK, stop - position), position)
                if not data:
                    raise CaptureError("source_changed", "The transcript source shrank during capture", retryable=True)
                _files.pwrite_full(staged.fd, data, position - start)
                hasher.update(data)
                scan.feed(data)
                position += len(data)
        except BaseException:
            staged.discard()
            raise
        return staged

    def _append(self, payload, staged, offset):
        _require(os.fstat(payload).st_size == offset, "The payload changed size while the archive lock was held")
        position, end = 0, os.fstat(staged).st_size
        while position < end:
            data = _files.pread_full(staged, min(self._COPY_CHUNK, end - position), position)
            _files.pwrite_full(payload, data, offset + position)
            position += len(data)
            self._crash_point("payload_chunk")

    @staticmethod
    def _append_index(index, state, entries):
        """Entries already present beyond the receipt must equal the start of the new ones."""
        if index == NO_FILE:
            return False
        committed = _index_bytes(state.candidate)
        present = os.fstat(index).st_size - committed
        _require(present <= len(entries) and _files.pread_full(index, present, committed) == entries[:present],
                 "The record index holds entries the payload does not confirm")
        if not entries:
            return False
        _files.pwrite_full(index, entries[present:], committed + present)
        os.fsync(index)
        return True

    def _ensure_header(self, lineage, binding):
        temporary = _files.stage_temporary(lineage.fd, _header(
            binding.archive_id, binding.agent_id, binding.provider, binding.conversation_id))
        try:
            _files.publish_immutable(lineage.fd, temporary, lineage.fd, HEADER)
        except FileExistsError:
            self._check_identity(self._read_header(lineage), binding)

    def _publish_receipt(self, lineage, staging, fields):
        data = _seal(_canonical(fields))
        receipts = lineage.child(RECEIPTS, create=True)
        temporary = _files.stage_temporary(staging, data)
        self._crash_point("receipt_temp")
        try:
            _files.publish_immutable(staging, temporary, receipts, f"{fields['sequence']:012d}.rcpt")
        except FileExistsError:
            raise CaptureError("archive_integrity", "A receipt with this number already exists unadopted") from None
        self._crash_point("receipt_published")
        return _decode_receipt(data, fields["archive_id"], fields["sequence"])

    def _publish_pointer(self, lineage, receipt):
        temporary = _files.stage_temporary(lineage.fd, _line(
            {"format": POINTER_FORMAT, "archive_id": receipt.archive_id, "sequence": receipt.sequence,
             "receipt_sha256": receipt.record_sha256}))
        self._crash_point("pointer_temp")
        _files.replace_atomic(lineage.fd, temporary, POINTER)
        self._crash_point("pointer_published")
