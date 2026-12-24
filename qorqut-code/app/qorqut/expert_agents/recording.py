"""Every conversation of an expert session is recorded, as Ordubashy's own conversations are.

A Claude Code or Codex conversation started in ``<operations>/expert-agents`` or in any folder below it belongs to this
installation's expert sessions, whatever started it — the Expert chat, a terminal, the Claude app, Remote Control — and
whether its turn ended, its host is open or its row is archived. ``Recorder.step`` finds them with ``found.py`` and keeps
each one in ``<operations>/expert-agents/transcripts/<provider>/<conversation id>/`` through ``native_archive``, the same
archive that keeps Ordubashy's transcripts: ``payload.raw`` is the client's own bytes, appended as the conversation grows,
with receipts that say exactly what was captured. Nothing here reaches the database, ``native_captures``,
``native_sessions`` or the Trace, so neither the Learning Applier nor the Watcher can see these conversations.

The archive's owner is the fixed id ``AGENT_ID``: one lineage per conversation names it, and a lineage that named another
owner could not be captured again, so this value never changes.

``info.json`` beside ``payload.raw`` says what the conversation is, and is written only when what it says changed:
``conversation_id``, ``client`` (``claude-code`` or ``codex``), ``expert_type`` (the class whose folder holds it, or
``null`` for the main folder), ``session_id`` and ``session_name`` (its row's, ``null`` when there is none),
``work_folder`` (the folder the client ran in), ``first_message_at`` and ``last_message_at``, and ``made_with``: the
stretches that made the replies, in order. Each stretch has ``provider``, ``model``, ``effort`` and ``account`` where the
client's own records say them, its ``first_at`` and ``last_at``, and ``replies``, and a switch of model or effort starts a
new one. Those fields are the client's records' own words, read as ``trace/transcripts.py`` reads them (``client_record``,
``made_with``).

A step costs one ``stat`` per unchanged conversation and reads nothing. One that keeps growing is captured at most every
``THROTTLE_SECONDS``, and once more after it goes quiet, so its last message reaches the archive without waiting for the end
of anything. One conversation that cannot be recorded is logged by its code, left for a pause that doubles while it keeps
failing, and never stops the others. The step runs on its own service thread, started and stopped with the other expert
parts, so a first run over a folder that already holds hundreds of megabytes delays neither chat, nor the session list, nor
the service's start.

``homes`` is an argument, never discovered here: a test gives its own temporary folders and no ``~/.claude*`` or ``~/.codex``
is ever read.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import stat
import threading
import time

from qorqut.atomic_write import atomic_write
from qorqut.native_archive import CaptureBinding, CaptureError, TranscriptArchive
from qorqut.native_archive._types import encode_component

from . import found as found_module

LOG = logging.getLogger(__name__)

# The archive's owner for every conversation of the folder: a fixed id, which a later run must name again to read a lineage.
AGENT_ID = "expert-agents"
TRANSCRIPTS = "transcripts"     # below <operations>/expert-agents, beside the sessions' work folders
INFO_FILE = "info.json"         # beside payload.raw, in the conversation's own archive folder
# A conversation is one lineage: nothing here counts a client's process generations.
GENERATION = 1
# How the clients are named in info.json; the store and the archive name them by provider.
CLIENT_NAMES = {"claude": "claude-code", "codex": "codex"}
INTERVAL = 5.0                  # seconds between two steps of the service thread
THROTTLE_SECONDS = 30.0         # a conversation that keeps growing is captured at most this often
RETRY_SECONDS = 30.0            # a conversation that failed is tried again after this pause, doubled per failure
RETRY_LIMIT_SECONDS = 900.0
INFO_LIMIT = 4 * 1024 * 1024    # the note beside a payload is a few kilobytes


@dataclass
class _Recorded:
    """What this process keeps of one conversation between visits: nothing is read while the file does not change."""

    stamp: tuple | None = None        # (size, modification time, file number) of the transcript at the last visit
    captured_size: int = 0            # the bytes the archive holds of it, as the newest receipt states them
    captured_at: float | None = None  # when it was last captured, on this process's own clock
    parsed_to: int | None = None      # the record boundary whose records the stretches below already hold
    run: dict = field(default_factory=dict)   # what the client's records last said the replies are made with
    stretches: list = field(default_factory=list)
    reply_id: str | None = None       # the client's id of the last reply counted: Claude Code writes one in several records
    first_at: str | None = None
    last_at: str | None = None
    stored: bytes | None = None       # info.json as it was read here, or as it was last written
    document: dict | None = None      # the same, as a value: what a row that cannot be read is answered with
    adopted: bool = False             # whether info.json was looked for already (looked for once per conversation)
    failure: str | None = None        # the code of the last failure, and what it waits for
    failed_at: float | None = None
    failures: int = 0
    warned: str | None = None         # the code last written to the log: one line per fault, not one every step


class RecordedConversations(found_module.FoundConversations):
    """The finder over every conversation a first run must bring in, not only the ones Codex keeps in recent days.

    Everything else is the finder's own: its homes, its reading of one file's head and tail once per change, and its rule
    that only a conversation started in the folder or below it counts."""

    def _codex_files(self, home) -> list:
        """Every rollout file of that Codex home, in every day folder, oldest first."""
        found = []
        for day in _codex_day_folders(Path(home.path) / found_module.CODEX_SESSIONS):
            found.extend(path for path in found_module._jsonl_files(day)
                         if path.name.startswith(found_module.ROLLOUT_PREFIX))
        return found


class Recorder:
    """The step that keeps every expert conversation, and the service thread it runs on.

    ``root`` is ``<operations>/expert-agents``; ``homes`` answers the client homes to read (the finder's own when it is not
    given) and ``rows`` answers the session store's rows, which name the conversation's expert type and name. Both are
    injected, so this module reads no client home of its own and knows nothing of the store besides the rows it is given.
    ``archive_factory`` builds the archive from its root (``TranscriptArchive`` when it is not given)."""

    def __init__(self, root, *, homes=None, rows=None, archive_factory=None, clock=None, interval=INTERVAL):
        self.root = Path(root)
        self.archive_root = self.root / TRANSCRIPTS
        self._found = RecordedConversations(self.root, homes=homes)
        self._rows = rows
        self._archive_factory = archive_factory or TranscriptArchive
        self._clock = clock or time.monotonic
        self._archive = None
        self._state: dict = {}
        self._warned: set = set()
        self.interval = interval
        self._stop = threading.Event()
        self._thread = None

    # -- the service thread --------------------------------------------------------------------------------------------

    def start(self) -> None:
        """Run one step at once and then every ``interval`` seconds: what exists already comes in on the first run.
        Idempotent, as the other service threads are."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="qorqut-expert-recording", daemon=True)
        self._thread.start()

    def stop(self, timeout=5) -> None:
        """Stop the step: the conversation being captured is finished and no other one is started. A first run over a
        large folder may still be at work when the wait is over; it holds nothing the service must wait for."""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is None:
            return
        thread.join(timeout)
        if thread.is_alive():
            LOG.warning("The expert conversations are still being recorded after %.0f seconds", timeout)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:  # noqa: BLE001 - one failed step never ends the service thread
                LOG.exception("Recording the expert conversations failed")
            self._stop.wait(self.interval)

    # -- one step ------------------------------------------------------------------------------------------------------

    def step(self) -> None:
        """Capture every conversation that changed below ``root``, and write the note of each one that changed."""
        self._archive = self._archive_factory(str(self.archive_root))
        now, rows = self._clock(), self._known_rows()
        try:
            conversations = self._found.scan()
        except Exception as error:  # noqa: BLE001 - one unreadable home or file is skipped by the scan already
            self._fault("scan", error)
            return
        for conversation in conversations:
            if self._stop.is_set():
                return
            try:
                self._one(conversation, rows.get((conversation.client, conversation.conversation_id)), now)
            except Exception:  # noqa: BLE001 - one conversation never stops the others
                LOG.exception("The expert conversation %s could not be recorded", conversation.conversation_id)

    def _known_rows(self) -> dict:
        """The stored row of each conversation, by its client and id: the expert type and name ``info.json`` names."""
        if self._rows is None:
            return {}
        try:
            rows = self._rows() or ()
        except Exception as error:  # noqa: BLE001 - the conversations are kept all the same, without their row
            self._fault("rows", error)
            return {}
        found = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("conversation_id"), str) or not row["conversation_id"]:
                continue
            client = row.get("client") or row.get("provider")
            found[(client, row["conversation_id"])] = row
        return found

    def _one(self, conversation, row, now) -> None:
        """One conversation: capture it when it is due, then write the note beside its payload when that changed."""
        key = (conversation.client, conversation.conversation_id)
        state = self._state.setdefault(key, _Recorded())
        self._adopt(conversation, state)
        stamp = _stamp(conversation.path)
        if stamp is None:
            return                                    # the file is gone: nothing changed and nothing is written
        if self._due(state, stamp, now):
            receipt = self._capture(conversation, state)
            if receipt is not None:
                self._record(conversation, state, receipt)
        state.stamp = stamp
        self._write_info(conversation, row, state)

    def _due(self, state, stamp, now) -> bool:
        """Whether the conversation is captured now: the first visit, a change after the throttle, or the last bytes of a
        conversation that went quiet, and nothing while a failure is waiting for its pause."""
        failed_at = now if state.failed_at is None else state.failed_at
        if state.failure is not None and now - failed_at < _pause(state.failures):
            return False
        if state.stamp is None or state.captured_at is None:
            return True
        if stamp == state.stamp:
            return state.captured_size != stamp[0]     # quiet, with bytes the archive does not hold yet
        return now - state.captured_at >= THROTTLE_SECONDS

    # -- the archive ---------------------------------------------------------------------------------------------------

    def _capture(self, conversation, state):
        """Capture the conversation's new bytes, or answer ``None`` after logging why they are not in the archive yet."""
        key = (conversation.client, conversation.conversation_id)
        try:
            binding = CaptureBinding(AGENT_ID, conversation.client, conversation.conversation_id, GENERATION,
                                     conversation.cwd, conversation.path)
            receipt = self._archive.capture(binding)
        except CaptureError as error:
            self._failed(state, key, error.code, error)
            return None
        except (ValueError, TypeError) as error:                        # a conversation that cannot be a binding
            self._failed(state, key, "invalid_binding", error)
            return None
        except OSError as error:
            self._failed(state, key, "io_error", error)
            return None
        state.failure, state.failures, state.warned = None, 0, None
        if receipt.length < state.captured_size:
            # The archive of this conversation was started again below this process's feet: its records are read anew.
            state.parsed_to, state.stretches, state.run, state.first_at, state.last_at = None, [], {}, None, None
        state.captured_size, state.captured_at = receipt.length, self._clock()
        self._tool_results(conversation)
        return receipt

    def _tool_results(self, conversation) -> None:
        """The tool results Claude Code moved out of the transcript, beside the archived payload, as Ordubashy's are."""
        try:
            from qorqut.native_chat.captures import archive_tool_results
            archive_tool_results(str(self.archive_root), {"provider": conversation.client,
                                                          "transcript_path": conversation.path,
                                                          "conversation_id": conversation.conversation_id})
        except Exception:  # noqa: BLE001 - the transcript is already durable; the next capture tries again
            LOG.debug("Archiving the tool results of an expert conversation was deferred", exc_info=True)

    def _failed(self, state, key, code, detail) -> None:
        """One conversation that could not be recorded: its own code in the log, and a pause that doubles while it lasts."""
        state.failure, state.failed_at = code, self._clock()
        state.failures += 1
        if state.warned != code:
            state.warned = code
            LOG.warning("The expert conversation %s is not in the archive (%s); it is tried again in %d seconds: %s",
                        key[1], code, _pause(state.failures), detail)

    # -- the note beside the payload -----------------------------------------------------------------------------------

    def _adopt(self, conversation, state) -> None:
        """Once per conversation in this process: what its info.json already says, so that nothing is written twice."""
        if state.adopted:
            return
        state.adopted = True
        data = _read_small(self._info_path(conversation))
        if data is None:
            return
        try:
            document = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            return                                    # a note that is not one is written again after the next capture
        if not isinstance(document, dict) or document.get("conversation_id") != conversation.conversation_id:
            return
        stretches = document.get("made_with")
        state.stretches = [dict(item) for item in stretches if isinstance(item, dict)] \
            if isinstance(stretches, list) else []
        state.first_at, state.last_at = _text(document.get("first_message_at")), _text(document.get("last_message_at"))
        state.stored, state.document = data, document

    def _write_info(self, conversation, row, state) -> None:
        """Write the note when it says something new; a row that changed (a rename, a move to a class) is news too."""
        if state.parsed_to is None and state.document is None:
            return                                    # this process has not read the conversation yet
        document = self._info(conversation, row, state)
        payload = _payload(document)
        if payload == state.stored:
            return
        key = (conversation.client, conversation.conversation_id)
        try:
            atomic_write(self._info_path(conversation), payload, mode=0o600)
        except OSError as error:
            if state.warned != "info":
                state.warned = "info"
                LOG.warning("The note beside the expert conversation %s could not be written: %s", key[1], error)
            return
        state.stored, state.document = payload, document

    def _info(self, conversation, row, state) -> dict:
        """What the note says now: the conversation, the row that holds it, and the stretches that made its replies."""
        known = state.document or {}
        if row is None:
            session_id, session_name, expert_type = (known.get("session_id"), known.get("session_name"),
                                                     known.get("expert_type"))
        else:
            session_id, session_name = row.get("id"), row.get("name") or ""
            expert_type = row.get("group") or row.get("class")
        return {
            "conversation_id": conversation.conversation_id,
            "client": CLIENT_NAMES.get(conversation.client, conversation.client),
            "expert_type": expert_type,
            "session_id": session_id,
            "session_name": session_name,
            "work_folder": conversation.cwd,
            "first_message_at": state.first_at,
            "last_message_at": state.last_at,
            "made_with": state.stretches,
        }

    def _info_path(self, conversation) -> Path:
        return (self.archive_root / conversation.client / encode_component(conversation.conversation_id) / INFO_FILE)

    # -- reading the archived replies ----------------------------------------------------------------------------------

    def _record(self, conversation, state, receipt) -> None:
        """Read the records the archive committed since the last visit into the stretches ``info.json`` names.

        A conversation this process has not read yet is read from its first record: the note is then this whole file's
        own, without a guess at what an earlier run left in it."""
        start = 0 if state.parsed_to is None else state.parsed_to
        if state.parsed_to is None:
            state.stretches, state.run, state.reply_id, state.first_at, state.last_at = [], {}, None, None, None
        if start >= receipt.record_boundary:
            state.parsed_to = max(start, receipt.record_boundary)
            return
        with self._archive.iter_records(receipt, offset=start, end=receipt.record_boundary) as records:
            for record in records:
                if record.kind == "partial" or record.end > receipt.record_boundary:
                    break
                _read(record.value, conversation.client, state)
        state.parsed_to = receipt.record_boundary

    def _fault(self, kind, error) -> None:
        """One line per kind of fault: this runs every few seconds."""
        if kind in self._warned:
            return
        self._warned.add(kind)
        LOG.warning("The expert conversations could not be read (%s) and are read again on the next step: %s", kind, error)


