"""The On-call session: Start and Stop, the owner's messages, the client's replies, the feed notes, and the gate every act
passes. A call adds its voice, the replies told while they are written, and the page's hold on notes and sign of life.

There is at most one session, active only between Start and Stop, and a service start never resumes one. ``OnCallRuntime``
is the ``Gate`` of ``ports.py``. What it works with is handed to it, so it runs against fakes: the conversation store, the
credential, the start block and the feed (``startup.py``, ``feed.py``), and the launch and close of the client
(``launch.py``).

A service thread reads the client's events into the conversation, gives waiting notes to the model when no turn runs, and
calls the feed: soon after the change feed says something changed, and at least every second. In a call it reads the
client's events far more often while a reply is made.

Locks, always taken in this order: ``_lifecycle`` (one Start, Stop or recovery at a time), ``_feed_lock`` (the feed's own
calls), ``_io`` (everything said to the client's host), ``_owner_lock`` (the owner's newest message), ``_lock`` (the state,
the waiting notes and the running acts). The voice is never called under ``_lock``.
"""

from __future__ import annotations

import itertools
import json
import logging
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from qorqut.managed_runtime import state as layout
from qorqut.managed_runtime.client import HostUnavailable
from qorqut.managed_runtime.state import now_iso
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from . import launch as launching
from .ports import SPOKEN_NOTES, Note, OwnerMessage, Session
from .words import Words

OFF, STARTING, ACTIVE, STOPPING = "off", "starting", "active", "stopping"
HOSTS_DIRECTORY = "hosts"                   # one state folder per session's client, named by the session
WORK_DIRECTORY = "work"                     # its working folder: the system prompt and the MCP configuration
ACT_WAIT = 120.0
MESSAGE_CHARACTERS = 20_000
IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._:-]{8,120}")
BUSY_TICK = 0.15
IDLE_TICK = 1.0
FEED_EVERY = 1.0
FEED_GAP = 0.2                              # the closest two polls follow each other, however often something changes
RECOVERY_WAIT = 30.0
CALL_TICK = 0.02                            # in a call, while a reply is made: its words go on at once
PAGE_GONE_SECONDS = 20.0                    # without a sign of life from its page this long, a call ends itself
HOLD_SECONDS = 30.0                         # a hold on notes lapses this long after it was last asked for
SETTLE_SECONDS = 1.2                        # in a call, an act waits until the newest words are this old
SETTLE_WAIT = 15.0                          # and is refused when the owner has not stopped within this
ANSWER_SECONDS = 30.0                       # while a read-back waits, notes wait this long after each turn for its answer
READ_BACK_HOLDS = 60.0                      # and at most this long after the turn that read it: nothing reports a "no"
WENT_ON_TEXT = "The owner went on speaking; read what they said and decide again."
NOT_STOPPED_TEXT = "The owner has not stopped speaking, so nothing was done. Hear them out first."
STOPPED_YOU_TEXT = "The owner stopped you."
HEARD_CHARACTERS = 300
HEARD_TEXT = 'The owner spoke over you. The last words they heard: """{}"""'
UNHEARD_TEXT = "The owner began to speak before they heard your reply."
VOID_TEXT = ('The read-back of "{}" no longer counts. Only if you still need the owner\'s answer to it, call '
             'signoff_prepare again and read out what it gives.')
TIMES_FILE = "times.jsonl"
NOTE_TYPE = "oncall_note"
_FRAME_TAG = re.compile(r"<(?=\s*/?\s*qorqut-system-input)", re.IGNORECASE)
_FRAME_ID = re.compile(r'["<>&\s]')
ENDED_TEXT = "On-call's client ended unexpectedly."
UNREACHABLE_TEXT = "On-call cannot reach its tools right now."
PAGE_GONE_TEXT = "The call's page was closed or lost the service, so On-call ended the call."
NO_VOICE = "The voice is not available"
LOG = logging.getLogger(__name__)


def framed(note) -> str:
    """A feed note as the model reads it: inside the system-input frame, so only what is outside a frame is the owner. A
    frame tag inside the note is broken, so a note cannot end its own frame."""
    identifier = _FRAME_ID.sub("_", note.key)[:200]
    text = _FRAME_TAG.sub("&lt;", note.text)
    return f'<qorqut-system-input id="{identifier}" type="{NOTE_TYPE}">\n{text}\n</qorqut-system-input>'


def message_text(notes, words=None) -> str:
    """One message for the model: the waiting notes, then the owner's exact words when this message is the owner's."""
    frames = "\n".join(framed(note) for note in notes)
    if words is None:
        return frames
    return f"{frames}\n\n{words}" if frames else words


@dataclass
class _ReadBack:
    """A decision that was read back to the owner and is not yet carried out."""

    title: str
    after: int                  # the newest owner message at the prepare
    void: bool = False          # a yes no longer answers it
    told: bool = False          # the model has been told so
    in_turn: bool = True        # the turn that prepared it is still running
    holds_until: float = float("inf")       # notes wait for it no longer than this


