from contextlib import nullcontext
from dataclasses import dataclass, field
from importlib import resources

from qorqut.agents.roles import ORDUBASHY_ROLE
from qorqut_operations.contracts import DomainError, Principal

ALWAYS_PRESENT = "operations_describe"
EXPERT_SEND = "agents_message_send"
# Reads that answer only the coordinator in person: a session calls as the owner, so they would refuse every time.
COORDINATOR_ONLY = frozenset({"journal_entries_list", "journal_entry_get", "request_user_input"})
# Kept out of every expert session catalog because an expert calls as the owner: the preferences are read by the owner, the
# coordinator and the Learning Applier and changed by Ordubashy, never by an expert session.
SESSION_EXCLUDED = COORDINATOR_ONLY | {"preferences_list", "preference_set"}
CONTEXT_OPERATIONS = frozenset({"personal_get", "relationships_list", "relationships_get", "relationship_roles_list"})
MODES = ("allow", "signoff")


@dataclass(frozen=True)
class Catalog:
    names: frozenset[str]
    missing: tuple[str, ...]


@dataclass(frozen=True)
class GroupGrant:
    """``tools``: tool name to its mode; ``extensions``: the class's groups that are installed and ready."""

    tools: dict = field(default_factory=dict)
    extensions: tuple[str, ...] = ()


def catalog_for(class_def, application, resolver, *, grant=None) -> Catalog:
    registry, tools = application.registry, class_def.tools
    layers = [layer for layer in ("operational", "context") if getattr(tools, layer, "none") == "read"]
    granted, missing = set(), []
    if layers:
        modes = _coordinator_modes(application.database, registry, resolver)
        granted.update(item.name for item in registry.installed()
                       if item.effect_kind == "read" and _offered(item) and modes.get(item.name) == "allow"
                       and item.name not in SESSION_EXCLUDED and _layer(item.name) in layers)
    for name in getattr(tools, "add", ()) or ():
        found = _installed(registry, name)
        if found is None or found.name in SESSION_EXCLUDED or found.effect_kind != "read":
            missing.append(name)
        else:
            granted.add(found.name)
    if grant is None:
        grant = group_grant(class_def, application.database, registry, resolver)
    missing += [group for group in _groups(class_def) if group not in grant.extensions]
    granted.update(grant.tools)
    for name in getattr(tools, "remove", ()) or ():
        granted.discard(getattr(_installed(registry, name), "name", name))
    granted.add(ALWAYS_PRESENT)
    if _installed(registry, EXPERT_SEND) is not None:
        granted.add(EXPERT_SEND)
    return Catalog(frozenset(granted), tuple(dict.fromkeys(missing)))


def group_grant(class_def, database, registry, resolver, *, uow=None) -> GroupGrant:
    groups, extensions = _groups(class_def), getattr(resolver, "extensions", None)
    if not groups:
        return GroupGrant()
    reading = nullcontext(uow) if uow is not None or database is None else database.read()
    tools, ready = {}, []
    with reading as read:
        if extensions is None:
            return GroupGrant()
        descriptors = registry.installed()
        for group in groups:
            try:
                extension = extensions.get(group, connection=getattr(read, "connection", None))
            except DomainError:
                continue
            if getattr(extension, "status", None) != "ready":
                continue
            ready.append(group)
            manifest = getattr(extension, "manifest", None)
            set_up = () if manifest is None else manifest.setup_tools
            for item in descriptors:
                if item.name not in set_up and _group_of(registry, extensions, item.name) == group:
                    mode = _mode(item, registry)
                    if mode in MODES:
                        tools[item.name] = mode
    return GroupGrant(tools, tuple(ready))


def is_extension_tool(registry, extensions, name) -> bool:
    return _group_of(registry, extensions, name) is not None


class GroupSkills(dict):
    """Skill name to its files; ``rules``: skill name to the hash of the preferences inserted into it; ``signal``: the
    ``group_signal`` read; ``preferences``: the general preferences' text when ``service.build`` read them with it."""

    def __init__(self, skills=(), rules=(), signal=None):
        super().__init__(skills)
        self.rules = dict(rules)
        self.signal = signal
        self.preferences = None


def group_signal(class_def, application, resolver):
    """A value that differs when the class's group skills may differ; None when that cannot be told."""
    marker = _marker(class_def, resolver)
    ready = group_grant(class_def, application.database, application.registry, resolver).extensions if marker else ()
    return _signal(class_def, marker, ready)


def _marker(class_def, resolver):
    if getattr(resolver, "extensions", None) is None or not _groups(class_def):
        return ()
    return resolver.require_agentic_view().change_marker()


