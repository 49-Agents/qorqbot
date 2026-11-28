"""Saved website sign-ins: a site, a username and a password the owner keeps for the agents to sign in with.

The owner adds, changes and removes them in Settings (``/api/root/sign-ins``). An agent never reads a password: the
``sign-in-fill`` browser command (``qorqut.browser.sign_in_fill``) puts it into a field of the agent's tab from the service,
over DevTools, and the agent is told only which field was filled for which site.

Storage: ``<instance>/private/sign-ins/``, a 0700 folder, one 0600 JSON file per entry::

    {"version": 1, "id": "<32 hex>", "site": "google.com", "username": "...", "password": "...",
     "created_at": "...", "updated_at": "..."}

The private-file rules of ``private_files`` apply: no symlinks, owner-only modes, a bound on every read. Nothing here logs a
value, and no error carries a username, a password, a path or a chained cause.

A saved sign-in is filled only into a page whose address is https and whose host is the saved site or a subdomain of it
(``matches``): ``google.com`` covers ``accounts.google.com`` and never ``evilgoogle.com`` or ``google.com.evil.com``.
"""

from __future__ import annotations

import functools
import html
import json
import logging
import os
from pathlib import Path
import re
import urllib.parse
import stat
import threading
import uuid
from urllib.parse import urlsplit

from qorqut_operations.contracts import DomainError, utc_now

from .private_files import fsync_directory, read_private_file, require_private_directory, write_private_file

logger = logging.getLogger(__name__)

VERSION = 1
SITE_LIMIT = 300            # what the owner may paste: a bare host or a whole address
USERNAME_LIMIT = 320        # the longest email address
PASSWORD_LIMIT = 1024
FILE_LIMIT = 8192           # one entry, with room for every field at its limit and JSON escapes
ENTRY_LIMIT = 500
_ID = re.compile(r"[0-9a-f]{32}")
_FILE = re.compile(r"([0-9a-f]{32})\.json")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_FIELDS = ("version", "id", "site", "username", "password", "created_at", "updated_at")
_lock = threading.Lock()

ENTER_SITE = "Enter a website address, such as google.com."
ENTER_USERNAME = "Enter the username or email address, on one line, up to 320 characters."
ENTER_PASSWORD = "Enter the password, on one line, up to 1024 characters."


def _invalid(field, message):
    return DomainError("validation_error", message, field_errors={field: message})


def _refuse():
    """The one refusal of an unusable store or entry. It names no file and no value."""
    return DomainError("invalid_configuration", "A saved sign-in cannot be read. Remove it in Settings and add it again.")


def normalize_site(value):
    """The host a saved sign-in is for, from a bare host or a pasted address: lowercase, without scheme, port, path or a
    leading ``www.``. A name that is not a host with at least one dot is refused."""
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > SITE_LIMIT or _CONTROL.search(text):
        raise _invalid("site", ENTER_SITE)
    try:
        parts = urlsplit(text if "://" in text else "https://" + text)
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        raise _invalid("site", ENTER_SITE) from None
    if parts.scheme not in {"http", "https"} or parts.username or parts.password:
        raise _invalid("site", ENTER_SITE)
    try:
        host = host.encode("idna").decode("ascii").lower() if host and not host.isascii() else host.lower()
    except UnicodeError:
        raise _invalid("site", ENTER_SITE) from None
    host = host.removeprefix("www.")
    if not _HOST.fullmatch(host) or len(host) > 253:
        raise _invalid("site", ENTER_SITE)
    return host


def _host_of(url):
    """The lowercase host of an https address, or None for any other address."""
    try:
        parts = urlsplit(url if isinstance(url, str) else "")
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return None
    return host if parts.scheme == "https" and host else None


def matches(site, url):
    """Whether a sign-in saved for ``site`` may be filled into the page at ``url``: https, and the page's host is the site
    or a subdomain of it."""
    host = _host_of(url)
    return host is not None and (host == site or host.endswith("." + site))


def _line(value, field, limit, message):
    if not isinstance(value, str) or not value or len(value) > limit or _CONTROL.search(value):
        raise _invalid(field, message)
    return value


def _check_username(value):
    return _line(value.strip() if isinstance(value, str) else value, "username", USERNAME_LIMIT, ENTER_USERNAME)


def _check_password(value):
    return _line(value, "password", PASSWORD_LIMIT, ENTER_PASSWORD)


