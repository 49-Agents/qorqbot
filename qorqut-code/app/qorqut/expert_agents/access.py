"""The read-tool catalog of one expert class and its one messaging tool.

A class names layers (operational, context) plus single tools to add or leave out; it never carries a hand-kept
tool list. The catalog is derived on every request from the installed descriptors and the configured
Ordubashy's effective tool list. The sole write is the fixed agents_message_send exception; the expert transport and
message host restrict it to Ordubashy. The reads whose handlers answer only the coordinator in person are left out, since a
session calls as the owner and they would refuse every time. With no coordinator configured, the ``ordubashy`` role's
default policy stands in.
"""

from dataclasses import dataclass
from importlib import resources

from qorqut.agents.roles import ORDUBASHY_ROLE
from qorqut_operations.contracts import DomainError, Principal

# Always offered: the session asks it about the tools it holds.
ALWAYS_PRESENT = "operations_describe"
EXPERT_SEND = "agents_message_send"
# The reads whose handlers answer only the configured Ordubashy in person: a session calls as the owner's principal, so these
# would refuse on every call. They are left out of every catalog, and a class that adds one is told it does not have it.
COORDINATOR_ONLY = frozenset({"journal_entries_list", "journal_entry_get", "request_user_input"})
# The published Context graph reads; everything else that is a read is operational.
CONTEXT_OPERATIONS = frozenset({"personal_get", "relationships_list", "relationships_get", "relationship_roles_list"})
CONTEXT_PREFIX = "context_"
ORDUBASHY_ROLE_FILE = ("resources", "defaults", "roles", "imported-roles", "native", "roles", ORDUBASHY_ROLE, "role.yaml")


@dataclass(frozen=True)
class Catalog:
    """The tool names one session may call, and the class entries the installed app cannot serve."""

    names: frozenset[str]
    missing: tuple[str, ...]


def catalog_for(class_def, application, resolver) -> Catalog:
    """The class's read catalog: the coordinator's readable tools, filtered by the class's layers and lists."""
    registry = application.registry
    readable = _coordinator_reads(application, resolver, registry)
    eligible = frozenset(descriptor.name for descriptor in registry.installed()
                         if _agent_read(descriptor) and descriptor.name in readable) - COORDINATOR_ONLY
    context_names = frozenset(name for name in eligible if _is_context(name))
    operational_names = eligible - context_names
    tools = class_def.tools
    granted = set()
    if getattr(tools, "operational", "none") == "read":
        granted |= operational_names
    if getattr(tools, "context", "none") == "read":
        granted |= context_names
    missing = []
    for name in getattr(tools, "add", ()) or ():
        descriptor = _installed(registry, name)
        if descriptor is None or descriptor.name in COORDINATOR_ONLY or descriptor.effect_kind != "read":
            missing.append(name)
        else:
            granted.add(descriptor.name)
    # v1 knows no tool groups: a class that names one is told the app does not have it.
    missing.extend(getattr(tools, "groups", ()) or ())
    for name in getattr(tools, "remove", ()) or ():
        descriptor = _installed(registry, name)
        granted.discard(descriptor.name if descriptor is not None else name)
    granted.add(ALWAYS_PRESENT)
    if _installed(registry, EXPERT_SEND) is not None:
        granted.add(EXPERT_SEND)
    return Catalog(frozenset(granted), tuple(dict.fromkeys(missing)))


def _agent_read(descriptor) -> bool:
    """A read the coordinator can be offered over MCP: not owner-only, and exposed to the agent route."""
    return descriptor.effect_kind == "read" and "mcp" in descriptor.exposure and not descriptor.owner_only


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
    from qorqut.management.identity import configured_ordubashy
    with application.database.read() as uow:
        coordinator = configured_ordubashy(uow)
        row = uow.repository("principals").get(coordinator) if coordinator else None
    if row is None or row["kind"] != "agent" or not row["active"]:
        return None
    return Principal(row["id"], row["kind"], row["display_name"])


def _coordinator_reads(application, resolver, registry) -> frozenset[str]:
    """The names of the coordinator's effective tool list that are available and allowed; the role's policy otherwise."""
    principal = coordinator_principal(application)
    if principal is None:
        return _role_reads(registry)
    config = resolver.resolve_agent_config(principal, include_preparation=False)
    return frozenset(tool["canonical_operation"] for tool in (config.data.get("tools") or ())
                     if tool.get("available") and tool.get("effective_mode") == "allow")


def _role_reads(registry) -> frozenset[str]:
    """The ``ordubashy`` role's own default policy over this registry: what a coordinator would be allowed."""
    from qorqut.composition.policy import resolve_operation_policy
    defaults = _role_defaults(registry)
    return frozenset(descriptor.name for descriptor in registry.installed()
                     if _agent_read(descriptor)
                     and resolve_operation_policy(descriptor.name, defaults, {}, registry,
                                                  role_id=ORDUBASHY_ROLE).mode == "allow")


def _role_defaults(registry):
    from qorqut_agentic.util import load_yaml
    text = resources.files("qorqut_agentic").joinpath(*ORDUBASHY_ROLE_FILE).read_text(encoding="utf-8")
    # A name this installation does not compose is not part of the policy it is judged by.
    return {name: mode for name, mode in load_yaml(text)["default_tool_policy"].items() if registry.known(name)}
