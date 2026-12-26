from __future__ import annotations

import re

RECORD_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
# A short record id or a commit: seven hex characters or more, with a digit and a letter.
_SHORT_ID = re.compile(r"(?<![0-9A-Za-z_])(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,}(?![0-9A-Za-z_])", re.IGNORECASE)
_REVISION = re.compile(r"(?i:\brev(?:ision)?\.?\s*#?\d+\b)|\br\d{2,}\b")


def problem(text: str) -> str | None:
    """Why ``text`` is not fit for the owner to read, or None."""
    if RECORD_ID.search(text) or _SHORT_ID.search(text):
        return "it names a record by identifier"
    return "it quotes a record revision" if _REVISION.search(text) else None
