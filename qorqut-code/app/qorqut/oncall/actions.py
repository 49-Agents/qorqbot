"""On-call's own record of what it did: ``actions.jsonl``.

The database tells what On-call sent from what the owner sent by the idempotency key. This file says which words of the
owner led to each act: one line before the act, one with its outcome. The first line is what allows the act, so when it
cannot be written nothing is done. It is the owner's private record, and no agent reads it.
"""

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import uuid

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import private_files

from .ports import KEY_PREFIX

LOG = logging.getLogger(__name__)
FILE = "actions.jsonl"
_WRITING = threading.Lock()  # one line at a time, whichever tool module writes it
_MARKED = re.compile(re.escape(KEY_PREFIX) + r"[\w.-]+-[0-9a-f]{32}")


def new_key(session) -> str:
    """The idempotency key of one act of this session."""
    return f"{KEY_PREFIX}{session.id}-{uuid.uuid4().hex}"


def unmarked(text: str | None) -> str | None:
    """``text`` as an agent may read it: an On-call key in it reads as an id of the kind the dashboard makes, always the
    same for the same key. Whatever shows an agent a source key or a receipt's key passes it through here."""
    if not text or KEY_PREFIX not in text:
        return text
    return _MARKED.sub(lambda found: str(uuid.UUID(bytes=hashlib.sha256(found[0].encode()).digest()[:16], version=4)), text)


def action_log(parts) -> "ActionLog":
    """The log of this installation, in ``<operations>/.runtime/oncall/``."""
    return ActionLog(parts.paths.runtime / "oncall")


def ids_in(value) -> dict:
    """The record ids an operation's answer carries, by where it carries them: what an act made or changed."""
    found = {}

    def walk(node, path, depth):
        if len(found) >= 20 or depth > 3:
            return
        if isinstance(node, Mapping):
            for key, item in node.items():
                here = f"{path}.{key}" if path else key
                if isinstance(item, str) and (key == "id" or key.endswith("_id")) and key != "request_id":
                    found[here] = item
                else:
                    walk(item, here, depth + 1)
        elif isinstance(node, (list, tuple)):
            for position, item in enumerate(node[:3]):
                walk(item, f"{path}.{position}", depth + 1)

    walk(value, "", 0)
    return found


@dataclass
class Act:
    """What the caller learned from its act: the ids it made or changed, and the code of a refusal it was answered."""

    ids: dict = field(default_factory=dict)
    error: str | None = None


class ActionLog:
    """``folder``: On-call's private runtime folder."""

    def __init__(self, folder):
        self.folder = Path(folder)

    @contextmanager
    def act(self, session, tool, target, key, owner):
        """Write the intent, run the block, write the outcome. ``owner`` is the ``OwnerMessage`` that led to the act, or
        ``None``. The block fills the yielded ``Act``."""
        base = {"session": session.id, "tool": tool, "target": target, "key": key}
        words = None if owner is None else {"sequence": owner.sequence, "text": owner.text, "at": owner.at}
        try:
            self._append({"time": utc_now(), **base, "stage": "intent", "owner": words})
        except OSError as exc:
            LOG.exception("The On-call action log cannot be written")
            raise DomainError("operation_unavailable", "The action log cannot be written, so nothing was done") from exc
        act = Act()
        try:
            yield act
        except DomainError as exc:
            self._outcome(base, "refused", act, exc.code)
            raise
        except BaseException:
            self._outcome(base, "failed", act, None)
            raise
        self._outcome(base, "refused" if act.error else "done", act, act.error)

    def _outcome(self, base, status, act, error):
        # The act has already happened or been refused: a log that fails now must not turn that into another answer.
        try:
            self._append({"time": utc_now(), **base, "stage": "outcome", "status": status, "ids": act.ids,
                          **({"error": error} if error else {})})
        except Exception:
            LOG.exception("The outcome of an On-call act was not logged: %s %s", base["tool"], base["key"])

    def _append(self, record):
        line = (json.dumps(record, ensure_ascii=False, default=str) + "\n").encode("utf-8", "replace")
        with _WRITING:
            private_files.make_private_directory(self.folder, parents=True)
            with private_files.open_private_file(self.folder, FILE, append=True) as stream:
                stream.write(line)
                stream.flush()
                os.fsync(stream.fileno())
