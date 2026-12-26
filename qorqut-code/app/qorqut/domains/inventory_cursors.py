"""Short, process-local continuation handles for startup inventory pages."""

from collections import OrderedDict
from copy import deepcopy
import json
import re
import secrets
import threading
import time

from qorqut_operations.contracts import DomainError


_HANDLE = re.compile(r"^i[A-Za-z0-9_-]{15}$")
_MAX_HANDLES = 4096
_LIFETIME_SECONDS = 15 * 60


class InventoryCursors:
    """Bounded cache of positions and their scope directory; handles carry no authority and expire on restart."""

    def __init__(self):
        self._entries = OrderedDict()
        self._by_position = {}
        self._lock = threading.Lock()

    def _prune(self, now):
        for token, (_, expires, position_key) in list(self._entries.items()):
            if expires <= now:
                self._entries.pop(token, None)
                if self._by_position.get(position_key) == token:
                    self._by_position.pop(position_key, None)
        while len(self._entries) > _MAX_HANDLES:
            token, (_, _, position_key) = self._entries.popitem(last=False)
            if self._by_position.get(position_key) == token:
                self._by_position.pop(position_key, None)

    def issue(self, binding, positions, scopes):
        now = time.monotonic()
        position_key = (binding, json.dumps([positions, scopes], sort_keys=True, separators=(",", ":")))
        with self._lock:
            self._prune(now)
            existing = self._by_position.get(position_key)
            if existing is not None:
                self._entries.move_to_end(existing)
                return existing
            token = "i" + secrets.token_urlsafe(12)[:15]
            while token in self._entries:
                token = "i" + secrets.token_urlsafe(12)[:15]
            self._entries[token] = ((binding, deepcopy(positions), deepcopy(scopes)), now + _LIFETIME_SECONDS,
                                    position_key)
            self._by_position[position_key] = token
            self._prune(now)
        return token

    def resolve(self, token, binding):
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            entry = self._entries.get(token)
            if entry is None:
                raise DomainError("inventory_cursor_expired",
                    "Inventory continuation expired or is unavailable; restart with inventory=true and no inventory_after")
            (saved_binding, positions, scopes), _, _ = entry
            if saved_binding != binding:
                raise DomainError("validation_error", "Inventory cursor does not match this agent or scope")
            # Keep handles replayable for their fixed lifetime; access does not extend expiry.
            self._entries.move_to_end(token)
            return deepcopy(positions), deepcopy(scopes)


inventory_cursors = InventoryCursors()


def is_handle(value):
    return isinstance(value, str) and _HANDLE.fullmatch(value) is not None
