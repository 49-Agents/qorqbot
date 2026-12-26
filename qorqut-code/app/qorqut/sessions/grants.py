"""What a session may use is fixed at start and never beyond the manager's own grants at that moment."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re

from qorqut_operations.contracts import DomainError, plain

# Tools of the session role itself; the manager holds none of them, and they are not compared.
OWN_OPERATIONS = frozenset({'session_report', 'public_act_check'})
MODE_RANK = {'deny': 0, 'signoff': 1, 'allow': 2}
RANK_MODE = {0: 'deny', 1: 'signoff'}
# Capabilities of the manager that a session never receives.
BARRED = frozenset({'manage_ecosystem_agents', 'coordinate_projects', 'publish_roles', 'publish_plugins',
                    'manage_shared_instructions', 'manage_agentic_layer'})
DEFAULT_CAPABILITIES = ('read_global_context',)


@dataclass
class Grant:
    toolkits: list = field(default_factory=list)       # the ids granted, as stored on the row
    plugins: list = field(default_factory=list)
    extensions: list = field(default_factory=list)
    capabilities: list = field(default_factory=lambda: list(DEFAULT_CAPABILITIES))
    overrides: dict = field(default_factory=dict)
    dropped: list = field(default_factory=list)        # requested ids the manager does not hold


def manager_profile(connection, manager_id) -> dict:
    row = connection.execute('SELECT profile_json FROM agent_profiles WHERE agent_id=?', (manager_id,)).fetchone()
    value = row['profile_json'] if row is not None else None
    value = json.loads(value) if isinstance(value, str) else value
    return value if isinstance(value, dict) else {}


def extensions_on(runtime, manager_id, connection) -> frozenset:
    registry = getattr(runtime, 'extension_registry', None) or getattr(getattr(runtime, 'resolver', None), 'extensions', None)
    if registry is None:
        return frozenset()
    try:
        return frozenset(registry.on_for(manager_id, connection=connection))
    except Exception:       # an extension layer that cannot be read grants nothing
        return frozenset()


def toolkits(runtime, connection, manager_id, requested) -> Grant:
    held = manager_profile(connection, manager_id)
    plugins = {item['id']: item for item in held.get('plugins', ()) if isinstance(item, dict) and 'id' in item}
    on = extensions_on(runtime, manager_id, connection)
    grant = Grant()
    for identity in dict.fromkeys(requested or ()):
        if identity in plugins:
            grant.plugins.append(json.loads(json.dumps(plugins[identity])))
        elif identity in on:
            grant.extensions.append(identity)
        else:
            grant.dropped.append(identity)
            continue
        grant.toolkits.append(identity)
    if grant.extensions:
        # Inert without the switch and an allowed role: it lets the extension's own tools resolve for the session.
        grant.capabilities = sorted({*DEFAULT_CAPABILITIES, *(set(held.get('scope', {}).get('global_capabilities', ())) - BARRED)})
    return grant


def missing_tools(registry, extensions, text, given) -> dict:
    """``{toolkit: [tools]}`` for the tools ``text`` names whose plugin or extension is not in ``given``."""
    missing = {}
    for name in sorted(set(re.findall(r'[a-z][a-z0-9]*(?:_[a-z0-9]+)+', text))):
        try:
            owner = registry.required_plugin_for(name) or (extensions.extension_of(name) if extensions is not None else None)
        except DomainError:                 # not the name of a tool
            continue
        if owner and owner not in given:
            missing.setdefault(owner, []).append(name)
    return missing


def _ranks(resolver, profile, connection) -> dict:
    from qorqut.agents.resolver import contract_tools_in_effect, effective_tool_policy
    role = resolver.catalog.get('role', plain(profile.data['role']), connection=connection)
    contract = contract_tools_in_effect(getattr(resolver, 'extensions', None), profile, connection=connection)
    return {row['canonical_operation']: MODE_RANK[row['effective_mode']]
            for row in effective_tool_policy(profile, role, resolver.registry, contract=contract) if row['available']}


def clamp(runtime, connection, manager_id, profile_values) -> dict:
    """Overrides that lower every tool of the new profile to the manager's own mode; nothing is raised."""
    resolver = getattr(runtime, 'resolver', None)
    if resolver is None or not hasattr(resolver, 'catalog'):
        return {}
    from qorqut.agents.models import AgentProfile
    session = AgentProfile.from_dict(profile_values, resolver.registry)
    manager = AgentProfile.from_dict({**manager_profile(connection, manager_id)}, resolver.registry, stored=True)
    held, wanted = _ranks(resolver, manager, connection), _ranks(resolver, session, connection)
    return {name: RANK_MODE[held.get(name, 0)] for name, rank in sorted(wanted.items())
            if name not in OWN_OPERATIONS and rank > held.get(name, 0)}