# -- what one record of a transcript says -------------------------------------------------------------------------------

def _read(value, client: str, state: _Recorded) -> None:
    """One archived record: when it was a message, what made a reply, and what the client's records say it runs with."""
    if not isinstance(value, dict):
        return
    if client == found_module.CODEX:
        _read_codex(value, state)
    else:
        _read_claude(value, state)


def _read_claude(value: dict, state: _Recorded) -> None:
    """Claude Code writes the signed-in account and the request route before the replies they hold for."""
    kind = value.get("type")
    if kind == "session-owner":
        state.run["account"] = value.get("accountUuid")
        return
    if kind == "api-request-route":
        provider = value.get("provider")
        state.run["provider"] = None if provider == "unrecorded" else provider
        return
    if kind not in ("user", "assistant") or value.get("isSidechain") or value.get("isMeta"):
        return
    message = value.get("message") if isinstance(value.get("message"), dict) else {}
    if message.get("model") == "<synthetic>":         # Claude Code's own lines, for example "Login expired"
        return
    _message(state, value.get("timestamp"))
    if kind != "assistant":
        return
    _reply(state, {**state.run, "model": message.get("model"), "effort": value.get("effort")}, value.get("timestamp"),
           _text(message.get("id")))


def _read_codex(value: dict, state: _Recorded) -> None:
    """A Codex turn carries the model and the effort, the session its provider; a reply is its last message of a turn."""
    kind, payload = value.get("type"), value.get("payload")
    if not isinstance(payload, dict):
        return
    if kind == "session_meta":
        state.run["provider"] = payload.get("model_provider")
        return
    if kind == "turn_context":
        state.run["model"], state.run["effort"] = payload.get("model"), payload.get("effort")
        return
    if kind == "event_msg" and payload.get("type") in ("user_message", "agent_message"):
        _message(state, value.get("timestamp"))
        return
    if kind != "response_item" or payload.get("type") != "message":
        return
    role = payload.get("role")
    if role in ("user", "assistant"):
        _message(state, value.get("timestamp"))
    if role == "assistant" and payload.get("channel") != "analysis":
        _reply(state, dict(state.run), value.get("timestamp"))


