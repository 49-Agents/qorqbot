"""Offline adoption of a release's role and plugin packages by an existing installation.

A fresh installation publishes the shipped roles and plugins and pins them in the first agent profiles
(``bootstrap/initialize.py``). An existing installation keeps the packages and pins it holds: the instruction update replaces
the authored text of roles, skills and plugins, while the catalog packages in the database (immutable, digest-pinned) and the
pins in the agent profiles change only through owner operations (``roles_publish``/``plugins_publish`` and ``agents_update``).
A pin that stays behind the release has these consequences: the role and plugin text agents read still comes from the authored
layer (role brief, skills and tool wording are read from it by package id, not from the pinned copy), but the pinned manifest
decides which tools and skills exist, the role version shown in the agent's identity is the pinned one, and a plugin the
release gives Ordubashy's profile is absent (the agent-control tools).

``inspect`` and ``apply`` use the same arguments as the service start command (``--workspace``, ``--instance-root``, ``--component``,
``--extensions-config``), run with the service stopped and after ``qorqut.migration.upgrade apply``. Both take the instance
ownership, so a running service refuses them. ``apply`` does exactly what the owner would do by hand, through the same operations:

1. publish every package of the release's ``package-sources.json`` that the installation does not hold yet (a published version
   whose bytes differ is reported as a conflict and left alone);
2. move each active agent's role pin and each plugin pin to the release's version when that is newer (a plugin's config is kept).
   An agent whose role the owner changed keeps what the owner changed: the release's role with those changes is published
   under the next free number above both (``role_adoption``, ``role_carry``), and the result names what could not be kept;
3. take a retired capability (``DROPPED_CAPABILITIES``) out of each stored profile's scope, so that the profile is again valid
   for a strict write; the capability granted nothing since it was retired;
4. give the configured Ordubashy ``coordinate_projects`` when the installation has no project row at all (an archived project
   is still a project), so that an installation that never had one can still get its first; an installation that has a
   project keeps its restrictions;
5. give Ordubashy the plugins in ``ENSURED`` (the agent-control tools) when his profile has none, with an empty config;
6. create the Watcher when the installation has no active holder of the ``watcher`` role (``qorqut.watcher.seed.ensure_watcher``,
   the function the fresh installation seeds it with);
7. give Ordubashy the current assignment when the saved one is, word for word, the one an earlier release gave him. Any
   other text is the owner's and is never rewritten; an assignment that names a removed tool is only named in the result.

Every active agent is built at the start and at the end. One that cannot be built at the end refuses the step with its name
and the reason, unless it could not be built at the start either, for the same reason and not because of its role. That one is
only named; when its profile would change, it stays as it was and the next update tries again. The configured Ordubashy is the
exception: the step is refused whenever he cannot be built at the end or his change is refused, whatever the reason.

Every step is idempotent: a second run changes nothing, and an installation that is already current is not touched. Pins only
move forward. One ``agents_update`` is made per agent that needs a change, and nothing is written to the instruction history.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from qorqut_agentic.behavior.seeds import runtime_text
from qorqut_operations.contracts import DomainError, InvocationOptions

from qorqut.agents.roles import ORDUBASHY_ROLE, WATCHER_ROLE
from qorqut.migration import role_adoption
from qorqut.retired_operations import REMOVED
from qorqut.service.instance_arguments import add_instance_arguments, instance_paths_from_arguments
from qorqut.watcher.seed import ensure_watcher, holder

# Plugin id -> the role whose profiles must hold it. A fresh installation gives these to Ordubashy at seed
# (``bootstrap/initialize.py: ORDUBASHY_PLUGINS``); a profile without them is given them here.
ENSURED = {}
# Capabilities that were retired (``agents.models.RETIRED_GLOBAL_CAPABILITIES``) and that this release takes out of stored profiles.
DROPPED_CAPABILITIES = ("manage_delegated_assignments",)
# Every assignment an earlier release gave Ordubashy (``initial-ordubashy-assignment``), word for word. A change of that
# text adds the one it replaces here.
_MANAGE = "Manage operational records, useful context, attention and secretary work directly. "
_ON_A_BRIEF = " Delegate only to a permanent worker the owner selects on that brief, within the approved handover."
EARLIER_ASSIGNMENTS = frozenset({
    "Coordinate the owner's work across projects and register workers when asked.",
    "Coordinate the owner's work, maintain operational records and useful context, and delegate independent execution to "
    "permanent agents. Create more workers when useful for parallel work.",
    "Coordinate the owner's work, maintain operational records and useful context, and send other work to the owner as a "
    "brief and delegate it to a permanent agent only when the owner authorizes the assignment.",
    "Manage records, attention and secretary work directly. Brief the owner on the Task for other new work. Delegate only "
    "to a worker the owner selects on that brief, within the approved handover.",
    _MANAGE + "Brief the owner on the Task for other new work." + _ON_A_BRIEF,
    _MANAGE + "Prefer existing permanent workers for read-only questions. Run independent questions in parallel. Workers can "
    "also handle established routines. Submit new deliverables as owner briefs.",
    _MANAGE + "Use sessions for new work that needs an agent. Keep existing permanent workers' work current until retirement.",
})


def _key(version):
    try:
        return tuple(int(part) for part in str(version).split("."))
    except (TypeError, ValueError):
        return None


def _newer(version, than):
    new, old = _key(version), _key(than)
    return new is not None and old is not None and new > old


def profile_changes(profile, refs):
    """``(changes, notes)`` for one stored profile: the ``agents_update`` changes that bring its pins to ``refs`` (the release's
    package references by ``(kind, id)``), or ``({}, [])`` when it is already current. Pins only move forward."""
    changes, notes = {}, []
    role = profile["role"]
    target = refs.get(("role", role["id"]))
    if target is not None and _newer(target["version"], role["version"]):
        changes["role"] = target
        notes.append(f"role {role['id']} {role['version']} -> {target['version']}")
    plugins, moved = [], False
    for grant in profile["plugins"]:
        target = refs.get(("plugin", grant["id"]))
        if target is not None and _newer(target["version"], grant["version"]):
            plugins.append({**target, "config": grant["config"]})
            notes.append(f"plugin {grant['id']} {grant['version']} -> {target['version']}")
            moved = True
        else:
            plugins.append(grant)
    for plugin_id, role_id in ENSURED.items():
        target = refs.get(("plugin", plugin_id))
        if target is not None and role["id"] == role_id and all(grant["id"] != plugin_id for grant in plugins):
            plugins.append({**target, "config": {}})
            notes.append(f"plugin {plugin_id} added at {target['version']}")
            moved = True
    if moved:
        changes["plugins"] = plugins
    scope = profile.get("scope")
    if isinstance(scope, dict):
        held = [name for name in scope.get("global_capabilities", ()) if name in DROPPED_CAPABILITIES]
        if held:
            changes["scope"] = {**scope, "global_capabilities": [name for name in scope["global_capabilities"]
                                                                  if name not in DROPPED_CAPABILITIES]}
            notes.extend(f"capability {name} removed" for name in held)
    if role["id"] == ORDUBASHY_ROLE and profile.get("assignment_brief", "").strip() in EARLIER_ASSIGNMENTS:
        changes["assignment_brief"] = runtime_text("initial-ordubashy-assignment").strip()
        notes.append("assignment of an earlier release replaced with the current one")
    return changes, notes


def removed_tools(assignment, registry):
    """The removed tools an assignment names. One that an installed extension provides again is an ordinary tool."""
    known = getattr(registry, "known", None)
    return sorted(name for name in set(re.findall(r"\w+", assignment)) & REMOVED if not (callable(known) and known(name)))


def watcher_step(connection, refs):
    """The Watcher the release ships, or None: created only when the installation has no active holder of the role."""
    role = refs.get(("role", WATCHER_ROLE))
    if role is None or holder(connection) is not None:
        return None
    return {"action": "create", "role": role}


def plan(runtime, workspace, paths):
    """Read-only: what ``apply`` would do. Returns ``{"packages": [...], "profiles": [...], "conflicts": [...], "carried"?,
    "watcher"?, "assignments"?}``; ``carried`` are the release's roles with an owner's changes, ``assignments`` one line for
    each agent whose assignment names a removed tool."""
    from qorqut.catalog.packages import load_package
    from qorqut.catalog.sources import load_sources
    from qorqut.management.identity import configured_ordubashy

    packages, conflicts, refs, ours = [], [], {}, {}
    with runtime.database.read() as uow:
        agents = [(row, json.loads(row["profile_json"])) for row in uow.connection.execute(
            "SELECT agent_id, name, revision, profile_json FROM agent_profiles WHERE status='active' ORDER BY name")]
        held = {stored["role"]["id"] for _, stored in agents}
        roles = role_adoption.RoleCarry(runtime, uow.connection, ours)
        for source_id, (kind, root, manifest) in sorted(load_sources(workspace, paths=paths).items()):
            package = load_package(root, manifest, kind, runtime.registry)
            ref = package.ref
            if kind == "role":
                ours[ref["id"]] = package
            row = uow.connection.execute("SELECT digest FROM artifacts WHERE kind=? AND artifact_id=? AND version=?",
                                         (kind, ref["id"], ref["version"])).fetchone()
            if row is not None and row["digest"] != ref["digest"]:
                if kind == "role" and ref["id"] in held and roles.number_taken(ref["id"]):
                    continue                   # the number is an owner's role: every holder gets the release's role carried
                conflicts.append({"source": source_id, "kind": kind, "version": ref["version"],
                                  "reason": "A different package is already published under this version"})
                continue
            refs[(kind, ref["id"])] = ref
            packages.append({"source": source_id, "kind": kind, "id": ref["id"], "version": ref["version"],
                             "action": "present" if row is not None else "publish"})
        # The first project of an installation that never had one: only the configured Ordubashy is given the right, and
        # only while the ``projects`` table is empty (an archived project is still a project), so an installation that has
        # a project keeps its restrictions.
        first = uow.connection.execute("SELECT 1 FROM projects LIMIT 1").fetchone() is None
        configured = configured_ordubashy(uow) if first else None
        profiles, assignments = [], []
        for row, stored in agents:
            carried = roles.target(stored["role"])
            if carried is None:
                changes, notes = profile_changes(stored, refs)
            else:
                # The owner changed this role, so its number says nothing: only the plugins move by theirs.
                changes, notes = profile_changes(stored, {key: ref for key, ref in refs.items() if key[0] != "role"})
                if carried[0] != stored["role"]:
                    changes["role"] = carried[0]
                notes = [*carried[1], *notes]
            scope = changes.get("scope") or stored.get("scope")
            if (row["agent_id"] == configured and isinstance(scope, dict)
                    and "coordinate_projects" not in scope.get("global_capabilities", ())):
                # The same single change as the other scope edit, so one ``agents_update`` carries both.
                changes["scope"] = {**scope, "global_capabilities": [*scope.get("global_capabilities", ()),
                                                                     "coordinate_projects"]}
                notes.append("capability coordinate_projects granted")
            gone = removed_tools(changes.get("assignment_brief") or stored.get("assignment_brief", ""), runtime.registry)
            if gone:
                assignments.append(f"agent {row['name']}: the assignment names {', '.join(gone)}, which no longer exists; "
                                   "it stays as written")
            if changes:
                profiles.append({"agent_id": row["agent_id"], "name": row["name"], "revision": row["revision"],
                                 "changes": changes, "summary": notes})
        watcher = watcher_step(uow.connection, refs)
    result = {"packages": packages, "profiles": profiles, "conflicts": conflicts}
    if roles.carries:
        result["carried"] = roles.carries
    if watcher is not None:
        result["watcher"] = watcher
    if assignments:
        result["assignments"] = assignments
    return result


def apply(runtime, owner_context, plan_, broken=frozenset(), main=None):
    """Publish, then move the pins, then register the Watcher, through the owner's own operations. Returns what was done.
    ``broken`` are the ids of agents that cannot be built for a reason outside their role: the product refuses every change
    of such a profile, so it stays as it was, ``unchanged`` in the result names it, and the next update tries again. A
    refused change of ``main``, the configured Ordubashy, always stops the step."""
    done = {"published": [], "profiles": [], "watcher": None}
    try:
        _apply(runtime, owner_context, plan_, done, broken, main)
    except ValueError as error:
        raise _out_of_date(error) from error
    return done


def _out_of_date(error):
    """Composing a profile against instruction text that does not match this release's code (the instruction update has not
    been applied yet) fails with a plain ValueError; nothing has been written by that profile."""
    return DomainError("instructions_out_of_date", "The installed instructions do not match this release; run the instruction "
                       f"update before this step (what was done so far is kept; run it again afterwards): {error}")


def adopt(runtime, owner_context, plan_):
    """``apply`` between two looks at every active agent: one that cannot be built at the end refuses the step. ``named`` in
    the result are the agents that could not be built at the start either, for a reason outside their role; Ordubashy is never
    one of them."""
    before, main = role_adoption.builds(runtime), role_adoption.main_agent(runtime)
    broken = frozenset(agent_id for agent_id, (_, role, error) in before.items()
                       if error is not None and role_adoption.role_problem(runtime, role) is None)
    done = apply(runtime, owner_context, plan_, broken, main)
    if named := role_adoption.judge(runtime, before, main, done.get("unchanged", ())):
        done["named"] = named
    return done


def _apply(runtime, owner_context, plan_, done, broken=frozenset(), main=None):
    for package in plan_["packages"]:
        if package["action"] != "publish":
            continue
        operation = "roles_publish" if package["kind"] == "role" else "plugins_publish"
        result = runtime.application.invoke(owner_context, operation, {"source_id": package["source"]},
                                            InvocationOptions(idempotency_key=f"adopt-{package['source']}-{package['version']}"))
        if result.status != "ok":
            raise DomainError("adoption_failed", f"Publishing {package['source']} {package['version']} was refused: {result.error}")
        done["published"].append(f"{package['kind']} {package['id']}@{package['version']}")
    for role in plan_.get("carried", ()):
        result = role_adoption.publish(runtime, role, lambda operation, arguments: runtime.application.invoke(
            owner_context, operation, arguments,
            InvocationOptions(idempotency_key=f"adopt-{role['id']}-{role['source']}-{role['version']}")))
        if result.status != "ok":
            raise DomainError("adoption_failed", f"Publishing role {role['id']} {role['version']} was refused: {result.error}")
        done["published"].append(f"role {role['id']}@{role['version']}")
    for item in plan_["profiles"]:
        try:
            result = runtime.application.invoke(
                owner_context, "agents_update", {"agent_id": item["agent_id"], "changes": item["changes"]},
                InvocationOptions(idempotency_key=f"adopt-{item['agent_id']}-r{item['revision']}",
                                  expected_revision=item["revision"]))
        except ValueError as error:
            if item["agent_id"] != main:
                raise
            raise role_adoption.stopped(_out_of_date(error))
        if result.status != "ok" and item["agent_id"] == main:
            error = result.error or {"message": "The change of his profile was not made", "code": result.status}
            raise role_adoption.stopped(DomainError(error["code"], error["message"]))
        if result.status != "ok" and item["agent_id"] in broken:
            done.setdefault("unchanged", []).append(item["agent_id"])
            continue
        if result.status != "ok":
            raise DomainError("adoption_failed", f"Updating the pins of {item['name']} was refused: {result.error}")
        done["profiles"].append({"agent_id": item["agent_id"], "name": item["name"], "summary": item["summary"]})
    if plan_.get("watcher"):
        done["watcher"] = {"action": "created", "agent_id": ensure_watcher(
            runtime, owner_context, role_ref=plan_["watcher"]["role"])}


def run(options):
    from qorqut.bootstrap.initialize import owner_context
    from qorqut.composition.assembly import host_assembly, open_database
    from qorqut.composition.extension_tables import recorded
    from qorqut.extensions import installed_selection
    from qorqut.installation import extensions_configuration
    from qorqut.service.changes import ChangeFeed
    from qorqut.service.runtime import build_runtime

    paths = instance_paths_from_arguments(options, required=("app", "dashboard"))
    selection = (installed_selection() if options.extensions_config is None
                 else installed_selection(extensions_configuration(options.extensions_config)))
    database = open_database(paths, host_assembly(ChangeFeed(), selection, tables=recorded(paths.database)))
    runtime = None
    try:
        # The extensions' code is loaded as the service loads it: a profile may hold a setting for an operation that a
        # contract extension provides (Ordubashy's ``whatsapp_send``), and moving its pin checks every setting it holds.
        runtime = build_runtime(options.workspace, paths=paths, database=database, extensions=selection,
                                extension_code=True)
        with runtime.owned_preparation():
            with database.read() as uow:
                owner = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()[0]
            wanted = plan(runtime, options.workspace, paths)
            result = {"plan": wanted}
            if options.command == "apply":
                result["done"] = adopt(runtime, owner_context(owner), wanted)
        return result
    finally:
        if runtime is not None:
            runtime.domains.shared_context.close()
        database.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["inspect", "apply"])
    parser.add_argument("--workspace", type=Path, required=True, help="The release folder the service is started with")
    add_instance_arguments(parser)
    parser.add_argument("--extensions-config", type=Path)
    options = parser.parse_args(argv)
    try:
        result = run(options)
        response, status = {"ok": True, **result}, 0
        if result["plan"]["conflicts"]:
            status = 1
    except DomainError as error:
        response, status = {"ok": False, "error": error.to_dict()}, 1
    sys.stdout.write(json.dumps(response, indent=1, default=str) + "\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
