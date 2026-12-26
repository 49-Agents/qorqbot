"""The Telegram a store was made with while it was a host extension, for the tests that build one.

Telegram follows the extension contract now and declares only ``tables()``, so the real
``qorqut_telegram.extension.Telegram`` can no longer make the store an installation made before the join carries: that
store's shape is the frozen storage of ``retired_storage``, byte-equal to what the host shipped then. This stand-in
selects exactly that storage, under the extension's own id, and nothing else. It is a test helper and not a shape for
the real extension: giving Telegram a ``storage()`` again is what the join removed.
"""
from qorqut.composition import retired_storage
from qorqut.extensions import Extension

ID = "telegram"
# What a store made while Telegram was a host extension carries: the frozen copy.
STORAGE = retired_storage.GROUPS[ID]


class PredecessorTelegram(Extension):
    """Telegram as a start composed it while it was a host extension: its frozen storage, under its own id."""

    id = ID

    def storage(self):
        return STORAGE


def predecessor():
    """A new instance to select, as a selection takes one for an extension."""
    return PredecessorTelegram()