class OnCallRuntime:
    """``credentials`` has ``issue(session_id) -> bearer`` and ``revoke()``; ``start_block(call) -> (system prompt,
    cursor)``; ``make_feed(gate)`` answers a ``Feed``; ``launch(session=, state_dir=, work_folder=, system_prompt=,
    credential=, cancelled=)`` answers a ``launch.Started``; ``close_client(state_dir, client=None) -> gone``;
    ``make_voice(on_change)`` answers the service's ``voice.Voice``, or raises ``DomainError`` saying why there is none."""

    def __init__(self, *, folder, store, credentials, start_block, make_feed, launch, close_client, make_voice=None):
        self.folder = Path(folder)
        self.store = store
        self._credentials = credentials
        self._start_block = start_block
        self._make_feed = make_feed
        self._launch = launch
        self._close_client = close_client
        self._make_voice = make_voice

        self._lifecycle = threading.Lock()
        self._feed_lock = threading.Lock()
        self._io = threading.Lock()
        self._owner_lock = threading.Lock()
        self._lock = threading.Condition(threading.RLock())
        self._acts = 0
        self._pending = 0                   # acts that have not begun: waiting for the owner, or about to be counted
        self._own_acts = threading.local()
        self._state = OFF
        self._cancel = threading.Event()
        self._revision = 0                  # grows with every change of the state the screen shows
        self._call = False                  # the session that is starting or on is a call
        self._voice = None
        self._voice_problem = None
        self._voice_numbers = itertools.count(1)
        self._voice_change = 0              # set by the voice's own threads, so it takes no lock
        self._words = Words()
        self._reset()

        self._wake = threading.Event()
        self._halt = threading.Event()
        self._recovered = threading.Event()
        self._recovered.set()
        self._dirty = False
        self._polled = 0.0
        self._faults: set = set()
        self.thread = None

    def _reset(self) -> None:
        """Forget the session. The counts of acts are not the session's: each act leaves them itself."""
        self._session = None
        self._started = None                # launch.Started
        self._feed = None
        self._cursor = 0
        self._working = False
        self._activity = None
        self._unreachable = False           # the client last reported our tool server out of reach
        self._notes: list = []              # accepted, not yet given to the model
        self._note_keys: set = set()
        self._batch = None                  # a note turn the client has not taken yet: (message uuid, notes)
        self._owner = None
        self._owner_count = 0
        self._owner_at = 0.0                # when the newest message was taken
        self._unread: dict = {}             # the owner's messages the client has not taken yet: uuid -> place, if it counts
        self._turn = None                   # (uuid, place) of a counting owner message that began the running turn
        self._read_backs: dict = {}         # signoff id -> _ReadBack
        self._answer_until = 0.0            # while a read-back waits, so do notes until this
        self._interrupts = 0                # an act that was still waiting when this grew is refused
        self._looked = 0.0                  # when the client's state was last read
        self._held_until = 0.0              # no turn is started for notes before this
        self._speaking_until = 0.0          # the owner is in the middle of saying something until this
        self._alive_at = 0.0                # when the call's page last said it is there
        self._words.clear()

    # -- the service --------------------------------------------------------------------------------------------------

    def start_service(self) -> None:
        """Clear away what an earlier service left, then watch. Both happen on the service thread."""
        if self.thread is not None and self.thread.is_alive():
            return
        self._halt.clear()
        self._recovered.clear()
        self.thread = threading.Thread(target=self._run, name="oncall", daemon=True)
        self.thread.start()

    def stop_service(self, timeout=None) -> None:
        """The service is stopping: the session ends with it. ``TimeoutError`` when the thread has not ended."""
        self._halt.set()
        self._wake.set()
        self.stop(act_wait=ACT_WAIT if timeout is None else timeout)
        if self.thread is not None:
            self.thread.join(timeout)
            if self.thread.is_alive():
                raise TimeoutError("On-call's service thread did not stop")

    def changed(self, *_arguments) -> None:
        """Something in the database changed. Called from a commit: only schedule work."""
        self._dirty = True
        self._wake.set()

    def _run(self) -> None:
        try:
            self.recover()
        except Exception:  # noqa: BLE001 - a leftover that cannot be cleared never stops the service
            LOG.exception("What an earlier On-call session left could not all be cleared")
        finally:
            self._recovered.set()
        while not self._halt.is_set():
            self._wake.wait((CALL_TICK if self._call else BUSY_TICK) if self._working else IDLE_TICK)
            self._wake.clear()
            if self._halt.is_set():
                return
            try:
                self.tick()
            except Exception as error:  # noqa: BLE001 - logged once per kind; the next tick tries again
                self._fault("tick", error)

    def recover(self) -> None:
        """A service start never resumes a session: revoke the credential, close every host left, remove the folders."""
        with self._lifecycle:
            self._revoke()
            for directory in _directories(self.folder / HOSTS_DIRECTORY):
                if self._close(directory):
                    shutil.rmtree(directory, ignore_errors=True)
            for directory in _directories(self.folder / WORK_DIRECTORY):
                shutil.rmtree(directory, ignore_errors=True)
            session = self.store.session()
            if session and not session.get("ended_at"):
                self.store.finish(now_iso())

    # -- Start and Stop -----------------------------------------------------------------------------------------------

    def start(self, *, model=None, effort=None, call=False) -> None:
        """Start a session: the start block, a credential, the client checked, then the feed. ``DomainError`` leaves it off.
        A ``call`` also starts the voice, which loads beside all that."""
        model = launching.DEFAULT_MODEL if model in (None, "") else model
        effort = launching.DEFAULT_EFFORT if effort in (None, "") else effort
        if model not in dict(launching.MODELS):
            raise DomainError("validation_error", "On-call's model is one of: " + ", ".join(dict(launching.MODELS)))
        if effort not in launching.EFFORTS:
            raise DomainError("validation_error", "The effort is one of: " + ", ".join(launching.EFFORTS))
        self._recovered.wait(RECOVERY_WAIT)
        if not self._lifecycle.acquire(blocking=False):
            raise DomainError("already_active", "On-call is starting or stopping; try again in a moment", retryable=True)
        try:
            with self._lock:
                if self._state != OFF:
                    raise DomainError("already_active", "On-call is already on")
                self._cancel = threading.Event()
                self._call, self._voice, self._voice_problem = bool(call), None, None
                self._set_state(STARTING)
            self._start(model, effort, self._cancel)
        finally:
            self._lifecycle.release()
        self._wake.set()

    def _start(self, model, effort, cancel) -> None:
        session = Session(str(uuid.uuid4()), now_iso(), model, effort, self._call)
        started = None
        try:
            if session.call:
                self._start_voice()
            # Each created by itself: a parent made on the way to a deeper folder would not be private.
            for directory in (self.folder, self.folder / HOSTS_DIRECTORY, self.folder / WORK_DIRECTORY):
                layout.private_directory(directory)
            prompt, cursor = self._start_block(session.call)
            _check(cancel)
            credential = self._credentials.issue(session.id)
            _check(cancel)
            started = self._launch(session=session, state_dir=self.folder / HOSTS_DIRECTORY / session.id,
                                   work_folder=self.folder / WORK_DIRECTORY / session.id, system_prompt=prompt,
                                   credential=credential, cancelled=cancel)
            _check(cancel)
            feed = self._make_feed(self)
            with self._io, self._lock:
                _check(cancel)
                self._reset()
                self._session, self._started, self._cursor = session, started, started.cursor
                self._alive_at = time.monotonic()
                self.store.begin(session.id, started_at=session.started_at, model=model, effort=effort)
                self._set_state(ACTIVE)
            with self._feed_lock:
                feed.start(session, cursor)
                self._feed = feed
        except BaseException as error:
            with self._lock:
                if self._state == ACTIVE:
                    self._set_state(STOPPING)
            self._end(started, session)
            if isinstance(error, DomainError) or not isinstance(error, Exception):
                raise
            LOG.exception("On-call could not be started")
            raise DomainError("start_failed", "On-call could not be started") from None

    def _start_voice(self) -> None:
        """Begin loading the voice. A call without one goes on in text, and the state says why."""
        problem = None
        try:
            if self._make_voice is None:
                raise DomainError("voice_unavailable", NO_VOICE)
            voice = self._make_voice(self._voice_changed)
            with self._lock:
                self._voice = voice
            voice.start()
        except DomainError as error:
            problem = error.message
        except Exception:  # noqa: BLE001 - the call goes on without it
            LOG.exception("On-call's voice could not be started")
            problem = NO_VOICE
        with self._lock:
            self._voice_problem = problem
            self._revision += 1

    def _voice_changed(self, *_arguments) -> None:
        self._voice_change = next(self._voice_numbers)

    def stop(self, *, act_wait=ACT_WAIT) -> None:
        """End the session: no new act begins, a running one is waited for, then the feed, the client and the credential.
        Safe to call at any time; a Start in progress is given up."""
        with self._lock:
            if self._state == OFF:
                return
            self._cancel.set()
        with self._lifecycle:
            with self._lock:
                if self._state != ACTIVE:
                    return
                self._set_state(STOPPING)
                if not self._lock.wait_for(lambda: self._acts == 0, timeout=act_wait):
                    LOG.warning("On-call was stopped while an act was still running")
                feed, started, session = self._feed, self._started, self._session
            with self._feed_lock:
                if feed is not None:
                    try:
                        feed.stop()
                    except Exception:  # noqa: BLE001 - the session still ends
                        LOG.exception("On-call's feed did not stop cleanly")
            with self._io:
                try:
                    self._read_events()         # the last words said
                except Exception:  # noqa: BLE001 - a client that is gone has nothing more
                    pass
                self._keep_words()
                self._end(started, session)

    def _end(self, started, session) -> None:
        """Leave nothing of this session behind but its conversation: client, credential, folders and voice; then off.
        What can act ends before what can only speak, which may take seconds to stop."""
        hosts = self.folder / HOSTS_DIRECTORY / session.id
        gone = self._close(hosts, client=None if started is None else started.client)
        self._revoke()
        if gone:
            shutil.rmtree(hosts, ignore_errors=True)
        shutil.rmtree(self.folder / WORK_DIRECTORY / session.id, ignore_errors=True)
        with self._lock:
            voice = self._voice
        if voice is not None:
            try:
                voice.stop()
            except Exception:  # noqa: BLE001 - the session still ends
                LOG.exception("On-call's voice did not stop cleanly")
        held = self.store.session()
        if held and held["id"] == session.id:
            self.store.finish(now_iso())
        with self._lock:
            self._reset()
            self._call, self._voice, self._voice_problem = False, None, None
            self._set_state(OFF)

    def _close(self, directory, *, client=None) -> bool:
        try:
            return bool(self._close_client(directory, client=client))
        except Exception:  # noqa: BLE001 - the credential is revoked anyway, so the tools stop working
            LOG.exception("On-call's client could not be closed")
            return False

    def _revoke(self) -> None:
        try:
            self._credentials.revoke()
        except Exception:  # noqa: BLE001 - every call also checks the session is active, so nothing works after Stop
            LOG.exception("On-call's credential could not be revoked")

    def _set_state(self, state) -> None:
        self._state = state
        self._revision += 1
        self._lock.notify_all()

    # -- the owner ----------------------------------------------------------------------------------------------------

    def send(self, text, idempotency_key, heard=None, unclear=False) -> tuple:
        """Give the owner's message to the model, during a running turn too. ``(entry key, created)``. ``heard`` is there when
        the owner talked over a reply: the last words they heard of it, or "". ``unclear``: the text stands for words that
        could not be made out, so it answers no read-back.

        Words that follow, before On-call was heard, on a message that began the turn and counts are that message grown
        longer: they answer what it answers and nothing read back since."""
        if not isinstance(text, str) or not text.strip():
            raise DomainError("validation_error", "A message needs text")
        if len(text) > MESSAGE_CHARACTERS:
            raise DomainError("validation_error", f"A message is at most {MESSAGE_CHARACTERS} characters")
        if not isinstance(idempotency_key, str) or not IDEMPOTENCY_KEY.fullmatch(idempotency_key):
            raise DomainError("validation_error", "idempotency_key is 8 to 120 letters, digits or . _ : -")
        if heard is not None and (not isinstance(heard, str) or len(heard) > HEARD_CHARACTERS):
            raise DomainError("validation_error", f"heard is text of at most {HEARD_CHARACTERS} characters")
        with self._io:
            with self._lock:
                session = self._require_on()
                client = self._started.client
            if self._turn is not None:
                self._read_late_events()            # whether that turn is over decides what these words are
            with self._lock:
                # Held notes wait for the reply to these words: they are not put in front of them.
                holding = self._held()
                notes = [note for note in self._notes if not (holding and note.kind in SPOKEN_NOTES)]
            entry_key = f"owner:{idempotency_key}"
            held = self.store.get(entry_key)
            if held is not None:
                if held["text"] != text:
                    raise DomainError("idempotency_conflict", "This key was already used for another message")
                return entry_key, False
            message_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([session.id, idempotency_key])))
            waiting = any(note.kind in SPOKEN_NOTES for note in notes)
            with self._owner_lock:
                # Held across the send: a tool call that asks for the owner's newest message while the client takes this
                # one waits, and reads it with the right ``during_turn``.
                with self._lock:
                    # May be words that follow: whether a turn runs is known only from the client's answer.
                    follows = self._turn if not (heard or unclear or waiting) else None
                    # Words said over a reply answer no read-back: it may not have been heard in full.
                    since = follows[1] if follows else 0 if heard is not None or unclear else None
                    voided = self._void(since)
                told = [*notes]
                # Words that follow cut nothing: told "spoke over you", the model asks again instead of going on.
                if heard is not None and follows is None:
                    said_over = HEARD_TEXT.format(heard) if heard else UNHEARD_TEXT
                    told.append(Note(f"heard:{idempotency_key}", "heard", said_over, now_iso()))
                told.extend(_void_note(f"void:{idempotency_key}", voided))
                reply = self._said(client, message_text(told, text), message_uuid, steer=True)
                at = now_iso()
                self._owner_count += 1
                queued = reply.get("mode") == "queued"
                if follows and not queued and heard is not None:
                    with self._lock:
                        self._void(0)               # the turn was over after all: said over a reply, as any such words
                follows = follows if queued else None
                during_turn = not follows and (waiting or heard is not None or unclear or queued)
                place = follows[1] if follows else self._owner_count
                self._owner = OwnerMessage(place, text, at, during_turn=during_turn)
                self._owner_at = time.monotonic()
                with self._lock:
                    for read_back in voided:
                        read_back.told = True
                    if not reply.get("turn_started"):
                        self._unread[message_uuid] = None if during_turn else place
                    if not queued:
                        self._turn = None if during_turn else (message_uuid, place)
            with self._lock:
                self._given(notes)
                self._answer_until = float("inf")           # a waiting read-back holds notes while this turn runs
                self._working = True
                self._revision += 1
            self.store.add(entry_key, "owner", text, timestamp=at)
        self._wake.set()
        return entry_key, True

    def interrupt(self, spare_acts=False) -> bool:
        """Stop the running reply; False when none was running, or, with ``spare_acts``, while an act runs or waits to.

        Without ``spare_acts`` it is the owner's Stop: what the running turn prepared was not all read to them, so it no
        longer counts."""
        with self._io:
            with self._lock:
                self._require_on()
                if spare_acts and (self._acts or self._pending):
                    return False
                client = self._started.client
                self._interrupts += 1
                self._lock.notify_all()             # a tool that waits for the owner does not go on to act
            try:
                reply = client.interrupt()
            except HostUnavailable:
                raise DomainError("session_unreachable", "On-call's client did not answer", retryable=True) from None
            stopped = bool(reply.get("status") == "ok" and reply.get("sent"))
            if stopped and not spare_acts:
                with self._lock:
                    for held in self._read_backs.values():
                        held.void = held.void or held.in_turn
        self._wake.set()
        return stopped

    # -- the call -----------------------------------------------------------------------------------------------------

    def hold(self, held, speaking=False) -> bool:
        """While held, no turn is started for notes. ``speaking``: the owner is in the middle of saying something, so a call
        does nothing yet (``acting``). Both lapse ``HOLD_SECONDS`` after they were last asked for."""
        with self._lock:
            self._require_on()
            until = time.monotonic() + HOLD_SECONDS
            self._held_until = until if held else 0.0
            self._speaking_until = until if speaking else 0.0
            self._lock.notify_all()
        self._wake.set()
        return bool(held)

    def _held(self) -> bool:
        """No turn is started for notes, and they are not put in front of the owner's words: the page holds them, or a
        read-back waits for its answer."""
        now = time.monotonic()
        return now < self._held_until or now < self._answer_until and any(
            not held.void and now < held.holds_until for held in self._read_backs.values())

    def _turn_over(self, covered) -> None:
        """Under the lock: a turn ended that held the messages ``covered``. One still waiting begins the next turn."""
        for message_uuid in covered:
            self._unread.pop(message_uuid, None)
        if self._turn and self._turn[0] in covered:
            self._turn = next(((key, place) for key, place in self._unread.items() if place is not None), None)
        self._answer_time()

    def _answer_time(self) -> None:
        """Under the lock: a turn is over, so the owner's time to answer a waiting read-back begins again."""
        now = time.monotonic()
        self._answer_until = now + ANSWER_SECONDS
        for held in self._read_backs.values():
            if held.in_turn:
                held.in_turn, held.holds_until = False, now + READ_BACK_HOLDS

    def alive(self, session_id) -> None:
        """The page of this session says it is there. A call without that for ``PAGE_GONE_SECONDS`` ends."""
        with self._lock:
            self._require_running(session_id)
            self._alive_at = time.monotonic()

    def words(self, session_id, after=None) -> tuple:
        """``(number, replies)``: what was written since ``after`` of the replies of this session (``words.Words.since``)."""
        session = self._session
        if session is None or session.id != session_id:
            return after, []
        return self._words.since(after)

    def voice_for(self, session_id):
        """The call's voice once it can speak, None while it is loading; ``DomainError`` when there is none."""
        with self._lock:
            session = self._require_running(session_id)
            voice, problem = self._voice, self._voice_problem
        if voice is None or problem:
            raise DomainError("voice_unavailable", problem or NO_VOICE)
        state, problem = voice.state()
        if state == "loading":
            return None
        if state != "ready":
            raise DomainError("voice_unavailable", problem or NO_VOICE)
        return voice

    def times(self, values) -> None:
        """Keep the delays one turn of the call took, as the page measured them."""
        with self._lock:
            session = self._require_on()
        line = json.dumps({"time": now_iso(), "session": session.id, **values}, separators=(",", ":")) + "\n"
        try:
            with private_files.open_private_file(self.folder, TIMES_FILE, append=True) as stream:
                stream.write(line.encode("utf-8"))
        except (OSError, ValueError) as error:
            LOG.warning("On-call's times could not be written: %s", type(error).__name__)

    def _require_on(self) -> Session:
        if self._state != ACTIVE:
            raise DomainError("session_closed", "On-call is off")
        return self._session

    def _require_running(self, session_id) -> Session:
        """Under the lock: the running session, when ``session_id`` names it."""
        session = self._require_on()
        if session.id != session_id:
            raise DomainError("session_closed", "This On-call session is over")
        return session

    @staticmethod
    def _said(client, text, message_uuid, *, steer) -> dict:
        try:
            reply = client.send(text, message_uuid, steer)
        except HostUnavailable:
            raise DomainError("session_unreachable", "On-call's client did not answer; send it again",
                              retryable=True) from None
        if reply.get("status") != "ok":
            raise DomainError("host_rejected", "On-call's client did not take the message; send it again", retryable=True)
        return reply

    # -- the gate -----------------------------------------------------------------------------------------------------

    def require(self, session_id) -> Session:
        with self._lock:
            session = self._session
            if session is not None and session.id == session_id and (
                    self._state == ACTIVE or self._state == STOPPING and getattr(self._own_acts, "count", 0)):
                return session
        raise DomainError("session_closed", "This On-call session is over")

    @contextmanager
    def acting(self, session_id):
        first = not getattr(self._own_acts, "count", 0)     # an act inside an act has passed all this already
        if first:
            with self._lock:
                self._pending += 1
        try:
            before = self._wait_for_owner(session_id) if first else None
            if first:
                self._catch_up()
            with self._owner_lock, self._lock:      # a message the client is taking right now is counted first
                session = self.require(session_id)
                if before is not None:
                    self._unchanged(*before)
                if first and self._unread:          # the refusal ends the tool call, so the client takes the words
                    raise DomainError("confirmation_required", WENT_ON_TEXT)
                self._acts += 1
        finally:
            if first:
                with self._lock:
                    self._pending -= 1
        self._own_acts.count = getattr(self._own_acts, "count", 0) + 1
        try:
            yield session
        finally:
            self._own_acts.count -= 1
            with self._lock:
                self._acts -= 1
                self._lock.notify_all()

    def _wait_for_owner(self, session_id) -> tuple | None:
        """In a call, wait until the owner has really stopped: "yes" and, a moment later, "but change the date" are two
        messages. Nothing runs yet, so Stop does not wait for this, and Stop and an interruption end it. What to compare
        with ``_unchanged`` when the act begins; None in a typed session, which does not wait."""
        deadline = time.monotonic() + SETTLE_WAIT
        with self._lock:
            if not self._require_running(session_id).call:
                return None
            before = self._owner_count, self._interrupts
            while True:
                self._require_running(session_id)           # raises as soon as Stop has begun
                if self._interrupts != before[1]:
                    raise DomainError("confirmation_required", STOPPED_YOU_TEXT)
                now = time.monotonic()
                left = max(self._owner_at + SETTLE_SECONDS, self._speaking_until) - now
                if left <= 0:
                    return before
                if now >= deadline:
                    raise DomainError("confirmation_required", NOT_STOPPED_TEXT)
                self._lock.wait(min(left, deadline - now))

    def _catch_up(self) -> None:
        """Before an act is refused for unread words: what says the client took them may only not have been read yet."""
        with self._lock:
            if not self._unread:
                return
        with self._io:
            with self._lock:
                if self._state != ACTIVE:
                    return
            self._read_late_events()

    def _read_late_events(self) -> None:
        """Under ``_io``: read what the client has said by now. One that ended is dealt with by the service thread."""
        try:
            self._read_events()
        except HostUnavailable as error:
            self._fault("host", error)

    def _unchanged(self, messages, interrupts) -> None:
        """Under the lock: refuse an act when the owner stopped the reply or said more since it began to wait."""
        if self._interrupts != interrupts:
            raise DomainError("confirmation_required", STOPPED_YOU_TEXT)
        if self._owner_count != messages:
            raise DomainError("confirmation_required", WENT_ON_TEXT)

    def read_back(self, session_id, signoff_id, title, after) -> None:
        with self._lock:
            if self._session is not None and self._session.id == session_id:
                self._read_backs[signoff_id] = _ReadBack(title, after)
                self._answer_until = float("inf")       # until the turn that reads it back is over

    def stands(self, session_id, signoff_id) -> bool:
        with self._lock:
            held = self._read_backs.get(signoff_id)
            return held is not None and not held.void

    def forget_read_back(self, session_id, signoff_id) -> None:
        with self._lock:
            self._read_backs.pop(signoff_id, None)

    def _void(self, since) -> list:
        """Under the lock: the read-backs prepared since the owner message ``since`` stop counting (0: all; None: none).
        The voided ones the model has not been told of."""
        for held in self._read_backs.values():
            if since is not None and held.after >= since:
                held.void = True
        return [held for held in self._read_backs.values() if held.void and not held.told]

    def last_owner_message(self, session_id) -> OwnerMessage | None:
        with self._owner_lock:
            session = self._session
            return self._owner if session is not None and session.id == session_id else None

    def note(self, session_id, note) -> bool:
        with self._lock:
            if self._state != ACTIVE or self._session.id != session_id or note.key in self._note_keys:
                return False
            self._note_keys.add(note.key)
            self.store.add(f"note:{note.key}", "note", note.text, timestamp=note.at, note_kind=note.kind)
            self._notes.append(note)
            self._revision += 1
        self._wake.set()
        return True

    def _given(self, notes) -> None:
        """Under the lock: these notes reached the model."""
        self._notes = [note for note in self._notes if note not in notes]
        if self._batch is not None and any(note in notes for note in self._batch[1]):
            self._batch = None

    # -- the service thread -------------------------------------------------------------------------------------------

    def tick(self) -> None:
        with self._lock:
            if self._state != ACTIVE:
                return
            session = self._session
            gone = session.call and time.monotonic() - self._alive_at >= PAGE_GONE_SECONDS
        if gone:
            self._fail(session.id, PAGE_GONE_TEXT)
            return
        self._poll()
        with self._io:
            with self._lock:
                if self._state != ACTIVE:
                    return
                session = self._session
            ended = self._watch()
            if ended is None:
                self._give_notes()
        if ended is not None:
            self._fail(session.id, ended)

    def _poll(self) -> None:
        now = time.monotonic()
        if now - self._polled < (FEED_GAP if self._dirty else FEED_EVERY):
            return
        with self._feed_lock:
            if self._feed is None or self._state != ACTIVE:
                return
            self._dirty, self._polled = False, now
            try:
                self._feed.poll()
            except Exception as error:  # noqa: BLE001 - ``poll`` promises not to raise; the session goes on if it does
                self._fault("feed", error)

    def _watch(self) -> str | None:
        """Read the client's state and events; why the session cannot go on, or None.

        The state first: when it says no turn runs, the events read after it hold all of the finished one. A call reads
        the events far more often than it needs the state."""
        now, status = time.monotonic(), None
        try:
            if not self._session.call or now - self._looked >= BUSY_TICK:
                status = self._started.client.status()
                self._looked = now
            ended = self._read_events()
            if ended is not None:
                return ended
        except HostUnavailable as error:
            if error.reason in ("no_host", "not_running", "instance_changed"):
                return ENDED_TEXT
            self._fault("host", error)
            return None
        if status is None or status.get("status") != "ok":
            return None
        working = status.get("phase") in ("working", "blocked")
        activity = status.get("activity") if working else None
        with self._lock:
            if not working:                     # no turn runs, so the client holds no message and no read-back is going on
                self._unread.clear()
                self._turn = None
                if self._answer_until == float("inf"):      # its end was not among the events
                    self._answer_time()
            if (working, activity) != (self._working, self._activity):
                self._working, self._activity = working, activity
                self._revision += 1
        return None

    def _read_events(self) -> str | None:
        client = self._started.client
        while True:
            batch = client.events(since=self._cursor)
            events = batch.get("events") or []
            for event in events:
                ended = self._take(event)
                if ended is not None:
                    return ended
            self._cursor = batch.get("next", self._cursor)
            if not events or self._cursor >= batch.get("seq", self._cursor):
                return None

    def _take(self, event) -> str | None:
        kind, at = event.get("type"), event.get("ts") or now_iso()
        if kind == "oncall_words":
            key = _reply_key(event)
            if self.store.get(key) is None:
                self._words.add(key, str(event.get("text") or ""))
        elif kind == "oncall_text":
            key, text = _reply_key(event), str(event.get("text") or "")
            if self.store.add(key, "oncall", text, timestamp=at) and self._session.call:
                self._words.done(key, text)         # also a reply so quick that none of it was sent as words
        elif kind == "turn_started":
            with self._lock:
                self._unread.pop(event.get("message_uuid"), None)   # the model reads it now
        elif kind == "turn_finished":
            self._looked = 0.0                  # read the client's state at once, not only at its next time
            with self._lock:
                self._turn_over([item for named in ("message_uuids", "blocked_message_uuids", "dropped_message_uuids")
                                 for item in event.get(named) or ()])
            self._keep_words(at)
            if event.get("status") == "error":
                key = f"failed:{self._session.id}:{event.get('seq')}"
                self.store.add(key, "note", _failure(event, self._session.call), timestamp=at)
                if self._session.call:
                    self._words.done(key, _spoken_failure(event))       # said, not only shown
        elif kind == "client_tools":
            return self._tools_reported(event, at)
        elif kind == "exited":
            self._keep_words(at)
            return ENDED_TEXT
        return None

    def _keep_words(self, at=None) -> None:
        """A reply that will not be written further stays as far as it came."""
        for key, text in self._words.unfinished():
            if text.strip():
                self.store.add(key, "oncall", text, timestamp=at or now_iso())
            self._words.done(key, text)

    def _tools_reported(self, report, at) -> str | None:
        """A later ``init``: anything that is not ours ends the session. Our server out of reach is said once, and the call
        goes on."""
        problem = launching.tool_problem(report)
        if problem is not None and problem.code != "tools_unavailable":
            return problem.message
        if problem is not None and not self._unreachable:
            self.store.add(f"tools:{self._session.id}:{report.get('seq')}", "note", UNREACHABLE_TEXT, timestamp=at)
        self._unreachable = problem is not None
        return None

    def _give_notes(self) -> None:
        """With no turn running, give the waiting notes to the model as one turn, when any of them is to be told."""
        with self._lock:
            if self._working or self._held():
                return
            if self._batch is None:
                if not any(note.kind in SPOKEN_NOTES for note in self._notes):
                    return
                self._batch = (str(uuid.uuid4()), list(self._notes))
            message_uuid, notes = self._batch
            voided = self._void(0)          # before it is sent: a yes after this turn may answer what a note asked
        try:
            told = [*notes, *_void_note(f"void:{message_uuid}", voided)]
            reply = self._started.client.send(message_text(told), message_uuid, False)
        except HostUnavailable as error:
            self._fault("host", error)      # tried again on the next tick under the same id, so it is given once
            return
        if reply.get("status") != "ok":
            return                          # a turn began meanwhile, or the client is busy
        with self._lock:
            for read_back in voided:
                read_back.told = True
            self._given(notes)
            self._turn = None               # this turn is the notes', not the owner's
            self._working = True
            self._revision += 1

    def _fail(self, session_id, reason) -> None:
        with self._lock:
            if self._state != ACTIVE or self._session.id != session_id:
                return
            again = "Call again to go on." if self._session.call else "Press Call to begin again."
            self._keep_words()
            self.store.add(f"ended:{session_id}", "note", f"{reason} {again}", timestamp=now_iso())
        LOG.warning("On-call ended itself: %s", reason)
        self.stop()

    def _fault(self, kind, error) -> None:
        if kind not in self._faults:
            self._faults.add(kind)
            LOG.warning("On-call's %s failed, and is tried again: %s", kind, error, exc_info=error)

    # -- reading ------------------------------------------------------------------------------------------------------

    def state(self) -> dict:
        """What the screen shows: the session, the newest entries, whether a reply is being made and the call's voice."""
        with self._lock:
            active, starting = self._state == ACTIVE, self._state == STARTING
            working = self._working_now()
            activity = self._activity if working else None
            call = self._call and (active or starting)
            voice, problem = self._voice, self._voice_problem
        if not call:
            voice_state, problem = "off", None
        elif problem:
            voice_state = "unavailable"
        else:
            voice_state, problem = ("loading", None) if voice is None else voice.state()
        entries, older = self.store.page()
        return {"active": active, "starting": starting, "session": self.store.session(), "working": working,
                "activity": activity, "call": call, "voice": voice_state, "voice_problem": problem,
                "models": launching.models(self._renamed),
                "default_model": launching.DEFAULT_MODEL, "default_effort": launching.DEFAULT_EFFORT,
                "entries": entries, "older": older}

    def _renamed(self) -> None:
        with self._lock:
            self._revision += 1

    def history(self, before=None, limit=None) -> dict:
        entries, older = self.store.page(before, 30 if limit is None else limit)
        return {"entries": entries, "older": older}

    def signal(self) -> tuple:
        """``(revision, what the events stream says)``: the revision differs whenever the screen should read again."""
        with self._lock:
            active, working = self._state == ACTIVE, self._working_now()
            # ``working`` itself too: a hold lapses without anything else changing.
            revision = (self._revision, self.store.version(), self._voice_change, working)
        return revision, {"active": active, "working": working, "sequence": self.store.latest()}

    def _working_now(self) -> bool:
        """Under the lock: a reply is being made, or a note waits for its turn and is not held."""
        return self._state == ACTIVE and (
            self._working or not self._held() and any(note.kind in SPOKEN_NOTES for note in self._notes))


