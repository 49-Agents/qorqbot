"""One door through which a contract extension's code asks when the owner last had contact with someone.

A source of contact times registers a ``read`` callable under its own name: an extension that holds a channel from its
``install``, under its id, and Qorqbot itself for the calendars it reads, under ``calendar``. Another extension's code
asks all of them at once, from an operation's ``external`` phase or from its own background service, in both cases
outside any database transaction: a source may read an outside service.

A caller must be a loaded contract extension that is ``ready``. It names no source and needs no ``requires.extensions``:
which channels are connected is up to the owner. An extension's source is asked only while that extension is ``ready``,
and a source that cannot read is listed in ``unavailable`` without failing the call.

The door answers who (an address the caller already gave) and when, and nothing else: never a text, a subject, a name,
an id, a count or an address the caller did not give. Nothing about people or addresses is logged.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
from typing import NamedTuple

from qorqut_operations.contracts import DomainError

LOG = logging.getLogger(__name__)

CALENDAR = "calendar"  # Qorqbot's own source: not an extension, so always asked
FORBIDDEN = "Only an installed extension that is ready may ask for contact times."
NO_OFFSET = "Contact times are asked since a time with a UTC offset."

_EMAIL = re.compile(r'[^@\s<>()\[\],;:"\\]+@[^@\s<>()\[\],;:"\\]+')
_PHONE_SEPARATORS = re.compile(r"[\s().\-/]")
_PHONE = re.compile(r"\+[0-9]{7,15}")
_WHATSAPP = re.compile(r"([0-9]+)(?::[0-9]+)?@(s\.whatsapp\.net|lid)")   # a person's chat id, with or without a device


class Address(NamedTuple):
    """One way to reach someone: ``kind`` is ``email``, ``phone`` or ``whatsapp``, ``value`` is normalized
    (``address``)."""

    kind: str
    value: str


class ContactTime(NamedTuple):
    """When there was contact with an address: ``at`` is aware, UTC and not in the future."""

    address: Address
    at: datetime


def address(kind, value) -> Address | None:
    """The normalized address, or ``None`` when ``value`` is not a usable one: an email address in lower case and
    trimmed, a phone number as ``+`` and digits only. A phone number needs its country code, written with ``+``.

    Of ``whatsapp`` chat ids, ``<digits>@s.whatsapp.net`` is the ``phone`` address with those digits, ``<digits>@lid``
    stays a ``whatsapp`` address, and a group or other chat is not one. A device part before the ``@`` is dropped."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if kind == "email":
        text = text.lower()
        return Address(kind, text) if len(text) <= 254 and _EMAIL.fullmatch(text) else None
    if kind == "phone":
        text = _PHONE_SEPARATORS.sub("", text)
        return Address(kind, text) if _PHONE.fullmatch(text) else None
    if kind == "whatsapp" and (chat := _WHATSAPP.fullmatch(text)):
        digits, server = chat.groups()
        return Address(kind, f"{digits}@lid") if server == "lid" else address("phone", "+" + digits)
    return None


class ContactTimes:
    """The contact-times door of one runtime: sources register a callable, callers ask through it.

    ``registry`` is the extension registry the runtime recorded: the caller's and each source's status is read from it
    when contact times are asked for."""

    def __init__(self, registry):
        self.registry = registry
        self._sources = {}

    def provide(self, source, read):
        """Register ``read(addresses, since)`` under ``source``: the providing extension's id, or ``calendar`` for
        Qorqbot's own calendars. One callable per name.

        ``read`` takes a tuple of ``Address`` and an aware ``since`` and gives ``ContactTime`` values: the newest contact
        with each address at or after ``since``, in either direction, leaving out an address without one. It raises
        ``DomainError`` when it cannot read now."""
        if source in self._sources:
            raise DomainError("invalid_installation", f"Contact times are already provided by {source}.")
        if not callable(read):
            raise DomainError("invalid_installation", f"The contact-times source {source} is not callable.")
        self._sources[source] = read
        return self

    def latest(self, *, extension, addresses, since) -> dict:
        """The newest contact with each of ``addresses`` at or after ``since``, over all sources, for the extension
        ``extension``: ``{"found": {Address: {"at": datetime, "source": str}},
        "unavailable": [{"source": str, "code": str}]}``. An address without contact is not in ``found``.

        Refuses with ``forbidden`` when ``extension`` is not a loaded contract extension that is ``ready``."""
        caller = self._entry(extension)
        if (caller is None or caller.manifest is None or caller.status != "ready"
                or extension not in self.registry.loaded):
            raise DomainError("forbidden", FORBIDDEN)
        if since.utcoffset() is None:
            raise DomainError("validation_error", NO_OFFSET)
        wanted = dict.fromkeys(address(*item) for item in addresses)
        wanted.pop(None, None)
        found, unavailable = {}, []
        if not wanted:
            return {"found": found, "unavailable": unavailable}
        for source in sorted(self._sources):
            if source != CALENDAR:
                entry = self._entry(source)
                if entry is None or entry.status != "ready":
                    continue
            try:
                answered = self._ask(source, tuple(wanted), since)
            except DomainError as error:
                unavailable.append({"source": source, "code": error.code})
                continue
            except Exception as error:  # noqa: BLE001 - one source's fault; its text could hold an address
                LOG.warning("Contact-times source %s failed: %s", source, type(error).__name__)
                unavailable.append({"source": source, "code": "operation_failed"})
                continue
            for who, at in answered:
                if who not in found or at > found[who]["at"]:
                    found[who] = {"at": at, "source": source}
        return {"found": found, "unavailable": unavailable}

    def _ask(self, source, wanted, since):
        """One source's answer, held to the door's promise: only asked addresses, between ``since`` and now, in UTC."""
        answered = list(self._sources[source](wanted, since))
        now, held = datetime.now(timezone.utc), []
        for item in answered:
            who = address(*item.address)
            if who in wanted and since <= item.at <= now:
                held.append((who, item.at.astimezone(timezone.utc)))
        return held

    def _entry(self, extension_id):
        try:
            return self.registry.get(extension_id)
        except DomainError:            # removed or never installed: a refusal or a skipped source, not a fault
            return None
