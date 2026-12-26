import logging
from datetime import datetime, timedelta, timezone

from .accounts import safe_code, state_for
from .fastmail import ProviderError

RETENTION_DAYS = 14
LOG = logging.getLogger(__name__)


def checked(result):
    """The (cursor, items) of a provider answer; an unexpected shape is a provider failure."""
    def text(value, longest=float("inf"), shortest=0):
        return isinstance(value, str) and shortest <= len(value) <= longest

    fields = ("message_id", "thread_id", "sender", "subject", "received_at")
    if isinstance(result, dict) and text(result.get("cursor"), 2000, 1) and isinstance(result.get("items"), list):
        items = [{key: item.get(key) for key in fields} for item in result["items"] if isinstance(item, dict)]
        if len(items) == len(result["items"]) and all(text(item["message_id"], 255, 1) and text(item["sender"])
                and text(item["subject"]) and all(item[key] is None or text(item[key]) for key in ("thread_id", "received_at"))
                for item in items):
            return result["cursor"], items
    raise ProviderError("invalid_account_arrivals_response")


class Arrivals:
    def __init__(self, store, accounts, *, clock=None):
        self.store, self.accounts = store, accounts
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def run_once(self):
        recorded = sum(self.run_account(entry) for entry in self.accounts.snapshot())
        try:
            self.store.prune_arrivals((self.clock() - timedelta(days=RETENTION_DAYS)).isoformat())
        except Exception:
            LOG.warning("Pruning old new-mail records failed")
        return recorded

    def run_account(self, entry):
        """The number of messages recorded; a failure only changes the state of this account."""
        with entry.lock:
            if getattr(entry, "removed", False):
                return 0
            try:
                cursor = self.store.arrival_cursor(entry.account_id)
                position, items = checked(entry.provider.account_arrivals(cursor))
                # The first pass only fixes the position: mail from before the connection is not an arrival.
                recorded = self.store.record_arrivals(entry.account_id, entry.kind, entry.address_or_empty() or entry.kind,
                    position, [] if cursor is None else items, recorded_at=self.clock().isoformat())
                entry.state = "ready"
                return recorded
            except Exception as exc:
                known = isinstance(exc, ProviderError)
                entry.state = state_for(exc) if known else "unreachable"
                # The text of an unknown exception could carry an address or a header.
                LOG.warning("New-mail pass failed for a %s account: %s", entry.kind, safe_code(exc) if known else "unexpected error")
                return 0

    def baseline(self, entry):
        """Fixes the position of a new account now rather than at the next pass."""
        if self.store.arrival_cursor(entry.account_id) is None:
            self.run_account(entry)
