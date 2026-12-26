"""The standing policy of the inbox operations, as data.

Every agent may use these operations whatever its role; each one still checks the caller's current scope and authorization
when it runs, so the default only removes the need for a role grant. The host reads ``INBOX_OPERATIONS`` at the position it
already holds among its standing defaults (after an explicit override, before the shared-context reads) and keeps no copy of the
names."""

from __future__ import annotations

INBOX_OPERATIONS = frozenset({
    "inbox_list", "inbox_acknowledge", "inbox_resolve", "inbox_subscribe",
    "inbox_unsubscribe", "inbox_subscriptions_list",
    "agents_message_send", "agents_messages_list", "agents_message_recipients",
})