def _message(state: _Recorded, stamp) -> None:
    """One message of either side: the conversation's first and last message time."""
    moment = _time(stamp)
    if moment is None:
        return
    if state.first_at is None or moment < state.first_at:
        state.first_at = moment
    if state.last_at is None or moment > state.last_at:
        state.last_at = moment


def _reply(state: _Recorded, made_with: dict, stamp, reply_id: str | None = None) -> None:
    """One reply: it extends the open stretch while the same client made it the same way, and opens a new one otherwise.
    A further record of the reply counted last (``reply_id``) moves the stretch's end and is not counted again."""
    made = {key: value for key, value in made_with.items() if value}
    moment = _time(stamp)
    current = state.stretches[-1] if state.stretches else None
    if current is not None and reply_id is not None and reply_id == state.reply_id:
        current["last_at"] = moment or current.get("last_at")
        return
    state.reply_id = reply_id
    if current is None or {key: current.get(key) for key in made} != made:
        state.stretches.append({**made, "first_at": moment, "last_at": moment, "replies": 1})
        return
    current["replies"] = int(current.get("replies") or 0) + 1
    if current.get("first_at") is None:
        current["first_at"] = moment
    if moment is not None:
        current["last_at"] = moment


# -- small helpers ------------------------------------------------------------------------------------------------------

