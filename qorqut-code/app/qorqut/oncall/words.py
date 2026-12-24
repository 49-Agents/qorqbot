"""The replies being written in a call, for the streams of the call's page.

Held in memory only: a reply becomes an entry of the conversation when it is whole, or as written when it ends early. Every
change gets a number, so a connection reads only what is new to it.
"""

from __future__ import annotations

import threading

KEPT = 20                       # finished replies still held for a connection that has not read them


class Words:
    def __init__(self):
        self._lock = threading.Lock()
        self._replies: dict = {}            # key -> (number, text, done), oldest reply first
        self._number = 0                    # never goes back, so it stays good across sessions

    def add(self, key, piece) -> None:
        with self._lock:
            _, text, done = self._replies.get(key, (0, "", False))
            if not done and piece:
                self._put(key, text + piece, False)

    def done(self, key, text) -> None:
        """The reply under ``key`` is whole. It is told once, also when nothing was told of it while it was written."""
        with self._lock:
            if not self._replies.get(key, (0, "", False))[2]:
                self._put(key, text, True)
                finished = [item for item, value in self._replies.items() if value[2]]
                for item in finished[:-KEPT]:
                    del self._replies[item]

    def unfinished(self) -> list:
        with self._lock:
            return [(key, text) for key, (_, text, done) in self._replies.items() if not done]

    def since(self, number=None) -> tuple:
        """``(number to ask with next, [{key, text, done}])``: what changed after ``number``. A new connection (None) gets
        the replies still being written."""
        with self._lock:
            found = [{"key": key, "text": text, "done": done} for key, (changed, text, done) in self._replies.items()
                     if (not done if number is None else changed > number)]
            return self._number, found

    def clear(self) -> None:
        with self._lock:
            self._replies = {}

    def _put(self, key, text, done):
        self._number += 1
        self._replies[key] = (self._number, text, done)
