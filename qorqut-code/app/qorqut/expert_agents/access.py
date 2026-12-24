"""The tool catalog of one expert class: its layers, its groups and its one messaging tool.

A class names layers (operational, context) plus single tools to add or leave out, and groups; it never carries a
hand-kept tool list. The layer reads (``operational: read``, ``context: read``) are derived on every request from the
installed descriptors and the configured Ordubashy's effective tool list (with the ``ordubashy`` role's default policy
standing in when no coordinator is configured).

A group is the id of an installed extension: it counts when the extension is installed and ``ready``, regardless of
whether it is on for Ordubashy or whether he exists. It gives the class the extension's non-setup, non-managing MCP
tools (reads and writes alike), each in the mode declared by the extension's policy rule, its descriptor's
``default_mode``, or its read/signoff capability (leaving denied or unsupported tools out). A group that is unknown, not
installed or not ready is reported missing like a name this installation does not have; a ready skills-only extension
counts and is not missing. ``group_grant`` is the one place that answers what a class holds through its groups: the
catalog, the policy of an expert call and the skills a session is given all read it.

The one write of the session's own is ``agents_message_send``; the expert transport and message host restrict it to
Ordubashy. The reads whose handlers answer only the coordinator in person are left out, since a session calls as the owner
and they would refuse every time.
"""

from dataclasses import dataclass, field
from importlib import resources

from qorqut.agents.roles import ORDUBASHY_ROLE
from qorqut_operations.contracts import DomainError, Principal

# Always offered: the session asks it about the tools it holds.
ALWAYS_PRESENT = "operations_describe"
EXPERT_SEND = "agents_message_send"
# The modes a group tool can be granted in (a ``deny`` leaves the tool out).
GROUP_MODES = ("allow", "signoff")
# The reads whose handlers answer only the configured Ordubashy in person: a session calls as the owner's principal, so these
# would refuse on every call. They are left out of every catalog, and a class that adds one is told it does not have it.
COORDINATOR_ONLY = frozenset({"journal_entries_list", "journal_entry_get", "request_user_input"})
# Kept out of every expert session catalog because an expert calls as the owner: the preferences are read by the owner, the
# coordinator and the Learning Applier and changed by Ordubashy, never by an expert session.
SESSION_EXCLUDED = COORDINATOR_ONLY | frozenset({"preferences_list", "preference_set"})
# The published Context graph reads; everything else that is a read is operational.
CONTEXT_OPERATIONS = frozenset({"personal_get", "relationships_list", "relationships_get", "relationship_roles_list"})
CONTEXT_PREFIX = "context_"
ORDUBASHY_ROLE_FILE = ("resources", "defaults", "roles", "imported-roles", "native", "roles", ORDUBASHY_ROLE, "role.yaml")


@dataclass(frozen=True)
class Catalog:
    """The tool names one session may call, and the class entries the installed app cannot serve."""

    names: frozenset[str]
    missing: tuple[str, ...]


@dataclass(frozen=True)
class GroupGrant:
    """What a class holds through its groups: each tool with its granted mode, and the ids of the installed, ready
    groups."""

    tools: dict = field(default_factory=dict)
    extensions: tuple[str, ...] = ()


def catalog_for(class_def, application, resolver, *, grant=None) -> Catalog:
    """The class's catalog: the coordinator's readable tools for its layers, its single-tool lists, and its groups.

    ``grant`` is the answer ``group_grant`` already gave in this call, so one request reads the groups once."""
    registry = application.registry
    tools = class_def.tools
    operational = getattr(tools, "operational", "none") == "read"
    context = getattr(tools, "context", "none") == "read"
    granted = set()
    if operational or context:
        modes = _coordinator_modes(application.database, registry, resolver)
        readable = frozenset(name for name, mode in modes.items() if mode == "allow")
        eligible = frozenset(descriptor.name for descriptor in registry.installed()
                             if _agent_read(descriptor) and descriptor.name in readable) - SESSION_EXCLUDED
        context_names = frozenset(name for name in eligible if _is_context(name))
        operational_names = eligible - context_names
        if operational:
            granted |= operational_names
        if context:
            granted |= context_names
    missing = []
    for name in getattr(tools, "add", ()) or ():
        descriptor = _installed(registry, name)
        if descriptor is None or descriptor.name in SESSION_EXCLUDED or descriptor.effect_kind != "read":
            missing.append(name)
        else:
            granted.add(descriptor.name)
    # A group is an installed extension's id: it counts when installed and ready, and any other group is reported missing.
    if grant is None:
        grant = group_grant(class_def, application.database, registry, resolver)
    missing.extend(group for group in _groups_of(class_def) if group not in grant.extensions)
    granted |= set(grant.tools)
    for name in getattr(tools, "remove", ()) or ():
        descriptor = _installed(registry, name)
        granted.discard(descriptor.name if descriptor is not None else name)
    granted.add(ALWAYS_PRESENT)
    if _installed(registry, EXPERT_SEND) is not None:
        granted.add(EXPERT_SEND)
    return Catalog(frozenset(granted), tuple(dict.fromkeys(missing)))


