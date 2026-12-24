"""On-call's voice process, run as it is, with a stand-in for the speech library and its tensors."""
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import threading
import time
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.errors import DomainError

from qorqut.oncall.voice import CRASHED_AGAIN, NOT_INSTALLED, NOT_LOADED, Voice
from qorqut.oncall.voice_worker import KEPT, MOST, Edges

TORCH = """from types import SimpleNamespace
compiler, nn = SimpleNamespace(), SimpleNamespace(init=SimpleNamespace())
def set_num_threads(count):
    pass
"""
# A sentence gives one chunk per word; "long" streams until it is cancelled, "crash" kills the process.
LIBRARY = '''
import os, time
import torch

assert not hasattr(torch.compiler, "disable")     # a library of an untested version is loaded whole

class Chunk:
    def __init__(self, data):
        self.data = data
    def __mul__(self, factor):
        return self
    def clamp(self, low, high):
        return self
    def detach(self):
        return self
    cpu = short = numpy = detach
    def tobytes(self):
        return self.data

class TTSModel:
    @classmethod
    def load_model(cls):
        return cls()
    def get_state_for_audio_prompt(self, voice):
        if voice != "azelma":
            raise ValueError("no such voice")
    def generate_audio_stream(self, state, text, stop=None):
        if text == "crash":
            os._exit(3)
        if text == "long":
            while not stop.is_set():
                time.sleep(0.01)
                yield Chunk(b".." * 480)
            return
        for word in text.split():
            yield Chunk(word.encode())
'''


class VoiceTests(unittest.TestCase):
    def engine(self, voice="azelma"):
        root = Path(self.folder.name)
        fakes, engine = root / "fakes", root / "engine"
        fakes.mkdir()
        (engine / "venv" / "bin").mkdir(parents=True)
        (fakes / "torch.py").write_text(TORCH)
        (fakes / "pocket_tts.py").write_text(LIBRARY)
        (engine / "settings.json").write_text(json.dumps({"default_voice": voice}))
        python = engine / "venv" / "bin" / "python"
        # Takes the place of the engine's Python: drops -I and -B, so the stand-ins can be put on the path.
        python.write_text(f"#!/bin/sh\nshift 2\nPYTHONPATH={shlex.quote(str(fakes))} "
                          f"exec {shlex.quote(sys.executable)} -P -B \"$@\"\n")
        python.chmod(0o755)
        return engine

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.changes = []

    def voice(self, engine):
        voice = Voice(engine, on_change=lambda: self.changes.append(voice.state()[0]))
        self.addCleanup(voice.stop)
        return voice

    def wait(self, voice, state):
        deadline = time.monotonic() + 10
        while voice.state()[0] != state:
            self.assertLess(time.monotonic(), deadline, voice.state())
            time.sleep(0.01)

    def spoken(self, voice, text):
        with voice.say(text) as audio:
            return b"".join(audio)

    def test_speaks_cancels_and_stops(self):
        voice = self.voice(self.engine())
        self.assertEqual(("off", None), voice.state())
        voice.start()
        self.assertEqual(b"onetwo", self.spoken(voice, "one two"))       # asked while loading: it waits
        self.assertEqual(("ready", None), voice.state())
        with voice.say("long") as audio:
            self.assertEqual(b"..", next(audio)[:2])
        self.assertEqual(b"next", self.spoken(voice, "next"))            # the cancelled one no longer runs
        with voice.say("long") as running:
            next(running)
            with voice.say("waits") as waiting:                          # left from here while another thread reads it
                reader = threading.Thread(target=lambda: list(waiting))
                reader.start()
        reader.join(5)
        self.assertFalse(reader.is_alive())
        process = voice._process.popen
        failed = []

        def listen():
            try:
                with voice.say("long") as audio:
                    for _ in audio:
                        pass
            except DomainError as exc:
                failed.append(exc.code)

        listener = threading.Thread(target=listen)
        listener.start()
        time.sleep(0.1)
        voice.stop()
        listener.join(5)
        self.assertEqual(["voice_unavailable"], failed)
        self.assertEqual(0, process.poll())                              # it left by itself when its input ended
        self.assertEqual(["loading", "ready", "off"], self.changes)
        with self.assertRaises(DomainError):
            self.spoken(voice, "late")

    def test_a_crash_is_restarted_once(self):
        voice = self.voice(self.engine())
        voice.start()
        self.wait(voice, "ready")
        with self.assertRaises(DomainError):
            self.spoken(voice, "crash")
        self.wait(voice, "ready")
        self.assertEqual(b"back", self.spoken(voice, "back"))
        with self.assertRaises(DomainError):
            self.spoken(voice, "crash")
        self.wait(voice, "unavailable")
        time.sleep(0.2)
        self.assertEqual(("unavailable", CRASHED_AGAIN), voice.state())
        voice.stop()
        voice.start()                                                    # the next call tries again
        self.wait(voice, "ready")

    def test_only_the_quiet_at_a_sentences_ends_is_left_out(self):
        def pcm(level, ms):
            return level.to_bytes(2, "little", signed=True) * (24 * ms)

        edges = Edges()
        sent = [edges.feed(pcm(2, 80)), edges.feed(pcm(2, 320) + pcm(60, 30)), edges.feed(pcm(2, 100)),
                edges.feed(pcm(2, 100)), edges.feed(pcm(60, 20) + pcm(2, 250))]
        # A soft beginning stays; a pause inside is held until the voice follows and then sent whole.
        self.assertEqual([b"", pcm(2, 40) + pcm(60, 30), b"", b"", pcm(2, 200) + pcm(60, 20)], sent)
        self.assertEqual(pcm(2, 40), edges.rest())
        edges = Edges()
        sent = b"".join(edges.feed(pcm(2, 80)) for _ in range(15)) + edges.feed(pcm(60, 10))
        self.assertEqual(len(pcm(2, 1210)) - MOST, len(sent))
        self.assertLess(KEPT, len(sent))

    def test_missing_or_unloadable_engine(self):
        voice = self.voice(os.path.join(self.folder.name, "nowhere"))
        voice.start()
        self.assertEqual(("unavailable", NOT_INSTALLED), voice.state())
        voice = self.voice(self.engine("nobody"))
        voice.start()
        with self.assertRaises(DomainError):
            self.spoken(voice, "one")
        self.assertEqual(("unavailable", NOT_LOADED), voice.state())


if __name__ == "__main__":
    unittest.main()
