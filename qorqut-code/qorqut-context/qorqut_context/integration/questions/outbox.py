from __future__ import annotations

from bisect import bisect_right
import os
import re
import threading

from qorqut_context import Conflict, ContextError

from .store import QuestionError, QuestionStoreError

BATCH_LIMIT = 16
ERROR_LIMIT = 5


class QuestionOutbox:
    """Moves the question batches of published events from the runtime of the Context into the store."""

    def __init__(self, context, pipeline, store, *, limit: int = BATCH_LIMIT):
        if type(limit) is not int or limit < 1:
            raise ValueError("The question outbox needs a positive batch limit")
        self.context, self.pipeline, self.store, self.limit = context, pipeline, store, limit
        self.last = None
        self._position = ""
        self._guard = threading.Lock()

    def directory(self):
        return self.context.runtime / "questions"

    def pending(self) -> list[str]:
        try:
            names = os.listdir(self.directory())
        except FileNotFoundError:
            return []
        return sorted(name[:-5] for name in names if re.fullmatch(r"[a-z0-9]{5}\.json", name))

    def drain(self) -> dict:
        """Delivers up to ``limit`` batches; a batch that fails stays for a later call and is reported, not raised."""
        if not self._guard.acquire(blocking=False):
            return {"status": "busy"}
        try:
            self.last = self._drain()
            return self.last
        finally:
            self._guard.release()

    def diagnostics(self) -> dict:
        return {"last": self.last, "limit": self.limit}

    def _drain(self):
        outcome = {"status": "drained", "examined": 0, "delivered": 0, "inserted": 0, "waiting": 0, "failed": 0, "errors": []}

        def failed(event_id, stage, error):
            outcome["failed"] += 1
            if len(outcome["errors"]) < ERROR_LIMIT:
                label = type(error).__name__
                # Only these messages are known to hold no question text.
                if isinstance(error, (QuestionError, QuestionStoreError, ContextError)):
                    label = f"{label}: {error}"[:200]
                outcome["errors"].append({"event_id": event_id, "stage": stage, "error": label})

        try:
            waiting = self.pending()
        except OSError as error:
            failed(None, "list", error)
            return {**outcome, "status": "list_failed"}
        # Starts behind the last batch of the previous call, so batches that keep failing do not hold up the others.
        start = bisect_right(waiting, self._position)
        for event_id in (waiting[start:] + waiting[:start])[:self.limit]:
            self._position = event_id
            outcome["examined"] += 1
            stage = "question_output"
            try:
                output = self.pipeline.question_output(event_id)
                questions, commit = output["questions"], output["published_commit"]
                if questions:
                    stage = "deliver"
                    inserted = self.store.deliver(event_id, commit, questions)["inserted"]
                    stage = "acknowledge"
                    self.pipeline.acknowledge_question_output(event_id, commit)
                    outcome["delivered"] += 1
                    outcome["inserted"] += inserted
            except Conflict:
                outcome["waiting"] += 1
            except Exception as error:
                failed(event_id, stage, error)
        return outcome