def _void_note(key, read_backs) -> list:
    """What the model is told, in the note frame, when read-backs stop counting."""
    if not read_backs:
        return []
    return [Note(key, "read_back", "\n".join(VOID_TEXT.format(held.title) for held in read_backs), now_iso())]


def _check(cancel) -> None:
    if cancel.is_set():
        raise DomainError("session_closed", "On-call was stopped while it was starting")


def _reply_key(event) -> str:
    return f"reply:{event.get('record')}:{event.get('part')}"


def _failure(event, call=False) -> str:
    """A failed reply in plain words."""
    kind = event.get("error_kind")
    if kind == "usage_limit":
        return "On-call's model is at its usage limit."
    if kind == "sign_in":
        return "Claude Code is not signed in."
    if kind == "context_full":
        return "This call has filled On-call's context. " + ("Hang up and call again." if call else "Hang up, then press Call.")
    return "On-call's reply failed: " + str(event.get("error") or "unknown error")[:300]


def _spoken_failure(event) -> str:
    """A failed reply as one short sentence for the call's voice; the note keeps what went wrong."""
    kind = event.get("error_kind")
    if kind in ("usage_limit", "sign_in"):
        return _failure(event)
    if kind == "context_full":
        return "This call is full, so hang up and call again."
    return "That reply failed."


def _directories(folder):
    try:
        return [item for item in folder.iterdir() if item.is_dir() and not item.is_symlink()]
    except OSError:
        return []