class Store:
    """The saved sign-ins of one installation. Constructing it creates and reads nothing."""

    def __init__(self, instance_root):
        root = Path(instance_root)
        if not root.is_absolute():
            raise _refuse()
        self._chain = (root / "private", root / "private" / "sign-ins")

    @property
    def path(self) -> Path:
        return self._chain[-1]

    def _present(self):
        if not all(os.path.lexists(directory) for directory in self._chain):
            return False
        for directory in self._chain:
            self._quietly(require_private_directory, directory)
        return True

    def _make(self):
        for directory in self._chain:
            self._quietly(require_private_directory, directory, create=True)
        return self.path

    @staticmethod
    def _quietly(call, *args, **kwargs):
        try:
            return call(*args, **kwargs)
        except (DomainError, OSError):
            raise _refuse() from None

    def _read(self, entry_id):
        """One entry, parsed and checked; ``_refuse`` for a symlink, a file that is not private, an oversize file or bad
        content."""
        data = self._quietly(read_private_file, self.path / f"{entry_id}.json", max_bytes=FILE_LIMIT)
        try:
            entry = json.loads(data)
        except (ValueError, UnicodeError):
            raise _refuse() from None
        if (not isinstance(entry, dict) or set(entry) != set(_FIELDS) or entry["version"] != VERSION
                or entry["id"] != entry_id or not all(isinstance(entry[name], str) for name in _FIELDS[1:])):
            raise _refuse()
        try:
            if normalize_site(entry["site"]) != entry["site"]:
                raise _refuse()
            _check_username(entry["username"])
            _check_password(entry["password"])
        except DomainError:
            raise _refuse() from None
        return entry

    def _ids(self):
        if not self._present():
            return []
        try:
            names = sorted(os.listdir(self.path))
        except OSError:
            raise _refuse() from None
        return [found.group(1) for found in map(_FILE.fullmatch, names) if found]

    def entries(self):
        """``(entries, unreadable)``: every entry that reads cleanly, oldest first, and how many could not be read. An
        unreadable entry is reported by its id only."""
        found, unreadable = [], 0
        for entry_id in self._ids():
            try:
                found.append(self._read(entry_id))
            except DomainError:
                unreadable += 1
                logger.warning("Saved sign-in %s cannot be read; it is skipped", entry_id)
        found.sort(key=lambda entry: (entry["created_at"], entry["id"]))
        return found, unreadable

    def _write(self, entry):
        directory = self._make()
        data = json.dumps(entry, sort_keys=True).encode()
        if len(data) > FILE_LIMIT:
            raise _invalid("password", ENTER_PASSWORD)
        temporary = directory / f".{entry['id']}-{uuid.uuid4().hex}"
        try:
            self._quietly(write_private_file, directory, temporary.name, data)
            self._quietly(os.replace, temporary, directory / f"{entry['id']}.json")
            self._quietly(fsync_directory, directory)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def save(self, *, site, username, password=None, entry_id=None):
        """Add an entry (``entry_id`` None; a password is required) or change one (an empty or missing password keeps the
        saved one). Returns the entry without its password. One site and username is saved once."""
        site, username = normalize_site(site), _check_username(username)
        keep = entry_id is not None and (password is None or password == "")
        if not keep:
            password = _check_password(password)
        with _lock:
            entries, _unreadable = self.entries()
            if entry_id is not None:
                if not isinstance(entry_id, str) or not _ID.fullmatch(entry_id):
                    raise DomainError("not_found", "That saved sign-in no longer exists.")
                current = next((entry for entry in entries if entry["id"] == entry_id), None)
                if current is None:
                    raise DomainError("not_found", "That saved sign-in no longer exists.")
            else:
                if len(entries) >= ENTRY_LIMIT:
                    raise _invalid("site", f"At most {ENTRY_LIMIT} sign-ins can be saved.")
                current = None
            if any(entry["site"] == site and entry["username"].casefold() == username.casefold()
                   and entry["id"] != entry_id for entry in entries):
                raise _invalid("username", "A sign-in with this username is already saved for this site. Edit that one.")
            now = utc_now()
            entry = {"version": VERSION, "id": entry_id or uuid.uuid4().hex, "site": site, "username": username,
                     "password": current["password"] if keep else password,
                     "created_at": current["created_at"] if current else now, "updated_at": now}
            self._write(entry)
        return public(entry)

    def delete(self, entry_id):
        if not isinstance(entry_id, str) or not _ID.fullmatch(entry_id):
            raise DomainError("not_found", "That saved sign-in no longer exists.")
        with _lock:
            path = self.path / f"{entry_id}.json"
            if not self._present() or not os.path.lexists(path):
                raise DomainError("not_found", "That saved sign-in no longer exists.")
            if stat.S_ISDIR(self._quietly(os.lstat, path).st_mode):
                raise _refuse()
            self._quietly(os.unlink, path)
            self._quietly(fsync_directory, self.path)
        return {"deleted": entry_id}

    def for_page(self, url, username=None):
        """``(entry, site_entries)`` for filling the page at ``url``: the one saved entry that may be filled there, or None,
        with every entry whose site matches (for the reply's wording). ``username`` picks one of several; when it is not
        given and several match, the entry is None. Of entries with the same username, the most specific site wins."""
        entries, _unreadable = self.entries()
        candidates = [entry for entry in entries if matches(entry["site"], url)]
        chosen = candidates
        if username is not None:
            chosen = [entry for entry in candidates if entry["username"].casefold() == username.strip().casefold()]
        if len({entry["username"].casefold() for entry in chosen}) != 1:
            return None, candidates
        longest = max(len(entry["site"]) for entry in chosen)
        best = [entry for entry in chosen if len(entry["site"]) == longest]
        return (best[0] if len(best) == 1 else None), candidates


