"""Lexical path rules, strict viewer selectors and link construction.

Nothing here touches the filesystem. ``files_link`` (an agent-callable helper)
uses these rules only, so an agent can name a file it already knows without
gaining any read access; the owner's viewer (``service.py`` and ``files.py``)
applies the same rules and then opens the file securely.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import quote

from qorqut_system import platform

from qorqut_operations.contracts import DomainError

VIEWER_PATH = "/files/view"
MAX_PATH_CHARS = 4096
MAX_LABEL_CHARS = 200
# The one area the owner edits: a project's (or subproject's) own ``content/`` folder, one piece folder below it.
PROJECTS_FOLDER = "projects"
SUBPROJECTS_FOLDER = "subprojects"
CONTENT_FOLDER = "content"

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_VERSION = re.compile(r"[1-9][0-9]{0,8}")
_URL_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://")
# A decoded path that still carries an escape for a separator, dot, backslash or NUL
# was encoded twice; a link builder never produces one.
_DOUBLE_ENCODED = re.compile(r"%(?:2e|2f|5c|00)", re.IGNORECASE)
_BAD_ESCAPE = re.compile(rb"%(?![0-9A-Fa-f]{2})")
_LABEL_SPECIALS = re.compile(r"([\\\[\]`*_<>])")
SELECTOR_KEYS = frozenset({"path", "document_id", "project_id", "version"})


def invalid(message):
    return DomainError("validation_error", message)


def root_parts(root):
    return tuple(part for part in str(root).split("/") if part)


_DRIVE_ROOT = re.compile(r"[A-Za-z]:[\\/]")


def _starts_with(names, prefix, *, fold_first):
    """Whether ``names`` starts with ``prefix``; on Windows the drive (or server) is read without regard to case."""
    if len(names) < len(prefix):
        return False
    for index, (part, expected) in enumerate(zip(names, prefix)):
        if index == 0 and fold_first:
            if part.casefold() != expected.casefold():
                return False
        elif part != expected:
            return False
    return True


def _spelled_absolute(value):
    """Whether this system spells the path absolute where Unix writes "/": a drive with a root, or a UNC share.

    A value that starts with "/" is not one of these: it is read the way every system reads it, from the operations
    root, so its meaning does not change on Windows."""
    if platform.family() != "windows" or value.startswith("/"):
        return False
    return bool(_DRIVE_ROOT.match(value)) or value.startswith("\\\\")


def normalize_path(value, roots, *, directory=False):
    """An operations-root-relative POSIX path from an absolute path under ``roots`` or a relative path.

    ``roots`` are the accepted spellings of this instance's operations root, so a relative path keeps its first
    segment (``projects/<slug>/...`` or ``agents/<agent>/...``). The
    result has no empty, ``.`` or ``..`` segments; traversal is rejected, never
    resolved. With ``directory=True``, empty selects the root and trailing
    slashes are accepted. Whether the path exists, or is a symlink, is not decided here.
    """
    if not isinstance(value, str) or (not value.strip() and not (directory and value == "")):
        raise invalid("A file path is required")
    if len(value) > MAX_PATH_CHARS:
        raise invalid("The file path is too long")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise invalid("The file path contains a control character")
    if _DOUBLE_ENCODED.search(value):
        raise invalid("The file path contains a doubly encoded separator, dot or NUL")
    if _URL_SCHEME.match(value):
        raise invalid("Give an absolute path under the operations root or a path relative to it, not a URL")
    spelled = _spelled_absolute(value)
    if spelled:
        # The same path with the separator the parts are compared with, and the roots spelled the same way.
        value = value.replace("\\", "/")
        roots = tuple(str(root).replace("\\", "/") for root in roots)
    parts = value.split("/")
    if ".." in parts:
        raise invalid("The file path may not contain '..'")
    if value.startswith("/") or spelled:
        names = [part for part in parts if part and part != "."]
        fold_drive = spelled
        for root in roots:
            prefix = list(root_parts(root))
            if _starts_with(names, prefix, fold_first=fold_drive):
                names = names[len(prefix):]
                break
        else:
            raise invalid("The absolute path is outside the operations root")
    else:
        names = [part for part in parts if part and part != "."]
    if not names and not directory:
        raise invalid("A file path below the operations root is required")
    if value.endswith("/") and not directory:
        raise invalid("A file path, not a directory, is required")
    return "/".join(names)


def reject_bad_escapes(raw_query):
    """Refuse a raw query string holding a malformed percent escape (a stray ``%``)."""
    if _BAD_ESCAPE.search(raw_query or b""):
        raise invalid("The link contains a malformed percent escape")


def editable_place(relative):
    """``(piece folder, file path within it)`` for a file in a project's ``content/`` folder, else None.

    The path is ``projects/<project folder>``, then zero or more ``subprojects/<name>`` pairs for a subproject, then the
    project's own ``content`` folder as the very next part: any other folder in between (``code``, ``notes``) means the
    path is not edited here. The piece folder is the first folder below ``content`` and the file may lie deeper in it.
    No hidden part is editable: a name starting with ``.`` in the piece folder or below it (``.git/config``,
    ``.env``) gives None. Only the spelling of the path is decided here: whether the file exists, is regular and has no
    symlink on its path is decided by ``files.py``.
    """
    parts = relative.split("/")
    if parts[0] != PROJECTS_FOLDER or len(parts) < 5:
        return None
    index = 2                                   # Every folder of the project itself, subproject pairs included.
    while parts[index:index + 1] == [SUBPROJECTS_FOLDER] and index + 1 < len(parts):
        index += 2
    if parts[index:index + 1] != [CONTENT_FOLDER] or len(parts) < index + 3:
        return None
    if any(part.startswith(".") for part in parts[index + 1:]):
        return None
    return "/".join(parts[:index + 2]), "/".join(parts[index + 2:])


@dataclass(frozen=True)
class Selector:
    """One file: an operations-root-relative ``path`` or a registered ``document_id`` (optionally one saved ``version``)."""

    path: str | None = None
    document_id: str | None = None
    project_id: str | None = None
    version: int | None = None

    @property
    def is_document(self):
        return self.document_id is not None

    def url(self):
        return viewer_url(path=self.path, document_id=self.document_id, project_id=self.project_id, version=self.version)


def parse_selector(items, roots):
    """Strict viewer selector from ``(key, value)`` query pairs: exactly one of ``path`` or ``document_id``.

    ``project_id`` (absent means Global) and ``version`` belong to ``document_id`` only. Unknown keys, duplicates,
    empty values and any ambiguity are errors.
    """
    values = {}
    for key, value in items:
        if key not in SELECTOR_KEYS:
            raise invalid(f"Unknown link field: {key[:40]}")
        if key in values:
            raise invalid(f"Duplicate link field: {key}")
        if value == "":
            raise invalid(f"Empty link field: {key}")
        values[key] = value
    if ("path" in values) == ("document_id" in values):
        raise invalid("A link names exactly one of path or document_id")
    if "path" in values:
        if "project_id" in values or "version" in values:
            raise invalid("project_id and version apply only to a document_id link")
        return Selector(path=normalize_path(values["path"], roots))
    if not _UUID.fullmatch(values["document_id"]):
        raise invalid("document_id must be a lowercase UUID")
    project = values.get("project_id")
    if project is not None and not _UUID.fullmatch(project):
        raise invalid("project_id must be a lowercase UUID")
    version = None
    if "version" in values:
        if not _VERSION.fullmatch(values["version"]):
            raise invalid("version must be a positive integer")
        version = int(values["version"])
    return Selector(document_id=values["document_id"], project_id=project, version=version)


def viewer_url(*, path=None, document_id=None, project_id=None, version=None):
    """The root-relative viewer link; it resolves against whichever origin the owner opens it on."""
    if path is not None:
        return f"{VIEWER_PATH}?path={quote(path, safe='/')}"
    query = f"document_id={document_id}"
    if project_id:
        query += f"&project_id={project_id}"
    if version:
        query += f"&version={int(version)}"
    return f"{VIEWER_PATH}?{query}"


def escape_label(label):
    """Markdown-safe single-line link text."""
    text = " ".join(str(label).split())[:MAX_LABEL_CHARS] or "file"
    return _LABEL_SPECIALS.sub(r"\\\1", text)


def markdown_link(label, url):
    return f"[{escape_label(label)}]({url})"
