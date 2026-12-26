"""On-call's voice: one process that keeps the speech model loaded for the length of a call (``voice_worker.py``).

A ``Voice`` is inert until ``start``. The engine folder is a Pocket TTS install, which is run and read, never
changed. A process that dies is started again once; a second death within a minute leaves the voice unavailable until the
next ``start``.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

from qorqut_operations.errors import DomainError

from .voice_worker import HEAD, THREADS

WORKER = Path(__file__).with_name("voice_worker.py")
CRASH_WINDOW = 60.0
STOP_WAIT = 5.0
NOT_INSTALLED = "The voice is not installed here: its engine folder is not complete."
NOT_LOADED = "The voice could not be loaded."
CRASHED = "The voice stopped unexpectedly."
CRASHED_AGAIN = "The voice stopped twice within a minute, so it stays off for this call."
NOT_RUNNING = "The voice is not running."
NOT_SAID = "The voice could not say this sentence."
LOG = logging.getLogger(__name__)


class _Process:
    def __init__(self, popen):
        self.popen = popen
        self.pending = {}                       # sentence number -> queue of (frame kind, payload)
        self.writing = threading.Lock()

    def send(self, message):
        line = json.dumps(message, ensure_ascii=False).encode("utf-8", "replace") + b"\n"
        with self.writing, contextlib.suppress(OSError, ValueError):       # it is gone: its reader says so
            self.popen.stdin.write(line)
            self.popen.stdin.flush()

    def fail_pending(self):
        for frames in list(self.pending.values()):
            frames.put((b"X", b""))

    def close_input(self):
        with self.writing, contextlib.suppress(OSError):
            self.popen.stdin.close()


class Voice:
    def __init__(self, engine_folder, *, on_change):
        self._engine = Path(engine_folder)
        self._on_change = on_change
        self._lock = threading.Condition()
        self._state, self._problem = "off", None
        self._process = None
        self._crashed_at = None
        self._numbers = itertools.count(1)

    def state(self):
        with self._lock:
            return self._state, self._problem

    def start(self):
        """Returns at once; the model is loaded in the background."""
        with self._lock:
            if self._state in ("loading", "ready"):
                return
            self._crashed_at = None
            self._spawn()
        self._notify()

    def stop(self):
        with self._lock:
            process, self._process = self._process, None
            changed = self._state != "off"
            self._state, self._problem = "off", None
            self._lock.notify_all()
        if process is not None:
            process.fail_pending()
            process.close_input()                  # the worker exits when its input ends
            try:
                process.popen.wait(STOP_WAIT)
            except subprocess.TimeoutExpired:
                process.popen.kill()
                process.popen.wait()
        if changed:
            self._notify()

    @contextlib.contextmanager
    def say(self, text):
        """Gives an iterator of the sentence's audio: signed 16-bit little-endian mono at 24000 Hz. Waits while the voice
        is loading. Raises ``DomainError("voice_unavailable")``, on entering or while iterating. Leaving cancels the rest."""
        with self._lock:
            while self._state == "loading":
                self._lock.wait()
            if self._state != "ready":
                raise DomainError("voice_unavailable", self._problem or NOT_RUNNING)
            process, number = self._process, next(self._numbers)
            frames = process.pending[number] = queue.Queue()
        try:
            process.send({"say": number, "text": text})
            yield self._audio(frames)
        finally:
            process.pending.pop(number, None)
            process.send({"cancel": number})
            frames.put((b"D", b""))             # left from another thread: whoever waits for the next piece is let go

    def _audio(self, frames):
        while True:
            kind, payload = frames.get()
            if kind == b"A":
                yield payload
            elif kind == b"D":
                return
            else:
                raise DomainError("voice_unavailable", NOT_SAID if kind == b"E" else CRASHED)

    def _spawn(self):
        """With the lock held."""
        python = self._engine / "venv" / "bin" / "python"
        if not python.is_file() or not (self._engine / "settings.json").is_file():
            self._state, self._problem = "unavailable", NOT_INSTALLED
            self._lock.notify_all()
            return
        env = dict(os.environ, HF_HOME=str(self._engine / "models" / "hf"), HF_HUB_OFFLINE="1",
                   HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false", OMP_NUM_THREADS=str(THREADS),
                   MKL_NUM_THREADS=str(THREADS))
        try:
            # -I: the worker's own folder (with its http.py and mcp.py) stays off the path. -B: nothing is written there.
            popen = subprocess.Popen([str(python), "-I", "-B", str(WORKER), str(self._engine)], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            LOG.warning("The voice process could not be started: %s", exc)
            self._state, self._problem = "unavailable", NOT_LOADED
            self._lock.notify_all()
            return
        self._process = _Process(popen)
        self._state, self._problem = "loading", None
        threading.Thread(target=self._read, args=(self._process,), name="oncall-voice", daemon=True).start()

    def _read(self, process):
        stream = process.popen.stdout
        while True:
            head = stream.read(HEAD.size)
            if len(head) < HEAD.size:
                break
            kind, number, size = HEAD.unpack(head)
            payload = stream.read(size)
            if len(payload) < size:
                break
            if kind in (b"R", b"F"):
                self._loaded(process, None if kind == b"R" else payload.decode("utf-8", "replace"))
            elif (frames := process.pending.get(number)) is not None:
                frames.put((kind, payload))
        stream.close()
        process.close_input()
        self._ended(process, process.popen.wait())

    def _loaded(self, process, failure):
        with self._lock:
            if self._process is not process:
                return
            if failure is None:
                self._state = "ready"
            else:
                LOG.warning("The voice could not be loaded: %s", failure)
                self._state, self._problem = "unavailable", NOT_LOADED
            self._lock.notify_all()
        self._notify()

    def _ended(self, process, code):
        with self._lock:
            process.fail_pending()
            if self._process is not process:              # stopped
                return
            self._process = None
            if self._state == "unavailable":              # it said why it could not load
                return
            LOG.warning("The voice process ended by itself (exit code %s)", code)
            now = time.monotonic()
            again = self._crashed_at is not None and now - self._crashed_at < CRASH_WINDOW
            self._crashed_at = now
            self._state, self._problem = "unavailable", CRASHED_AGAIN if again else CRASHED
            self._lock.notify_all()
        self._notify()
        if again:
            return
        with self._lock:
            if self._state != "unavailable" or self._process is not None:      # stopped or started meanwhile
                return
            self._spawn()
        self._notify()

    def _notify(self):
        """Never with the lock held: the listener may ask for the state."""
        try:
            self._on_change()
        except Exception:
            LOG.exception("The voice's change listener failed")
