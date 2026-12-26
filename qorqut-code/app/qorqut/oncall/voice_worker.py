"""The process that speaks On-call's sentences: ``voice.py`` runs it with the voice engine's own Python.

It loads the model once, then takes one sentence at a time. Standard input carries one JSON object per line,
``{"say": number, "text": ...}`` or ``{"cancel": number}``; standard output carries frames of ``HEAD`` and a payload:
``R`` ready, ``F`` the voice could not be loaded, ``A`` audio of a sentence (signed 16-bit little-endian mono), ``D`` its
end, ``E`` it could not be spoken. It exits when its standard input ends, which is when the service is gone. No text and
no audio is written anywhere else.

It imports nothing of ours: the engine's Python does not have the product installed.
"""

from array import array
from importlib import metadata
import json
import os
import queue
import struct
import sys
import threading
import types

HEAD = struct.Struct(">cII")          # kind, sentence number, payload length
THREADS = 1                           # it shares the service's CPU: with the service busy, one thread keeps up and two do not
WARM_UP = "Ready."
LIGHTENED = "4.0.1"                   # the pocket_tts whose weights and audio were compared bit for bit with lighten()
# Azelma begins a sentence with about 0.4 s of near silence (level about 2 of 32767) and ends it with about 0.2 s. Soft first
# and last sounds (h, f, s, sh) are about 100 and up, so the voice is where 10 ms are above QUIET, and a little is kept around it.
QUIET = 30                            # root mean square of 16-bit samples
WINDOW = 480                          # bytes of 10 ms at 24000 Hz
KEPT = 4 * WINDOW                     # 40 ms
MOST = 80 * WINDOW                    # at the start never more than 800 ms is dropped


def voiced(data, at):
    samples = array("h", data[at:at + WINDOW])
    return sum(sample * sample for sample in samples) > QUIET * QUIET * len(samples)


class Edges:
    """Leaves out the quiet at both ends of one sentence's audio: ``feed`` gives what can be sent so far, ``rest`` what is
    left once the sentence is over. Quiet is held until voice follows, so a pause inside the sentence is sent whole."""

    def __init__(self):
        self.held, self.dropped, self.begun = b"", 0, False

    def feed(self, data):
        self.held += data
        windows = range(0, len(self.held) - WINDOW + 1, WINDOW)
        if not self.begun:
            first = next((at for at in windows if voiced(self.held, at)), None)
            quiet = len(windows) * WINDOW if first is None else first
            cut = min(max(quiet - KEPT, 0), MOST - self.dropped)
            self.held, self.dropped = self.held[cut:], self.dropped + cut
            self.begun = first is not None or self.dropped >= MOST
            if not self.begun:
                return b""
            windows = range(0, len(self.held) - WINDOW + 1, WINDOW)
        end = next((at + WINDOW for at in reversed(windows) if voiced(self.held, at)), 0)
        sent, self.held = self.held[:end], self.held[end:]
        return sent

    def rest(self):
        held, self.held = self.held, b""
        return held[:KEPT] if self.begun else held


def lighten(torch):
    """Leave out what loading the library does that speaking with a ready voice never uses. Call before importing it.
    Any other version of the library is loaded whole: a wrong voice would come without an error."""
    try:
        if metadata.version("pocket_tts") != LIGHTENED:
            return
    except metadata.PackageNotFoundError:
        return
    # ``@torch.compiler.disable`` imports the whole compiler to mark functions that are never compiled here.
    torch.compiler.disable = lambda fn=None, recursive=True: fn if fn is not None else (lambda inner: inner)
    # Only cloning a voice from a recording resamples.
    sys.modules["scipy.signal"] = stub = types.ModuleType("scipy.signal")
    stub.resample_poly = None
    # The random starting weights are all overwritten by the saved ones.
    torch.nn.init.kaiming_uniform_ = torch.nn.init.uniform_ = lambda tensor, *args, **kwargs: tensor


def main(engine):
    out = os.fdopen(os.dup(1), "wb")
    with open(os.devnull, "wb") as nowhere:
        os.dup2(nowhere.fileno(), 1)          # whatever a library prints must not get between the frames
    requests, stops = queue.Queue(), {}

    def send(kind, number=0, payload=b""):
        try:
            out.write(HEAD.pack(kind, number, len(payload)) + payload)
            out.flush()
        except OSError:
            os._exit(0)

    def read():                                # its own thread, so a cancel is seen while a sentence is being made
        for line in sys.stdin.buffer:
            message = json.loads(line)
            if "cancel" in message:
                stop = stops.get(message["cancel"])
                if stop is not None:
                    stop.set()
            else:
                stops[message["say"]] = threading.Event()
                requests.put(message)
        os._exit(0)

    threading.Thread(target=read, daemon=True).start()
    try:
        with open(os.path.join(engine, "settings.json"), encoding="utf-8") as handle:
            voice = json.load(handle)["default_voice"]
        import torch

        lighten(torch)
        from pocket_tts import TTSModel

        torch.set_num_threads(THREADS)         # the library sets 1 when it is imported
        model = TTSModel.load_model()
        state = model.get_state_for_audio_prompt(voice)
    except BaseException as exc:
        send(b"F", payload=f"{type(exc).__name__}: {exc}".encode("utf-8", "replace")[:500])
        return
    send(b"R")
    # After "ready": a sentence asked for meanwhile waits no longer than it did, and nobody else waits for this.
    for _ in model.generate_audio_stream(state, WARM_UP):
        pass
    while True:
        message = requests.get()
        number = message["say"]
        stop = stops[number]
        try:
            if not stop.is_set():
                edges = Edges()
                # A cancelled stream is read to its end, which is at most the chunk being made.
                for chunk in model.generate_audio_stream(state, message["text"], stop=stop):
                    if not stop.is_set():
                        samples = (chunk.detach().cpu().clamp(-1.0, 1.0) * 32767).short()
                        if audio := edges.feed(samples.numpy().tobytes()):
                            send(b"A", number, audio)
                if not stop.is_set() and (audio := edges.rest()):
                    send(b"A", number, audio)
            send(b"D", number)
        except Exception as exc:
            send(b"E", number, type(exc).__name__.encode())
        del stops[number]


if __name__ == "__main__":
    main(sys.argv[1])