def group_grant(class_def, database, registry, resolver, *, uow=None) -> GroupGrant:
    """The extension tools and ready extensions the class holds through its groups, each tool in its declared mode.

    Derived on every call, so a class file or extension status change takes effect at the next call. The tools are the
    extension's installed descriptors offered over MCP and not owner-only, minus the extension's set-up tools and the
    host's extension-management tools; nothing here names one extension, and no coordinator is read.

    A class with no group is answered without touching the store. ``uow`` is the caller's own unit of work when it has one,
    which the extension's status is then read in instead of a read of this function's own."""
    if not _groups_of(class_def):
        return GroupGrant()
    if uow is not None:
        return _grant(class_def, registry, resolver, connection=uow.connection)
    if database is not None:
        with database.read() as read:
            return _grant(class_def, registry, resolver, connection=read.connection)
    return _grant(class_def, registry, resolver)


def is_extension_tool(registry, extensions, name) -> bool:
    """Whether ``name`` is a tool an installed extension declares over MCP for an agent: the transport's own exposure
    gate, before the caller's class is known (``_group_of``)."""
    return _group_of(registry, extensions, name) is not None


class GroupSkills(dict):
    """The groups' skills by skill name, in ``rules`` the hash of the preferences inserted into each that has some, in
    ``signal`` what this answer was read from, shaped as ``group_signal`` answers it, and in ``preferences`` the text of the
    general preferences when ``service.build`` read them with it."""

    def __init__(self, skills=(), rules=(), signal=None):
        super().__init__(skills)
        self.rules = dict(rules)
        self.signal = signal
        self.preferences = None


def group_signal(class_def, application, resolver):
    """What moves when the skills written for a class may differ: the layer's marker of authored change, the ids of the
    ready groups and the class's own revision. None when the marker cannot be read."""
    marker = _marker(class_def, resolver)
    ready = group_grant(class_def, application.database, application.registry, resolver).extensions if marker else ()
    return _signal(class_def, marker, ready)


def _marker(class_def, resolver):
    """The layer's marker of authored change, or None when it cannot be read; () for a class that takes nothing from the
    layer."""
    if getattr(resolver, "extensions", None) is None or not _groups_of(class_def):
        return ()
    return resolver.require_agentic_view().change_marker()


def _signal(class_def, marker, ready):
    return None if marker is None else (marker, ready, getattr(class_def, "revision", None))


def group_skills(class_def, application, resolver) -> dict[str, dict[str, bytes]]:
    """The skills of the extensions the class holds through its groups, by skill name: each one's files.

    The text is the installed package's own in the agentic layer, which is what the coordinator's agents are given, so a
    session reads the same instructions they do. A group the catalog reports missing gives no skill, and neither does a
    package whose skills the layer refuses or that is disabled or absent in it. A read that may succeed later raises: an
    answer that lacks a name means the class no longer holds that skill, so a caller keeps what it wrote earlier when
    there is no answer."""
    extensions = getattr(resolver, "extensions", None)
    if extensions is None:
        return GroupSkills(signal=_signal(class_def, (), ()))
    from qorqut.extension_package import package_id
    view = resolver.require_agentic_view()
    from qorqut.agentic import skill_rules
    marker = _marker(class_def, resolver)    # before the read: a change made while it runs moves the next signal

    def read():
        skills, keys = {}, {}
        ready = group_grant(class_def, application.database, application.registry, resolver).extensions
        for ext_id in ready:
            package = package_id(ext_id)
            try:
                found, problem = view.extension_skills(package, selection={"package_ids": [package], "project_id": None,
                                                                           "work_type": None})
            except DomainError as exc:
                if not _package_gone(exc):
                    raise
                continue
            if problem:
                continue
            for _, _, entry, files in found:
                name = entry["entry_id"]
                skills[name] = dict(files)
                keys[name] = skill_rules.extension_key(ext_id, name)
        applied, _ = skill_rules.apply_rules(view, {keys[name]: files for name, files in skills.items()})
        return GroupSkills({name: applied[keys[name]][0] for name in skills},
                           {name: applied[keys[name]][1]["hash"] for name in skills if applied[keys[name]][1]},
                           _signal(class_def, marker, ready))

    return view.consistent(read)


def _package_gone(error) -> bool:
    """Whether the layer's error means that this one package is disabled or absent, which no retry changes."""
    return error.code == "agentic_skill_unavailable" or (
        error.code == "agentic_unavailable" and (error.details or {}).get("agentic_code") in ("not_found", "unavailable"))


def _groups_of(class_def) -> tuple:
    """The group ids a class names, each once, in the class file's order."""
    return tuple(dict.fromkeys(getattr(getattr(class_def, "tools", None), "groups", ()) or ()))


