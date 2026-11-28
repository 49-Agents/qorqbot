"""The extension's one optional setting, kept in its private folder.

Qorqbot gives treg one private folder on the installation (``runtime.extension_private("treg")``). The key set-up
keeps the owner's key there as ``setup.json``; the extension reads it only for a call that needs treg. This module owns
the other file, ``settings.json``, which holds the most treg may charge for one lookup that runs without the owner's
approval (default 1.00 US dollars, which is also the most):

    {"lookup_ceiling_usd": 0.25}

A missing file means the default. A file that cannot be read, names another setting or holds a value outside the rules
is refused with one fixed sentence when a call needs the ceiling. Nothing here is read at start; the factory, the load
and ``install`` touch no file.
"""

from __future__ import annotations

import json

from qorqut_operations.contracts import DomainError

SETTINGS_FILE = "settings.json"
KEYS = frozenset({"lookup_ceiling_usd"})
DEFAULT_CEILING_USD = 1.00
MAX_CEILING_USD = 1.00
INVALID = ("treg's lookup ceiling cannot be read: settings.json in treg's private folder is damaged or holds a value "
           "outside 0 to 1.00. Tell the owner.")


def ceiling(folder) -> float:
    """The ceiling for one lookup, read from the extension's private folder now.

    ``folder`` is the extension's ``PrivateFolder``. A missing file answers the default; a file that cannot be read or
    holds anything but a number above 0 and at most 1.00 is refused with ``INVALID``."""
    try:
        data = folder.read(SETTINGS_FILE, max_bytes=4096)
    except DomainError:
        raise DomainError("invalid_configuration", INVALID) from None
    if data is None:
        return DEFAULT_CEILING_USD
    try:
        saved = json.loads(data)
    except ValueError:
        raise DomainError("invalid_configuration", INVALID) from None
    if not isinstance(saved, dict) or set(saved) - KEYS:
        raise DomainError("invalid_configuration", INVALID)
    value = saved.get("lookup_ceiling_usd", DEFAULT_CEILING_USD)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= MAX_CEILING_USD:
        raise DomainError("invalid_configuration", INVALID)
    return float(value)