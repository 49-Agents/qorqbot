from __future__ import annotations

import base64
import json

from qorqut_context.schema import FULL_HASH, matches
from qorqut_operations.contracts import DomainError, canonical_hash

MAX_OFFSET = 1_000_000


def invalid(field, message):
    return DomainError("validation_error", message, field_errors={field: message})


def bounded(value, field, bounds):
    low, high, default = bounds
    if value is None:
        return default
    if type(value) is not int or not low <= value <= high:
        raise invalid(field, f"{field} must be an integer between {low} and {high}")
    return value


class Pin:
    """The revision and offset a read starts at: those of its cursor, or the asked revision (None: the head) and 0.

    A cursor holds for one operation and scope, which is every argument of the read except the paging ones.
    """

    def __init__(self, operation=None, scope=None, cursor=None, revision=None, field="cursor"):
        if revision is not None and not matches(FULL_HASH, revision):
            raise invalid("revision", "revision must be a full published Git revision")
        self.operation, self.scope, self.revision, self.offset = operation, scope, revision, 0
        self.origin = "revision" if cursor is None else "cursor"
        if cursor is not None:
            self.revision, self.offset = self._decoded(cursor)
            if revision not in (None, self.revision):
                raise invalid(field, "The cursor pins a different revision")

    def _payload(self, revision, offset):
        return {"v": 1, "b": canonical_hash({"operation": self.operation, "scope": self.scope}), "r": revision, "o": offset}

    def _decoded(self, cursor):
        try:
            if not isinstance(cursor, str) or len(cursor) > 1024:
                raise ValueError
            value = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            revision, offset = value["r"], value["o"]
            if (not matches(FULL_HASH, revision) or type(offset) is not int or not 0 <= offset <= MAX_OFFSET
                    or value != self._payload(revision, offset)):
                raise ValueError
            return revision, offset
        except (ValueError, TypeError, KeyError):
            raise DomainError("validation_error", "Invalid or differently scoped Context cursor",
                              field_errors={"cursor": "invalid or differently scoped"}) from None

    def page(self, items, limit, revision):
        """The part of ``items``, a list or text, from the offset on, and its page record for that revision."""
        selected = items[self.offset:self.offset + limit]
        end = self.offset + len(selected)
        cursor = None
        if end < len(items):
            payload = json.dumps(self._payload(revision, end), separators=(",", ":"), sort_keys=True)
            cursor = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
        return selected, {"limit": limit, "returned": len(selected), "has_more": end < len(items), "next_cursor": cursor}
