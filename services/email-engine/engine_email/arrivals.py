"""New-mail arrivals: one loop over every connected account.

Every ``EMAIL_ARRIVAL_SECONDS`` (default 600, minimum 60) the loop asks each account's provider for inbox mail that arrived
since that account's cursor and records sender, subject and ids (never a body) in the ``arrivals`` table. The engine wakes no
agent and sends nothing; Qorqbot reads ``GET /arrivals`` and decides what to tell anyone.

Rules this module keeps:
- A new account's first pass stores the cursor and records nothing: only mail that arrives after connecting is noted.
- Items and the new cursor are saved in one transaction, so a crash never loses or repeats a note.
- A failing account is skipped with its state set; it never stops the loop or any other account.
- Rows are pruned after 14 days."""

import logging
from datetime import datetime, timedelta, timezone

from .accounts import safe_code, state_for
from .fastmail import ProviderError

RETENTION_DAYS = 14
_LOG = logging.getLogger(__name__)


def clean_result(result):
    """Validate a provider's ``account_arrivals`` answer; anything unexpected is a provider failure, not a crash."""
    if not isinstance(result, dict) or not isinstance(result.get("items"), list):
        raise ProviderError("invalid_account_arrivals_response")
    cursor = result.get("cursor")
    if not isinstance(cursor, str) or not cursor or len(cursor) > 2000:
        raise ProviderError("invalid_account_arrivals_response")
    items = []
    for item in result["items"]:
        if not isinstance(item, dict):
            raise ProviderError("invalid_account_arrivals_response")
        message_id, sender, subject = item.get("message_id"), item.get("sender"), item.get("subject")
        thread_id, received = item.get("thread_id"), item.get("received_at")
        if (not isinstance(message_id, str) or not 1 <= len(message_id) <= 255 or not isinstance(sender, str)
                or not isinstance(subject, str) or not (thread_id is None or isinstance(thread_id, str))
                or not (received is None or isinstance(received, str))):
            raise ProviderError("invalid_account_arrivals_response")
        items.append({"message_id": message_id, "thread_id": thread_id, "sender": sender, "subject": subject,
            "received_at": received})
    return cursor, items


class Arrivals:
    def __init__(self, store, accounts, *, clock=None):
        self.store, self.accounts = store, accounts
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def run_once(self):
        """One pass over every account, then the 14-day prune. Never raises for one account's failure."""
        recorded = 0
        for entry in self.accounts.snapshot():
            recorded += self.run_account(entry)
        try:
            self.store.prune_arrivals((self.clock() - timedelta(days=RETENTION_DAYS)).isoformat())
        except Exception:
            _LOG.warning("Pruning old new-mail records failed")
        return recorded

    def run_account(self, entry):
        """One pass for one account. Returns how many new rows were recorded (0 on failure)."""
        with entry.lock:
            if getattr(entry, "removed", False):
                return 0
            try:
                cursor = self.store.arrival_cursor(entry.account_id)
                new_cursor, items = clean_result(entry.provider.account_arrivals(cursor))
                address = entry.address_or_empty() or entry.kind  # a Fastmail login name is read from its session
                # First pass for this account: remember the position, note nothing.
                inserted = self.store.record_arrivals(entry.account_id, entry.kind, address, new_cursor,
                    [] if cursor is None else items, recorded_at=self.clock().isoformat())
            except ProviderError as exc:
                entry.state = state_for(exc)
                _LOG.warning("New-mail pass failed for a %s account: %s", entry.kind, safe_code(exc))
                return 0
            except Exception:
                # Never log the exception text: it could carry an address or a header from the provider.
                entry.state = "unreachable"
                _LOG.warning("New-mail pass failed for a %s account: unexpected error", entry.kind)
                return 0
            entry.state = "ready"
            return inserted

    def baseline(self, entry):
        """Take an account's starting position now, if it has none, so mail arriving before the next scheduled pass
        is still noted. Used when an account is handed over."""
        if self.store.arrival_cursor(entry.account_id) is None:
            self.run_account(entry)
