"""Plain functions on plain data: a role is a parsed ``role.yaml``, ``ours`` the one this release ships, ``owner`` the one in use
and ``old`` the shipped one that ``owner`` was made from. Each part of the carried role comes as ``(kept, replaced, left_out)``."""
from importlib.resources import files
import json

from qorqut_operations.contracts import DomainError
from qorqut.composition.policy import STRENGTH, resolve_operation_policy
from qorqut.retired_operations import RETIRED, canonical

_SKILL_RENAMES = {'owner-reminders': 'reminders'}
_SCOPES = ('project', 'global')


def shipped_roles():
    data = json.loads(files('qorqut.migration').joinpath('shipped_roles.json').read_text('utf-8'))
    if data.get('schema_version') != 1 or not isinstance(data.get('roles'), list):
        raise DomainError('invalid_role_list', 'The shipped-role list has an unknown form')
    return tuple(data['roles'])


def renamed(policy):
    """``policy`` (tool -> mode) under the current tool names; a mode given under the current name wins."""
    policy = dict(policy or {})
    if policy.keys().isdisjoint(RETIRED):
        return policy
    current = {name: mode for name, mode in policy.items() if canonical(name) == name}
    result = {}
    for name, mode in policy.items():
        new = canonical(name)
        result.setdefault(new, current.get(new, mode))
    return result


def _policy(role):
    return renamed(role.get('default_tool_policy', {}))


def _connections(role):
    return role.get('external_connections') or []


def next_number(owner, ours):
    def number(role):
        try:
            return tuple(int(part) for part in str(role['version']).split('.'))
        except ValueError:
            return (0,)
    *first, last = max(number(owner), number(ours))
    return '.'.join(map(str, (*first, last + 1)))


def _signable(name, mode, registry):
    """``mode``, or deny where it is a signoff that the tool cannot carry."""
    return mode if mode != 'signoff' or registry.metadata(name).supports_signoff else 'deny'


def _grantable(name, mode, registry):
    return 'deny' if registry.metadata(name).owner_only else _signable(name, mode, registry)


def _gives(role, name, registry, scope='project'):
    """The mode that the product's own evaluation gives the tool. Rules it would refuse are first made ones it accepts, because
    one of them would make the whole map invalid."""
    try:
        return resolve_operation_policy(name, _evaluable(role, registry), {}, registry, role_id=role.get('id'), scope=scope).mode
    except DomainError:
        return 'deny'


def _evaluable(role, registry):
    return {name: _grantable(name, mode, registry) if registry.known(name) else mode
            for name, mode in _policy(role).items() if mode == 'deny' or registry.known(name)}


def _stricter(*modes):
    return max(modes, key=STRENGTH.__getitem__)


def _looser(*modes):
    return min(modes, key=STRENGTH.__getitem__)


def _tools(old, owner, ours, registry):
    before, mine, release = map(_policy, (old, owner, ours))
    rules, replaced, left_out = {}, [], []
    for name in sorted({*before, *mine, *release}):
        known, mode, changed = registry.known(name), mine.get(name), mine.get(name) != before.get(name)
        if mode == 'deny' and (changed or not known):
            rules[name] = 'deny'                # an owner's deny outlives the tool
            if changed:
                replaced.append(name)
        elif not known:
            if changed and mode is not None:
                left_out.append(name)
            if release.get(name) == 'deny' and (mode is not None or not changed):
                rules[name] = 'deny'            # for a tool that may be installed later
        elif not changed:
            if name in release:
                rules[name] = release[name]
        elif mode is not None:
            rules[name] = _grantable(name, mode, registry)
            (replaced if rules[name] == mode else left_out).append(name)
    return rules, replaced, left_out


def _merged(old, owner, ours, available, place, always):
    """Merge three lists of ``(name, entry)``: the entries of ours in its order, then those only the owner has. A changed
    ``place`` of an entry is the owner's change; ``always`` keeps an unchanged entry of ours that is not available."""
    before, mine, release = map(dict, (old, owner, ours))
    chosen, replaced, left_out = [], [], []
    for name, entry in [*ours, *((name, None) for name, _ in owner if name not in release)]:
        held = mine.get(name)
        if place(held) == place(before.get(name)):
            if entry is not None:
                if always or place(entry) in available:
                    chosen.append(entry)
                else:
                    left_out.append(name)
        elif held is not None:
            if place(held) in available:
                chosen.append(held)
                replaced.append(name)
            else:
                left_out.append(name)
    return chosen, replaced, left_out


