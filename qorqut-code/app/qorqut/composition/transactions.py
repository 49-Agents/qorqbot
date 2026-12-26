from __future__ import annotations

from qorqut.service.changes import ChangeFeed


def require_change_feed(publisher) -> ChangeFeed:
    if isinstance(publisher, ChangeFeed):
        return publisher
    raise TypeError("The host change publisher is its ChangeFeed")
