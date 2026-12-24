"""Telegram's tables for a test store of this folder.

The extension itself declares no tables any more (the contract-clean ``qorqut_telegram.tables`` is another branch's work, and
``Telegram.tables`` returns none until it lands), so a test that needs the real store asks for today's declarations here, the
way a selected extension of today's kind does. Every other part of these tests is the extension's own.
"""
from pathlib import Path
import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from qorqut_telegram.extension import Telegram
from qorqut_telegram.media_schema import storage_contribution as media_storage
from qorqut_telegram.schema import storage_contribution


class StoredTelegram(Telegram):
    """The Telegram extension with today's table declarations, for a store built by ``host_assembly``."""

    def storage(self):
        return storage_contribution(), media_storage()