# What an agent's browser reply shows in place of a saved password. A password shorter than ``HIDE_FROM`` is not hidden:
# so short a string matches ordinary page text everywhere, and hiding it would garble replies without protecting much.
HIDDEN = "[saved password hidden]"
HIDE_FROM = 4


def _json_ascii(text):
    return json.dumps(text)[1:-1]


def _json(text):
    return json.dumps(text, ensure_ascii=False)[1:-1]          # as JavaScript's JSON.stringify writes it


def _html_text(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")      # how a browser writes text


def _html_attribute(text):
    return text.replace("&", "&amp;").replace('"', "&quot;")    # how a browser writes an attribute value


# Each way a reply can write text inside what it shows. A reply applies them on top of each other: Chrome HTML-escapes a
# page title and the tab reply then puts it in JSON; eval of JSON.stringify is put in JSON again by the tool.
_WRITERS = (
    _json_ascii, _json, _html_text, _html_attribute,
    lambda text: html.escape(text, quote=True),                              # Python's html.escape
    lambda text: html.escape(text, quote=True).replace("&#x27;", "&#39;"),
    lambda text: urllib.parse.quote(text, safe="-_.!~*'()"),                 # encodeURIComponent
    lambda text: urllib.parse.quote_plus(text, safe="*-._"),                  # a browser's form encoding
    lambda text: urllib.parse.quote(text, safe=""),
)
# How many writers a reply may have stacked, and a bound on the forms of one password.
_DEPTH = 4
_MOST_FORMS = 2000
# Letters and digits: no writer changes them, so a reply that holds a password in any form holds its longest run of them.
_PLAIN_RUN = re.compile(r"[A-Za-z0-9]+")


@functools.lru_cache(maxsize=256)
def written_forms(password):
    """Every way a reply writes ``password``: as typed, and through any stack of up to ``_DEPTH`` of ``_WRITERS``. A
    password made of letters, digits and symbols no writer escapes has only a few distinct forms."""
    forms, layer = {password}, {password}
    for _depth in range(_DEPTH):
        layer = {writer(text) for text in layer for writer in _WRITERS} - forms
        forms |= layer
        if not layer or len(forms) > _MOST_FORMS:
            break
    return frozenset(forms)


def _anchor(password):
    """The longest run of letters and digits in ``password``, present in every written form; empty when too short to
    tell a reply that may hold the password from one that cannot."""
    runs = _PLAIN_RUN.findall(password)
    longest = max(runs, key=len) if runs else ""
    return longest if len(longest) >= 3 else ""


def redactor(instance_root):
    """A function that replaces every saved password of this installation in a reply (a string, or any JSON value of
    them) with ``HIDDEN``. The store is read once, here. Each password is matched in every form ``written_forms`` lists:
    as typed, and as JSON, HTML and URL encoding write it, stacked up to four deep (a page title Chrome HTML-escaped and
    a tab reply then put in JSON; eval of JSON.stringify put in JSON again). A password is looked for in its forms only in
    text that holds its longest run of letters and digits, which every form keeps, so a long reply stays fast.

    A store that cannot be read at all raises ``_refuse``: a reply is never let through unchecked. What is matched is
    the text itself; a page script that changes the value in another way (reverses it, base64) is not caught."""
    entries, _unreadable = Store(instance_root).entries()
    passwords = [(entry["password"], _anchor(entry["password"])) for entry in entries
                 if len(entry["password"]) >= HIDE_FROM]
    if not passwords:
        return lambda value: value
    patterns = {}

    def pattern(present):
        if present not in patterns:
            forms = set().union(*(written_forms(password) for password in present))
            # The longest first, so a password that contains another one is hidden whole.
            patterns[present] = re.compile("|".join(re.escape(form) for form in sorted(forms, key=len, reverse=True)))
        return patterns[present]

    def redact(value):
        if isinstance(value, str):
            present = tuple(password for password, anchor in passwords if not anchor or anchor in value)
            return pattern(present).sub(HIDDEN, value) if present else value
        if isinstance(value, dict):
            return {key: redact(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [redact(item) for item in value]
        return value
    return redact


def public(entry):
    """An entry as the owner's list and the agents may see it: never the password."""
    return {name: entry[name] for name in ("id", "site", "username", "created_at", "updated_at")}


def owner_view(instance_root):
    entries, unreadable = Store(instance_root).entries()
    return {"sign_ins": [public(entry) for entry in entries], "unreadable": unreadable}


def owner_save(instance_root, body):
    """Add (no ``id``) or change one entry from the owner's Settings form. The route has checked the field names."""
    entry_id = body.get("id")
    if entry_id is None and not body.get("password"):
        raise _invalid("password", ENTER_PASSWORD)
    if "password" in body and body["password"] is not None and not isinstance(body["password"], str):
        raise _invalid("password", ENTER_PASSWORD)
    return {"sign_in": Store(instance_root).save(site=body["site"], username=body["username"],
                                                 password=body.get("password"), entry_id=entry_id)}


def owner_delete(instance_root, entry_id):
    return Store(instance_root).delete(entry_id)