def _grant(class_def, registry, resolver, *, connection=None) -> GroupGrant:
    """The groups of one class: every installed, ready extension in ``groups`` and its tools."""
    groups = _groups_of(class_def)
    extensions = getattr(resolver, "extensions", None)
    if not groups or extensions is None:
        return GroupGrant()
    tools, gave = {}, []
    descriptors = registry.installed()
    for group in groups:
        try:
            installed = extensions.get(group, connection=connection)
        except DomainError:
            continue
        if getattr(installed, "status", None) != "ready":
            continue
        gave.append(group)
        manifest = getattr(installed, "manifest", None)
        set_up = frozenset(manifest.setup_tools if manifest is not None else ())
        for descriptor in descriptors:
            if descriptor.name in set_up or _group_of(registry, extensions, descriptor.name) != group:
                continue
            mode = _tool_mode(descriptor, registry)
            if mode is not None:
                tools[descriptor.name] = mode
    return GroupGrant(tools, tuple(gave))


def _tool_mode(descriptor, registry) -> str | None:
    """The mode of one extension tool for role ``expert``, or None when it is left out."""
    from qorqut.composition.policy import _extension_policy, resolve_operation_policy
    decision = _extension_policy(
        descriptor.name, {}, {}, registry,
        role_id="expert", scope="global",
        resolve=lambda other, scope="global": resolve_operation_policy(other, {}, {}, registry, role_id="expert", scope=scope),
    )
    if decision is not None:
        return decision.mode if decision.mode in GROUP_MODES else None
    declared = getattr(descriptor, "default_mode", None)
    if declared is not None:
        return declared if declared in GROUP_MODES else None
    if descriptor.effect_kind == "read":
        return "allow"
    return "signoff" if descriptor.supports_signoff else None


def _group_of(registry, extensions, name):
    """The id of the group ``name`` is a tool of, or None when it is not one a class may hold through a group: the host's
    extension-management tools are nobody's but the owner's and the coordinator's, and an owner-only or unexposed tool is
    no agent tool at all."""
    from qorqut.extension_operations import MANAGING
    if name in MANAGING or extensions is None:
        return None
    owner = extensions.extension_of(name)
    if owner is None:
        return None
    descriptor = _installed(registry, name)
    if descriptor is None or descriptor.owner_only or "mcp" not in descriptor.exposure:
        return None
    return owner


def _agent_read(descriptor) -> bool:
    """A read the coordinator can be offered over MCP: not owner-only, and exposed to the agent route."""
    return descriptor.effect_kind == "read" and "mcp" in descriptor.exposure and not descriptor.owner_only


def _offered(descriptor) -> bool:
    """A tool any agent can be offered over MCP: exposed to that route, and not the owner's alone."""
    return "mcp" in descriptor.exposure and not descriptor.owner_only


def _is_context(name) -> bool:
    return name.startswith(CONTEXT_PREFIX) or name in CONTEXT_OPERATIONS


def _installed(registry, name):
    try:
        return registry.get(name)
    except DomainError:
        return None


def coordinator_principal(application):
    """The configured coordinator's ``Principal`` while its own registration can act, or None.

    The read catalog and the startup block both start here, so the two can never disagree about who the coordinator is."""
    with application.database.read() as uow:
        return _coordinator(uow)


def _coordinator(uow):
    """``coordinator_principal`` in whichever unit of work the caller holds."""
    from qorqut.management.identity import configured_ordubashy
    coordinator = configured_ordubashy(uow)
    row = uow.repository("principals").get(coordinator) if coordinator else None
    if row is None or row["kind"] != "agent" or not row["active"]:
        return None
    return Principal(row["id"], row["kind"], row["display_name"])


def _coordinator_modes(database, registry, resolver, *, uow=None) -> dict[str, str]:
    """The names of the coordinator's effective tool list with the mode he holds each in (allow or Signoff); the role's
    policy otherwise. A caller with no store of its own reads the same registry through the role's policy."""
    if uow is not None:
        principal = _coordinator(uow)
    elif database is not None:
        with database.read() as read:
            principal = _coordinator(read)
    else:
        principal = None
    if principal is None:
        return _role_modes(registry)
    config = resolver.resolve_agent_config(principal, include_preparation=False)
    return {tool["canonical_operation"]: tool["effective_mode"] for tool in (config.data.get("tools") or ())
            if tool.get("available") and tool.get("effective_mode") in GROUP_MODES}


def _role_modes(registry) -> dict[str, str]:
    """The ``ordubashy`` role's own default policy over this registry: what a coordinator would be held in."""
    from qorqut.composition.policy import resolve_operation_policy
    defaults = _role_defaults(registry)
    modes = {}
    for descriptor in registry.installed():
        if not _offered(descriptor):
            continue
        mode = resolve_operation_policy(descriptor.name, defaults, {}, registry, role_id=ORDUBASHY_ROLE).mode
        if mode != "deny":
            modes[descriptor.name] = mode
    return modes


def _role_defaults(registry):
    from qorqut_agentic.util import load_yaml
    text = resources.files("qorqut_agentic").joinpath(*ORDUBASHY_ROLE_FILE).read_text(encoding="utf-8")
    # A name this installation does not compose is not part of the policy it is judged by.
    return {name: mode for name, mode in load_yaml(text)["default_tool_policy"].items() if registry.known(name)}