def _signal(class_def, marker, ready):
    return None if marker is None else (marker, ready, getattr(class_def, "revision", None))


def group_skills(class_def, application, resolver) -> dict[str, dict[str, bytes]]:
    """Raises when a later read may succeed: a name absent from the answer means the class no longer holds that skill."""
    if getattr(resolver, "extensions", None) is None:
        return GroupSkills(signal=_signal(class_def, (), ()))
    from qorqut.agentic import skill_rules
    from qorqut.extension_package import package_id
    view = resolver.require_agentic_view()
    marker = _marker(class_def, resolver)    # before the read: a change made while it runs moves the next signal

    def read():
        files, names = {}, {}
        ready = group_grant(class_def, application.database, application.registry, resolver).extensions
        for group in ready:
            package = package_id(group)
            try:
                found, problem = view.extension_skills(
                    package, selection={"package_ids": [package], "project_id": None, "work_type": None})
            except DomainError as error:
                if _package_gone(error):
                    continue
                raise
            for _, _, entry, content in () if problem else found:
                name = entry["entry_id"]
                files[name], names[name] = dict(content), skill_rules.extension_key(group, name)
        applied, _ = skill_rules.apply_rules(view, {key: files[name] for name, key in names.items()})
        ruled = {name: applied[key] for name, key in names.items()}
        return GroupSkills({name: content for name, (content, _) in ruled.items()},
                           {name: rule["hash"] for name, (_, rule) in ruled.items() if rule},
                           _signal(class_def, marker, ready))

    return view.consistent(read)


def _package_gone(error):
    return error.code == "agentic_skill_unavailable" or (
        error.code == "agentic_unavailable" and (error.details or {}).get("agentic_code") in ("not_found", "unavailable"))


def coordinator_principal(application):
    return _coordinator(application.database)


def _coordinator(database):
    from qorqut.management.identity import configured_ordubashy
    with database.read() as uow:
        identity = configured_ordubashy(uow)
        row = uow.repository("principals").get(identity) if identity else None
    if row is None or row["kind"] != "agent" or not row["active"]:
        return None
    return Principal(row["id"], row["kind"], row["display_name"])


def _groups(class_def):
    return tuple(dict.fromkeys(getattr(getattr(class_def, "tools", None), "groups", ()) or ()))


def _mode(descriptor, registry):
    from qorqut.composition.policy import _extension_policy, resolve_operation_policy

    def resolve(name, scope="global"):
        return resolve_operation_policy(name, {}, {}, registry, role_id="expert", scope=scope)

    decision = _extension_policy(descriptor.name, {}, {}, registry, role_id="expert", scope="global", resolve=resolve)
    if decision is not None:
        return decision.mode
    declared = getattr(descriptor, "default_mode", None)
    if declared is not None:
        return declared
    return "allow" if descriptor.effect_kind == "read" else "signoff" if descriptor.supports_signoff else None


def _group_of(registry, extensions, name):
    from qorqut.extension_operations import MANAGING
    owner = None if name in MANAGING or extensions is None else extensions.extension_of(name)
    descriptor = None if owner is None else _installed(registry, name)
    return owner if descriptor is not None and _offered(descriptor) else None


def _offered(descriptor):
    return "mcp" in descriptor.exposure and not descriptor.owner_only


def _layer(name):
    return "context" if name.startswith("context_") or name in CONTEXT_OPERATIONS else "operational"


def _installed(registry, name):
    try:
        return registry.get(name)
    except DomainError:
        return None


def _coordinator_modes(database, registry, resolver):
    principal = None if database is None else _coordinator(database)
    if principal is not None:
        tools = resolver.resolve_agent_config(principal, include_preparation=False).data.get("tools") or ()
        return {tool["canonical_operation"]: tool["effective_mode"] for tool in tools
                if tool.get("available") and tool.get("effective_mode") in MODES}
    from qorqut.composition.policy import resolve_operation_policy
    from qorqut_agentic.util import load_yaml
    role = resources.files("qorqut_agentic").joinpath(
        "resources", "defaults", "roles", "imported-roles", "native", "roles", ORDUBASHY_ROLE, "role.yaml")
    policy = load_yaml(role.read_text(encoding="utf-8"))["default_tool_policy"]
    known = {name: mode for name, mode in policy.items() if registry.known(name)}
    return {item.name: resolve_operation_policy(item.name, known, {}, registry, role_id=ORDUBASHY_ROLE).mode
            for item in registry.installed() if _offered(item)}
