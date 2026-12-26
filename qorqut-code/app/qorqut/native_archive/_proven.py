"""In-memory proof of the already hashed bytes of each payload, so that later verifications hash only what follows."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace
import threading
import time

FULL_VERIFY_SECONDS = 900.0
LINEAGES = 512
MARKS = 64


@dataclass
class Proof:
    identity: tuple  # (device, inode) of the payload
    length: int
    hasher: object
    marks: dict  # length -> digest computed there
    verified_at: float


class Proofs:
    def __init__(self, *, clock=time.monotonic, full_every: float = FULL_VERIFY_SECONDS, lineages: int = LINEAGES,
                 marks: int = MARKS):
        self.clock, self.full_every, self._lineages, self._marks = clock, full_every, lineages, marks
        self._proofs: OrderedDict = OrderedDict()
        self._guard = threading.Lock()

    def _expired(self, proof):
        return self.clock() - proof.verified_at >= self.full_every

    def resume(self, key, identity, size: int) -> Proof | None:
        """A private copy of a proof that still applies."""
        with self._guard:
            proof = self._proofs.get(key)
            if proof is None:
                return None
            if proof.identity != identity or size < proof.length:
                del self._proofs[key]
                return None
            if self._expired(proof):
                return None
            self._proofs.move_to_end(key)
            return replace(proof, hasher=proof.hasher.copy(), marks=dict(proof.marks))

    def record(self, key, identity, length: int, hasher, marks: dict, *, continued: Proof | None = None) -> None:
        """``continued`` extends that proof, keeping its lifetime, unless it was replaced meanwhile."""
        with self._guard:
            proof = self._proofs.get(key)
            if proof is not None and proof.identity != identity:
                proof = None
            if continued is not None:
                if proof is None or proof.verified_at != continued.verified_at:
                    return
                if length > proof.length:
                    proof.length, proof.hasher = length, hasher.copy()
            elif proof is None or self._expired(proof) or length >= proof.length:
                proof = self._proofs[key] = Proof(identity, length, hasher.copy(), OrderedDict(), self.clock())
            for mark in sorted(marks):
                proof.marks[mark] = marks[mark]
                proof.marks.move_to_end(mark)
            while len(proof.marks) > self._marks:
                proof.marks.popitem(last=False)
            self._proofs.move_to_end(key)
            while len(self._proofs) > self._lineages:
                self._proofs.popitem(last=False)

    def forget(self, key=None) -> None:
        with self._guard:
            if key is None:
                self._proofs.clear()
            else:
                self._proofs.pop(key, None)


PROOFS = Proofs()
