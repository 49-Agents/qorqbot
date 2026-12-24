"""Carry an owner's changes to a role across a release.

The update keeps what the owner changed in a role and lets the rest follow the release. A role the owner edited is
compared with the shipped role it came from and with the role this release ships, and the result is published under
the next free number. Only ``role.yaml`` counts as the owner's change: the tool rules, the skill list and the external
connections. ``package_adoption.plan`` and ``package_adoption.apply`` use this module for every active agent;
``inspect`` shows the same comparison and writes nothing.

Plain functions on plain data: a role is a parsed ``role.yaml``, a registry is the product's operation registry. No
database and no installation is read here.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

from qorqut_operations.contracts import DomainError

from qorqut.composition.policy import STRENGTH, resolve_operation_policy
from qorqut.retired_operations import RETIRED, canonical

SHIPPED_LIST = "shipped_roles.json"
SKILL_RENAMES = {"owner-reminders": "reminders"}
SCOPES = ("project", "global")                 # a Table's tools have another rule for Global tables than for a project's


def shipped_roles() -> tuple[dict, ...]:
    """The role versions this release ships, read from the list packed with the product: one entry with ``id``,
    ``version`` and ``sha256`` of each ``role.yaml`` the release ships or ever shipped."""
    from importlib.resources import files
    data = json.loads(files("qorqut.migration").joinpath(SHIPPED_LIST).read_text("utf-8"))
    if data.get("schema_version") != 1 or not isinstance(data.get("roles"), list):
        raise DomainError("invalid_role_list", "The shipped-role list has an unknown form")
    return tuple(data["roles"])


def renamed(policy: Mapping[str, str]) -> dict:
    """``policy`` (tool name -> mode) with every old name of ``retired_operations.RETIRED`` replaced by the tool's
    current name. A mode given under the new name wins over one given under the old name."""
    if not isinstance(policy, Mapping) or not any(name in RETIRED for name in policy):
        return dict(policy or {})
    result = {}
    for name, mode in policy.items():
        new = canonical(name)
        if new != name:
            result.setdefault(new, mode)
        else:
            result[name] = mode
    return result


def gone_tools(role: Mapping, registry) -> tuple[str, ...]:
    """The tools ``role`` gives a rule for that this installation does not have, by their current name: a rule for one
    of them keeps its effect only as a deny, and any other rule is left out."""
    return tuple(sorted(name for name in renamed(role.get("default_tool_policy", {})) if not registry.known(name)))


def gone_skills(role: Mapping, available) -> tuple[str, ...]:
    """The skill ids ``role`` declares whose ``SKILL.md`` the installed layer does not have, in the declared order."""
    return tuple(skill["id"] for skill in role.get("skills", []) if skill["path"] not in available)


def gone_connections(role: Mapping, available) -> tuple[str, ...]:
    """The external connections ``role`` declares that this installation does not have, in the declared order."""
    return tuple(name for name in role.get("external_connections", []) or [] if name not in available)


def _version(version) -> tuple | None:
    try:
        return tuple(int(part) for part in str(version).split("."))
    except ValueError:
        return None


def next_number(owner, ours) -> str:
    """The next free number above both roles' numbers, in the roles' own form."""
    first = max(_version(owner["version"]) or (0,), _version(ours["version"]) or (0,))
    return ".".join(str(part) for part in first[:-1] + (first[-1] + 1,))


def _evaluable(policy, registry) -> dict:
    """``policy`` as the product can evaluate it: a rule that would make the whole map invalid is kept only in the
    form the product accepts (a gone tool only as deny, a signoff only where the tool carries one, an owner-only tool
    only as deny), and a gone tool's other rule is left out. One stale entry then cannot hide what the role gives for
    every other tool."""
    result = {}
    for name, mode in renamed(policy).items():
        if not registry.known(name):
            if mode == "deny":
                result[name] = mode
        elif not _valid(name, mode, registry) or (registry.metadata(name).owner_only and mode != "deny"):
            result[name] = "deny"
        else:
            result[name] = mode
    return result


def _gives(role, name, registry, scope="project") -> str:
    """What ``role`` gives the tool ``name`` today in one scope, through the product's own evaluation of its rules. A rule that no
    longer fits the operation (a signoff it cannot carry, a tool now owner-only) grants nothing."""
    try:
        return resolve_operation_policy(name, _evaluable(role.get("default_tool_policy", {}), registry), {},
                                        registry, role_id=role.get("id"), scope=scope).mode
    except DomainError:
        return "deny"


def _stricter(first, second) -> str:
    return first if STRENGTH[first] >= STRENGTH[second] else second


def _looser(first, second) -> str:
    return first if STRENGTH[first] <= STRENGTH[second] else second


def _valid(name, mode, registry) -> bool:
    metadata = registry.metadata(name)
    return mode != "signoff" or metadata.supports_signoff


def _tool_rules(old, owner, ours, registry):
    """``(rules, replaced, left_out)`` for the tools, old names replaced by new ones: the new role's rules, the tools
    whose rule the owner changed and is kept, and the owner changes that could not be kept, by tool name."""
    old_names = renamed(old.get("default_tool_policy", {}))
    owner_names = renamed(owner.get("default_tool_policy", {}))
    our_names = renamed(ours.get("default_tool_policy", {}))
    rules, replaced, left_out = {}, [], []
    for name in sorted(set(old_names) | set(owner_names) | set(our_names)):
        old_mode, owner_mode, our_mode = old_names.get(name), owner_names.get(name), our_names.get(name)
        changed = owner_mode != old_mode
        if not registry.known(name):
            if owner_mode == "deny":
                rules[name] = "deny"           # a deny outlives the tool, under its new name
                if changed:
                    replaced.append(name)
                continue
            if owner_mode is not None and changed:
                left_out.append(name)          # the owner's new allow or signoff for a tool that is gone
            if our_mode == "deny" and not (changed and owner_mode is None):
                rules[name] = "deny"           # ours, for a tool that may be installed later
            continue
        if not changed:
            if our_mode is not None:
                rules[name] = our_mode
            continue
        if owner_mode is None:
            continue                           # the owner removed the rule; it stays removed
        if owner_mode == "deny":
            rules[name] = "deny"               # an owner's deny works for every tool, and needs no mention
            replaced.append(name)
        elif not _valid(name, owner_mode, registry) or registry.metadata(name).owner_only:
            rules[name] = "deny"               # settled: named, and the tool stays closed to the agent
            left_out.append(name)
        else:
            rules[name] = owner_mode
            replaced.append(name)
    return rules, replaced, left_out


def _skills(old, owner, ours, available):
    """``(skills, replaced, left_out)`` for the skill list, by skill id: our role's list in our order first, then the
    skills only the owner has. A renamed skill takes our role's entry."""
    our_skills = {skill["id"]: skill for skill in ours.get("skills", [])}

    def table(role):
        result = {}
        for skill in role.get("skills", []):
            new = SKILL_RENAMES.get(skill["id"])
            if new is not None and new in our_skills:
                result[new] = {**skill, "id": new, "path": our_skills[new]["path"]}
            else:
                result[skill["id"]] = skill
        return result

    old_skills, owner_skills = table(old), table(owner)
    chosen, replaced, left_out = [], [], []
    for skill in ours.get("skills", []):
        skill_id = skill["id"]
        owner_entry = owner_skills.get(skill_id)
        changed = (owner_entry or {}).get("path") != (old_skills.get(skill_id) or {}).get("path")
        if not changed:
            if skill["path"] in available:
                chosen.append(skill)
            else:
                left_out.append(skill_id)
        elif owner_entry is None:
            continue                           # the owner removed the skill; it stays removed
        elif owner_entry["path"] in available:
            chosen.append(owner_entry)
            replaced.append(skill_id)
        else:
            left_out.append(skill_id)
    for skill_id, entry in owner_skills.items():
        if skill_id in our_skills:
            continue
        changed = entry["path"] != (old_skills.get(skill_id) or {}).get("path")
        if not changed:
            continue                           # the owner kept it and our role dropped it; it follows our role
        if entry["path"] in available:
            chosen.append(entry)
            replaced.append(skill_id)
        else:
            left_out.append(skill_id)
    return chosen, replaced, left_out