def _codex_day_folders(sessions) -> list:
    """Every Codex day folder ``sessions/YYYY/MM/DD``, oldest first: the finder's window leaves older ones out."""
    found = []
    for year in found_module._numbered(sessions):
        for month in found_module._numbered(year):
            found.extend(found_module._numbered(month))
    return found


def _stamp(path) -> tuple | None:
    """The size, modification time and file number of one transcript right now; no content is read."""
    try:
        info = os.lstat(path)
    except (OSError, TypeError, ValueError):
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (info.st_size, info.st_mtime_ns, info.st_ino)


def _read_small(path: Path) -> bytes | None:
    """The whole of a small private file, or ``None`` when it is missing, larger than its bound, or not a plain file."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > INFO_LIMIT:
            return None
        return path.read_bytes()
    except (OSError, TypeError, ValueError):
        return None


def _payload(document: dict) -> bytes:
    """The note's own bytes, as the store writes its files: one line, canonically ordered."""
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8") + b"\n"


def _time(stamp) -> str | None:
    """A record's own time in the stored UTC form, so that every message and reply compares as text; ``None`` otherwise."""
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if isinstance(stamp, str) else None
    except ValueError:
        moment = None
    if moment is None or moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _text(value):
    return value if isinstance(value, str) and value else None


def _pause(failures: int) -> float:
    """How long a conversation that failed ``failures`` times in a row waits before it is tried again."""
    return min(RETRY_SECONDS * 2 ** max(failures - 1, 0), RETRY_LIMIT_SECONDS)


__all__ = ["AGENT_ID", "CLIENT_NAMES", "INFO_FILE", "INTERVAL", "Recorder", "RecordedConversations", "TRANSCRIPTS"]