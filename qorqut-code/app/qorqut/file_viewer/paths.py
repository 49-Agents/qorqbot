from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import quote

from qorqut_operations.contracts import DomainError
from qorqut_system import platform

VIEWER_PATH = "/files/view"
MAX_PATH_CHARS = 4096
MAX_LABEL_CHARS = 200
PROJECTS_FOLDER = "projects"
SUBPROJECTS_FOLDER = "subprojects"
CONTENT_FOLDER = "content"
SELECTOR_KEYS = frozenset({"path", "document_id", "project_id", "version"})
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def invalid(message):
    return DomainError("validation_error", message)


def normalize_path(value, roots, *, directory=False):
    """A root-relative POSIX path from a relative path or an absolute one under ``roots``; ``..`` is refused."""
    if not isinstance(value, str) or (not value.strip() and not (directory and value == "")):
        raise invalid("A file path is required")
    if len(value) > MAX_PATH_CHARS:
        raise invalid("The file path is too long")
    if re.search(r"[\x00-\x1f\x7f]", value):
        raise invalid("The file path contains a control character")
    if re.search(r"%(?:2e|2f|5c|00)", value, re.IGNORECASE):
        raise invalid("The file path contains a doubly encoded separator, dot or NUL")
    if re.match(r"[A-Za-z][A-Za-z0-9+.\-]*://", value):
        raise invalid("Give an absolute path under the operations root or a path relative to it, not a URL")
    # A Windows drive or UNC path; a leading "/" means the same on every system.
    drive = (platform.family() == "windows" and not value.startswith("/")
             and bool(re.match(r"[A-Za-z]:[\\/]|\\\\", value)))
    if drive:
        value = value.replace("\\", "/")
        roots = tuple(str(root).replace("\\", "/") for root in roots)
    parts = value.split("/")
    if ".." in parts:
        raise invalid("The file path may not contain '..'")
    names = [part for part in parts if part not in ("", ".")]
    if value.startswith("/") or drive:
        def folded(items):  # the drive or server name ignores case
            return [item.casefold() for item in items[:1]] + items[1:] if drive else items

        for root in roots:
            prefix = [part for part in str(root).split("/") if part]
            if folded(names[:len(prefix)]) == folded(prefix):
                names = names[len(prefix):]
                break
        else:
            raise invalid("The absolute path is outside the operations root")
    if not directory:
        if not names:
            raise invalid("A file path below the operations root is required")
        if value.endswith("/"):
            raise invalid("A file path, not a directory, is required")
    return "/".join(names)


def reject_bad_escapes(raw_query):
    if re.search(rb"%(?![0-9A-Fa-f]{2})", raw_query or b""):
        raise invalid("The link contains a malformed percent escape")


def editable_place(relative):
    """(piece folder, file within it) for projects/<p>[/subprojects/<s>]*/content/<piece>/<file>, no hidden part."""
    parts = relative.split("/")
    if parts[0] != PROJECTS_FOLDER or len(parts) < 5:
        return None
    index = 2
    while parts[index:index + 1] == [SUBPROJECTS_FOLDER] and index + 1 < len(parts):
        index += 2
    if (parts[index:index + 1] != [CONTENT_FOLDER] or len(parts) < index + 3
            or any(part.startswith(".") for part in parts[index + 1:])):
        return None
    return "/".join(parts[:index + 2]), "/".join(parts[index + 2:])


@dataclass(frozen=True)
class Selector:
    path: str | None = None
    document_id: str | None = None
    project_id: str | None = None
    version: int | None = None

    @property
    def is_document(self):
        return self.document_id is not None

    def url(self):
        return viewer_url(**vars(self))


def parse_selector(items, roots):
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
    for key in ("document_id", "project_id"):
        if key in values and not _UUID.fullmatch(values[key]):
            raise invalid(f"{key} must be a lowercase UUID")
    version = values.get("version")
    if version is not None and not re.fullmatch(r"[1-9][0-9]{0,8}", version):
        raise invalid("version must be a positive integer")
    return Selector(document_id=values["document_id"], project_id=values.get("project_id"),
                    version=None if version is None else int(version))


def viewer_url(*, path=None, document_id=None, project_id=None, version=None):
    if path is not None:
        return f"{VIEWER_PATH}?path={quote(path, safe='/')}"
    query = f"document_id={document_id}"
    if project_id:
        query += f"&project_id={project_id}"
    if version:
        query += f"&version={int(version)}"
    return f"{VIEWER_PATH}?{query}"


def escape_label(label):
    text = " ".join(str(label).split())[:MAX_LABEL_CHARS] or "file"
    return re.sub(r"([\\\[\]`*_<>])", r"\\\1", text)


def markdown_link(label, url):
    return f"[{escape_label(label)}]({url})"
