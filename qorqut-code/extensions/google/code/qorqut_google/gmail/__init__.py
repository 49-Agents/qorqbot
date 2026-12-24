"""The Gmail tools of the Google connection (see ``hooks.Gmail``): ``google_gmail_*`` operations over the built-in email engine."""

from .hooks import Gmail
from .operations import CAPABILITY, OPERATIONS, PROGRAM, SENDING

__all__ = ["Gmail", "CAPABILITY", "OPERATIONS", "PROGRAM", "SENDING"]
