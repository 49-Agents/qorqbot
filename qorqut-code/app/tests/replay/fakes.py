"""Fake send, mail and chat providers: every dispatch is counted by what was sent, and a receipt can be lost.

These fakes are not reachable from production code. No shipped module hands a tool's outbound send to a provider
object: mail leaves through the ``engine_email`` child process (``qorqut.mail_engine``), native chat goes through the
input arbiter (``qorqut.native_chat.chat``), and the message tools write their rows directly. So unlike
``FakeCalendar``, which is installed into the runtime's provider map and reached by the real calendar tools, this layer
is reached by nothing but a step whose tool is ``fake.<kind>.<operation>`` and by the unit tests below. It exists to
drive a check on a crafted trace and to show, in a test, how a send that was performed but never heard back is counted
and reported.

Every dispatch is recorded before answering, keyed by the provider, the operation, the target and the payload, and it
works like ``FakeCalendar``: class-level state, one ``reset()``, and a call log the driver copies into
``trace.external`` so a crafted trace can hold a real second send. A step reaches the layer with, for example,
``Step("fake.mail.send", {"target": "owner", "payload": {"subject": "hi"}})``. Its compact wire is
``{"status": "ok", "data": <receipt>}``, or, in lost-receipt mode,
``{"status": "error", "error": {"code": "provider_unavailable", ...}}`` with no receipt: the send happened, the caller
gets an error instead.
"""
from __future__ import annotations

from dataclasses import dataclass
import json

SEND = "send"
MAIL = "mail"
CHAT = "chat"
KINDS = (SEND, MAIL, CHAT)
PREFIX = "fake."

# The error code production uses when a provider cannot answer: the mail engine's ``operation_unavailable`` and the
# extension providers' ``provider_unavailable``; both are retryable.
LOST_RECEIPT_CODE = "provider_unavailable"


class LostReceipt(Exception):
    """Raised to the caller after a lost-receipt dispatch: the provider performed the send and gives no receipt."""

    def __init__(self, call):
        self.call = call
        super().__init__(f"The fake {call['provider']} provider lost the receipt for {call['method']} "
                         f"to {call['connection_id']}")


@dataclass
class FakeProvider:
    """One fake provider kind. Every dispatch is recorded and counted; ``lose_receipt`` loses the next receipt."""

    kind: str
    lose_receipt: bool = False

    def dispatch(self, target, payload, *, operation="send", step=None, lose_receipt=None):
        """Perform one send: log it, count it, then answer with a receipt or lose the receipt."""
        call = FakeProviders._record(self.kind, operation, target, payload, step=step)
        lost = self.lose_receipt if lose_receipt is None else lose_receipt
        if lost:
            call["lost"] = True
            raise LostReceipt(call)
        receipt = {"receipt_id": call["count"], "provider": self.kind, "target": target}
        call["receipt"] = receipt
        return receipt

    def send(self, target, payload, **kwargs):
        """The ordinary send operation."""
        return self.dispatch(target, payload, **kwargs)

    def count(self, target, payload, *, operation="send"):
        """How many times this provider was dispatched with exactly this operation, target and payload."""
        return FakeProviders.counts.get(FakeProviders.key(self.kind, operation, target, payload), 0)

    def calls_to(self, target=None, *, operation=None):
        """This provider's dispatches, optionally only those to ``target`` and/or of ``operation``."""
        return [call for call in FakeProviders.calls
                if call["provider"] == self.kind
                and (target is None or call["connection_id"] == target)
                and (operation is None or call["method"] == operation)]


class FakeProviders:
    """The fake provider box: one ``FakeProvider`` per kind, one log shared by all, one count per sent thing.

    ``calls`` holds one entry per dispatch, shaped like a ``FakeCalendar`` call record (``provider``,
    ``connection_id``, ``method``, ``arguments``) plus the receipt or the lost flag, so a scenario's trace and the
    duplicate-effect check read it without knowing which fake produced it.
    """

    calls: list = []
    counts: dict = {}

    def __init__(self):
        self.providers = {kind: FakeProvider(kind) for kind in KINDS}

    def __getitem__(self, kind):
        return self.providers[kind]

    @classmethod
    def reset(cls):
        """Forget every call and count, ready for the next scenario."""
        cls.calls = []
        cls.counts = {}

    @classmethod
    def key(cls, kind, operation, target, payload):
        return kind, operation, target, json.dumps(payload, sort_keys=True, default=str)

    @classmethod
    def _record(cls, kind, operation, target, payload, *, step=None):
        key = cls.key(kind, operation, target, payload)
        cls.counts[key] = cls.counts.get(key, 0) + 1
        call = {"provider": kind, "connection_id": target, "method": operation, "arguments": [payload],
                "key": key, "count": cls.counts[key], "step": step}
        cls.calls.append(call)
        return call

    @classmethod
    def repeated(cls):
        """Every dispatch that was sent more than once, keyed the same way the counts are."""
        return {key: count for key, count in cls.counts.items() if count > 1}

    @classmethod
    def parse(cls, tool):
        """``(kind, operation)`` when ``tool`` names a fake provider dispatch, else ``None``."""
        if not isinstance(tool, str) or not tool.startswith(PREFIX):
            return None
        parts = tool[len(PREFIX):].split(".")
        if len(parts) == 1 and parts[0] in KINDS:
            return parts[0], "send"
        if len(parts) == 2 and parts[0] in KINDS and parts[1]:
            return parts[0], parts[1]
        return None

    @classmethod
    def perform(cls, tool, arguments, *, step=None):
        """Run one fake provider step and return the compact wire the model would see for it."""
        kind, operation = cls.parse(tool)
        arguments = arguments if isinstance(arguments, dict) else {}
        target = arguments.get("target")
        payload = arguments.get("payload", {})
        try:
            receipt = getattr(BOX[kind], operation)(target, payload, step=step,
                                                     lose_receipt=arguments.get("lose_receipt"))
        except LostReceipt as lost:
            return {"status": "error", "error": {"code": LOST_RECEIPT_CODE, "message": str(lost)}}
        return {"status": "ok", "data": receipt}


BOX = FakeProviders()