def _connections(old, owner, ours, available):
    """``(connections, replaced, left_out)`` for the external connections, by name: our role's list in our order
    first, then the connections only the owner has."""
    old_names = set(old.get("external_connections", []) or [])
    owner_names = set(owner.get("external_connections", []) or [])
    our_names = ours.get("external_connections", []) or []
    chosen, replaced, left_out = [], [], []
    for name in our_names:
        changed = (name in owner_names) != (name in old_names)
        if not changed:
            chosen.append(name)
        elif name not in owner_names:
            continue                           # the owner removed the connection; it stays removed
        elif name in available:
            chosen.append(name)
            replaced.append(name)
        else:
            left_out.append(name)
    for name in owner.get("external_connections", []) or []:
        if name in our_names or name in old_names:
            continue                           # already handled, or kept until our role dropped it
        if name in available:
            chosen.append(name)
            replaced.append(name)
        else:
            left_out.append(name)
    return chosen, replaced, left_out


def _unknown_origin_rules(owner, ours, registry):
    """``(rules, replaced, left_out)`` with the origin unknown: the stricter of what the owner's role and our role give
    today, our own rules kept underneath, and an owner rule the stricter rule overrides named."""
    owner_names = renamed(owner.get("default_tool_policy", {}))
    our_names = renamed(ours.get("default_tool_policy", {}))
    rules = _evaluable(ours.get("default_tool_policy", {}), registry)
    left_out = []
    for name in sorted(set(owner_names) | set(our_names)):
        if not registry.known(name):
            if owner_names.get(name) == "deny":
                rules[name] = "deny"           # a deny outlives the tool, under its new name
            elif name in owner_names:
                left_out.append(name)          # allow or signoff for a tool that is gone
            continue
        owner_gives, our_gives = _gives(owner, name, registry), _gives(ours, name, registry)
        bound = _stricter(owner_gives, our_gives)
        if bound != our_gives:
            rules[name] = bound if _valid(name, bound, registry) else "deny"
        if name in owner_names and STRENGTH[bound] > STRENGTH[owner_gives]:
            left_out.append(name)              # the owner's looser rule could not be kept
    return rules, [], sorted(left_out)


