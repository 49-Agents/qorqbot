import json
import re
import uuid

from qorqut.agents import roles
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage import safe_io

SURFACE_ID = re.compile(r"[a-z][a-z0-9-]{0,62}")
MAX_ENTRIES = 64
GLOBAL_ROLES = roles.SUPPORTED_GLOBAL_ROLES


def _invalid(message):
    return DomainError("invalid_configuration", "Browser surface configuration is invalid: " + message)


def _require(valid, message):
    if not valid:
        raise _invalid(message)


def _bounded(value, kind=dict, limit=MAX_ENTRIES):
    return isinstance(value, kind) and len(value) <= limit


def _surface(identity, entry):
    from qorqut.inbox.focus import valid_desktop_url
    name = "surface " + identity
    _require(isinstance(entry, dict) and set(entry) <= {"label", "kind", "viewer_url", "width", "height"},
             name + " has unsupported fields")
    kind, label, url = map(entry.get, ("kind", "label", "viewer_url"))
    _require(kind in {"browser", "desktop"}, name + " kind must be browser or desktop")
    _require(_bounded(label, str, 80) and label.strip() and not re.search(r"[\x00-\x1f\x7f]", label),
             name + " label must be short plain text")
    _require(_bounded(url, str, 2048) and valid_desktop_url(url),
             name + " viewer_url must be an absolute http(s) URL without credentials")
    sides = [side for side in ("width", "height") if side in entry]
    _require(len(sides) != 1, name + " needs both width and height, or neither")
    for side in sides:
        _require(type(entry[side]) is int and 1 <= entry[side] <= 32768,
                 f"{name} {side} must be an integer from 1 to 32768")
    return {"id": identity, "label": label, "kind": kind, "viewer_url": url, **{side: entry[side] for side in sides}}


def _canonical_uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def parse(value):
    """Surfaces that a legacy ``projects`` section names are dropped, so an agent that refers to one is refused."""
    keys = {"schema_version", "surfaces", "agents"}
    _require(isinstance(value, dict) and keys <= set(value) <= keys | {"projects"} and value["schema_version"] == 2,
             "expected schema_version 2 with surfaces and agents; "
             "an older registry must be converted by the explicit migration")
    _require(_bounded(value["surfaces"]) and _bounded(value["agents"]), "surfaces and agents must be bounded objects")
    projects = value.get("projects", {})
    _require(_bounded(projects), "the legacy projects section must be a bounded object")
    _require(all(isinstance(binding, dict) and isinstance(binding.get("browser"), str) for binding in projects.values()),
             "the legacy projects section is malformed")
    surfaces = {}
    for identity, entry in value["surfaces"].items():
        _require(isinstance(identity, str) and SURFACE_ID.fullmatch(identity),
                 "surface IDs use lowercase letters, digits and hyphens")
        surfaces[identity] = _surface(identity, entry)
    for binding in projects.values():
        surfaces.pop(binding["browser"], None)

    def known(identity, kind):
        return isinstance(identity, str) and surfaces.get(identity, {}).get("kind") == kind

    agents = {}
    for agent_id, binding in value["agents"].items():
        _require(_canonical_uuid(agent_id), "agent keys must be canonical UUIDs")
        name = "agent " + agent_id
        _require(isinstance(binding, dict) and {"browsers"} <= set(binding) <= {"browsers", "desktop"},
                 name + " binding needs a browsers list and optional desktop")
        browsers, desktop = binding["browsers"], binding.get("desktop")
        _require(_bounded(browsers, list, 16) and len(set(map(str, browsers))) == len(browsers),
                 name + " browsers must be a unique bounded list")
        _require(all(known(identity, "browser") for identity in browsers), name + " refers to an unknown browser surface")
        _require(desktop is None or known(desktop, "desktop"), name + " refers to an unknown desktop surface")
        agents[agent_id] = {"browsers": list(browsers), "desktop": desktop}
    return {"surfaces": surfaces, "agents": agents}


def surfaces_path(paths):
    return paths.runtime / "browser-surfaces.json"


def read(paths):
    try:
        content = safe_io.read_bytes(surfaces_path(paths), limit=65536, private=True)
    except FileNotFoundError:
        return None
    except DomainError as error:
        raise _invalid("the file must be a private (0600) ordinary file within its size limit") from error
    except OSError:
        raise DomainError("invalid_configuration", "Browser surface configuration cannot be read") from None
    try:
        value = json.loads(content.decode())
    except ValueError:
        raise _invalid("the file is not JSON") from None
    return parse(value)


def agent_surfaces(registry, agent_id, *, desktop_allowed, fallback_desktop_url=None):
    surfaces, agents = (registry["surfaces"], registry["agents"]) if registry else ({}, {})
    binding = agents.get(agent_id) or {"browsers": [], "desktop": None}
    desktop = None
    if desktop_allowed and binding["desktop"]:
        desktop = dict(surfaces[binding["desktop"]])
    elif desktop_allowed and fallback_desktop_url:
        desktop = {"id": "desktop-control-url", "label": "Desktop", "kind": "desktop", "viewer_url": fallback_desktop_url}
    return {"agent_id": agent_id, "configured": registry is not None,
            "browsers": [dict(surfaces[identity]) for identity in binding["browsers"]], "desktop": desktop}


def global_profile(profile):
    data = json.loads(profile) if isinstance(profile, str) else profile
    return isinstance(data, dict) and (data.get("role") or {}).get("id") in GLOBAL_ROLES