def _skills(old, owner, ours, available):
    release = {skill['id']: skill for skill in ours.get('skills', [])}

    def table(role):
        result = {}
        for skill in role.get('skills', []):
            new = _SKILL_RENAMES.get(skill['id'])
            if new in release:
                skill = {**skill, 'id': new, 'path': release[new]['path']}
            result[skill['id']] = skill
        return list(result.items())
    return _merged(table(old), table(owner), [(skill['id'], skill) for skill in ours.get('skills', [])], available,
                   lambda skill: skill and skill['path'], False)


def _parts_of_unknown_origin(owner, ours, registry, skills, connections):
    """Without ``old`` nothing says what the owner changed: the stricter rule of both roles counts for a tool, and a skill or a
    connection has to be in both."""
    mine, release = _policy(owner), _policy(ours)
    rules, left_out = _evaluable(ours, registry), []
    for name in sorted({*mine, *release}):
        if registry.known(name):
            given, shipped = _gives(owner, name, registry), _gives(ours, name, registry)
            bound = _stricter(given, shipped)
            if bound != shipped:
                rules[name] = _signable(name, bound, registry)
            if name in mine and bound != given:
                left_out.append(name)
        elif mine.get(name) == 'deny':
            rules[name] = 'deny'
        elif name in mine:
            left_out.append(name)
    yield rules, [], left_out
    held = {_SKILL_RENAMES.get(skill['id'], skill['id']) for skill in owner.get('skills', [])}
    both = [skill for skill in ours.get('skills', []) if skill['id'] in held and skill['path'] in skills]
    yield both, [], sorted(held - {skill['id'] for skill in both})
    held = set(_connections(owner))
    both = [name for name in _connections(ours) if name in held and name in connections]
    yield both, [], sorted(held - set(both))


def _bounded(new, owner, ours, registry, limit=None):
    """``(role, tightened)``: ``new``, where in no scope a known tool gives more than ``limit`` (default the looser) of what
    ``owner`` and ``ours`` give it today. Where it would, the stricter of the two is written and the tool named."""
    limit = limit or _looser
    rules = dict(new['default_tool_policy'])
    role, tightened = {**new, 'default_tool_policy': rules}, []
    for name in sorted({entry.name for entry in registry.entries()} | rules.keys()):
        if not registry.known(name):
            continue
        broken = []
        for scope in _SCOPES:
            both = _gives(owner, name, registry, scope), _gives(ours, name, registry, scope)
            if STRENGTH[_gives(role, name, registry, scope)] < STRENGTH[limit(*both)]:
                broken += both
        if broken:
            rules[name] = _signable(name, _stricter(*broken), registry)
            tightened.append(name)
    return role, tightened


def carried_role(old, owner, ours, registry, *, available_skills=(), available_connections=()):
    """``{'role', 'replaced', 'left_out'}``: the role to publish under the next free number and, for tools, skills and connections,
    the names of the owner's changes that stay and of those that cannot. ``old`` is None when it is not known."""
    if old is None:
        parts = _parts_of_unknown_origin(owner, ours, registry, available_skills, available_connections)
    else:
        pairs = [[(name, name) for name in _connections(role)] for role in (old, owner, ours)]
        parts = (_tools(old, owner, ours, registry), _skills(old, owner, ours, available_skills),
                 _merged(*pairs, available_connections, lambda name: name, True))
    kept, replaced, left_out = (dict(zip(('tools', 'skills', 'connections'), part)) for part in zip(*parts))
    role = {**ours, 'version': next_number(owner, ours), 'default_tool_policy': kept['tools'], 'skills': kept['skills'],
            'external_connections': kept['connections']}
    if not kept['connections']:
        del role['external_connections']
    role, tightened = _bounded(role, owner, ours, registry, _stricter if old is None else _looser)
    cut = {name for name in _policy(owner).keys() & set(tightened) if any(
        STRENGTH[_gives(role, name, registry, scope)] > STRENGTH[_gives(owner, name, registry, scope)] for scope in _SCOPES)}
    left_out['tools'] = sorted(cut.union(left_out['tools']))
    replaced['tools'] = [name for name in replaced['tools'] if name not in cut]
    return {'role': role, 'replaced': replaced, 'left_out': left_out}
