"""The host puts each of these runs at its own position of the catalog."""

from qorqut_operations.application.registry import CatalogEntry


def _entries(effect_kind, *names):
    return tuple(CatalogEntry(name, False, effect_kind) for name in names)


MUTATION_ENTRIES = _entries("records", "inbox_acknowledge", "inbox_resolve", "inbox_subscribe", "inbox_unsubscribe", "agents_message_send")
READ_ENTRIES = _entries("read", "inbox_list", "inbox_subscriptions_list", "agents_messages_list", "agents_message_recipients")
BROADCAST_READ_ENTRIES = ()
