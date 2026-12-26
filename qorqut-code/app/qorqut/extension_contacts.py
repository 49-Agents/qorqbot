from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
from typing import NamedTuple

from qorqut_operations.contracts import DomainError

LOG = logging.getLogger(__name__)

CALENDAR = "calendar"
FORBIDDEN = "Only an installed extension that is ready may ask for contact times."
NO_OFFSET = "Contact times are asked since a time with a UTC offset."

_EMAIL = re.compile(r'[^@\s<>()\[\],;:"\\]+@[^@\s<>()\[\],;:"\\]+')
_PHONE_SEPARATORS = re.compile(r"[\s().\-/]")
_PHONE = re.compile(r"\+[0-9]{7,15}")
_WHATSAPP = re.compile(r"([0-9]+)(?::[0-9]+)?@(s\.whatsapp\.net|lid)")  # optional device part


class Address(NamedTuple):
    kind: str  # email, phone or whatsapp
    value: str


class ContactTime(NamedTuple):
    address: Address
    at: datetime


def address(kind, value):
    """A WhatsApp person's chat id becomes a phone address unless it is an @lid."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if kind == "email":
        text = text.lower()
        valid = len(text) <= 254 and _EMAIL.fullmatch(text)
    elif kind == "phone":
        text = _PHONE_SEPARATORS.sub("", text)
        valid = _PHONE.fullmatch(text)
    else:
        chat = _WHATSAPP.fullmatch(text) if kind == "whatsapp" else None
        if not chat:
            return None
        digits, server = chat.groups()
        return Address(kind, digits + "@lid") if server == "lid" else address("phone", "+" + digits)
    return Address(kind, text) if valid else None


class ContactTimes:
    def __init__(self, registry):
        self.registry = registry
        self._sources = {}

    def provide(self, source, read):
        """`read(addresses, since)` gives ContactTime values or raises DomainError."""
        if source in self._sources:
            raise DomainError("invalid_installation", f"Contact times are already provided by {source}.")
        if not callable(read):
            raise DomainError("invalid_installation", f"The contact-times source {source} is not callable.")
        self._sources[source] = read
        return self

    def latest(self, *, extension, addresses, since):
        """{"found": {Address: {"at", "source"}}, "unavailable": [{"source", "code"}]}; `addresses` are (kind, value)."""
        caller = self._entry(extension)
        if (caller is None or caller.manifest is None or caller.status != "ready"
                or extension not in self.registry.loaded):
            raise DomainError("forbidden", FORBIDDEN)
        if since.utcoffset() is None:
            raise DomainError("validation_error", NO_OFFSET)
        wanted = dict.fromkeys(filter(None, (address(*item) for item in addresses)))
        found, unavailable = {}, []
        for source in sorted(self._sources) if wanted else ():
            if source != CALENDAR:
                entry = self._entry(source)
                if entry is None or entry.status != "ready":
                    continue
            try:
                answered = list(self._sources[source](tuple(wanted), since))
                now, held = datetime.now(timezone.utc), []
                for item in answered:
                    who = address(*item.address)
                    if who in wanted and since <= item.at <= now:
                        held.append((who, item.at.astimezone(timezone.utc)))
            except DomainError as error:
                unavailable.append({"source": source, "code": error.code})
                continue
            except Exception as error:
                LOG.warning("Contact-times source %s failed: %s", source, type(error).__name__)
                unavailable.append({"source": source, "code": "operation_failed"})
                continue
            for who, at in held:
                if who not in found or at > found[who]["at"]:
                    found[who] = {"at": at, "source": source}
        return {"found": found, "unavailable": unavailable}

    def _entry(self, extension_id):
        try:
            return self.registry.get(extension_id)
        except DomainError:
            return None
