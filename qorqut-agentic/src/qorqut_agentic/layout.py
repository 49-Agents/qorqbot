from .errors import AgenticError
from .files import AREAS, split_path
from .util import ensure, is_id

EDITABLE_AREAS = ("plugins", "user-preferences")


def editable(path: str) -> bool:
    area, *rest = split_path(path)
    return area == "user-preferences" and bool(rest) or area == "plugins" and len(rest) > 1 and is_id(rest[0])


def require_editable(paths):
    protected = sorted({path for path in paths if not editable(path)})
    ensure(not protected, "paths are in a protected agentic area", AgenticError, code="protected_agentic_area",
           paths=protected)


def import_dir(package_id: str) -> str:
    return package_id if package_id == "user-preferences" else f"plugins/{package_id}"


def package_of(path: str) -> str | None:
    """The package whose folder holds ``path``, judged by its place alone."""
    area, *rest = path.split("/")
    if area == "user-preferences":
        return area if rest else None
    return rest[0] if area in AREAS and len(rest) > 1 else None


def place(package_dir: str) -> dict[str, object]:
    area = package_dir.split("/", 1)[0]
    return {"area": area, "editable": area in EDITABLE_AREAS}