def _unknown_origin_skills(owner, ours, available_skills):
    """``(skills, replaced, left_out)`` with the origin unknown: only the skills both roles declare survive, in our
    role's order."""
    owner_ids = {SKILL_RENAMES.get(skill["id"], skill["id"]) for skill in owner.get("skills", [])}
    chosen = [skill for skill in ours.get("skills", [])
              if skill["id"] in owner_ids and skill["path"] in available_skills]
    chosen_ids = {entry["id"] for entry in chosen}
    left_out = sorted(skill_id for skill_id in owner_ids if skill_id not in chosen_ids)
    return chosen, [], left_out


def _unknown_origin_connections(owner, ours, available_connections):
    """``(connections, replaced, left_out)`` with the origin unknown: only the connections both roles declare survive."""
    owner_names = set(owner.get("external_connections", []) or [])
    chosen = [name for name in ours.get("external_connections", []) or []
              if name in owner_names and name in available_connections]
    left_out = sorted(owner_names - set(chosen))
    return chosen, [], left_out


def _bounded(new, owner, ours, registry, limit=None):
    """``(role, tightened)``: the safety check before publishing. In each scope and for every known tool ``new`` gives no
    more than the looser of what the owner's role and our role give there today, or no more than the stricter one with
    ``limit=_stricter`` (the origin is not known). Where it would, the stricter of the two is written. ``tightened`` names
    the tools whose rule this check had the last word on."""
    limit = limit or _looser
    rules = dict(new["default_tool_policy"])
    probe = {**new, "default_tool_policy": rules}
    tightened = []
    for name in sorted({entry.name for entry in registry.entries()} | set(rules)):
        if not registry.known(name):
            continue
        bound = None
        for scope in SCOPES:
            both = _gives(owner, name, registry, scope), _gives(ours, name, registry, scope)
            if STRENGTH[_gives(probe, name, registry, scope)] < STRENGTH[limit(*both)]:
                bound = _stricter(bound or "allow", _stricter(*both))
        if bound is not None:
            rules[name] = bound if _valid(name, bound, registry) else "deny"
            tightened.append(name)
    return probe, tightened


def carried_role(old, owner, ours, registry, *, available_skills=(), available_connections=()):
    """The role to publish for one agent, and what the owner's change cost.

    ``old`` is the shipped role the owner's role came from (a parsed ``role.yaml``), ``owner`` the role in use and
    ``ours`` the role this release ships. Returns ``{"role", "replaced", "left_out"}``: the new role under the next
    free number above both, and for tools, skills and connections each the owner changes that stayed and those that
    could not, by name. With ``old`` None the origin is unknown and the stricter of the owner's role and our role
    counts."""
    replaced, left_out = {}, {}
    if old is None:
        rules, replaced["tools"], left_out["tools"] = _unknown_origin_rules(owner, ours, registry)
        skills, replaced["skills"], left_out["skills"] = _unknown_origin_skills(owner, ours, available_skills)
        connections, replaced["connections"], left_out["connections"] = _unknown_origin_connections(
            owner, ours, available_connections)
    else:
        rules, replaced["tools"], left_out["tools"] = _tool_rules(old, owner, ours, registry)
        skills, replaced["skills"], left_out["skills"] = _skills(old, owner, ours, available_skills)
        connections, replaced["connections"], left_out["connections"] = _connections(
            old, owner, ours, available_connections)
    role = {**ours, "version": next_number(owner, ours), "default_tool_policy": rules, "skills": skills}
    if connections:
        role["external_connections"] = connections
    else:
        role.pop("external_connections", None)
    role, tightened = _bounded(role, owner, ours, registry, _stricter if old is None else _looser)
    owner_names = set(renamed(owner.get("default_tool_policy", {})))
    cut = {name for name in tightened if name in owner_names and any(
        STRENGTH[_gives(role, name, registry, scope)] > STRENGTH[_gives(owner, name, registry, scope)] for scope in SCOPES)}
    left_out["tools"] = sorted(set(left_out["tools"]) | cut)
    replaced["tools"] = [name for name in replaced["tools"] if name not in cut]
    return {"role": role, "replaced": replaced, "left_out": left_out}