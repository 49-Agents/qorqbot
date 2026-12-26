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
import argparse
import json
import re
from pathlib import Path
import sys

from qorqut_agentic.behavior.seeds import runtime_text
from qorqut_operations.contracts import DomainError, InvocationOptions
from qorqut.agents.roles import ORDUBASHY_ROLE, WATCHER_ROLE
from qorqut.migration import role_adoption
from qorqut.retired_operations import REMOVED
from qorqut.service.instance_arguments import add_instance_arguments, instance_paths_from_arguments
from qorqut.watcher.seed import ensure_watcher, holder

ENSURED = {}                # plugin id -> the role whose profiles must hold it
DROPPED_CAPABILITIES = ('manage_delegated_assignments',)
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


def _newer(target, held):
    def number(reference):
        return tuple(int(part) for part in str(reference['version']).split('.'))
    try:
        return target is not None and number(target) > number(held)
    except ValueError:
        return False


def profile_changes(profile, refs):
    """The ``agents_update`` changes that bring a stored profile to ``refs`` (``(kind, id)`` -> reference), and their notes."""
    changes, notes, role = {}, [], profile['role']
    target = refs.get(('role', role['id']))
    if _newer(target, role):
        changes['role'] = target
        notes.append(f"role {role['id']} {role['version']} -> {target['version']}")
    plugins = []
    for grant in profile['plugins']:
        target = refs.get(('plugin', grant['id']))
        if _newer(target, grant):
            notes.append(f"plugin {grant['id']} {grant['version']} -> {target['version']}")
            grant = {**target, 'config': grant['config']}
        plugins.append(grant)
    for plugin, role_id in ENSURED.items():
        target = refs.get(('plugin', plugin))
        if target is not None and role['id'] == role_id and all(grant['id'] != plugin for grant in plugins):
            plugins.append({**target, 'config': {}})
            notes.append(f"plugin {plugin} added at {target['version']}")
    if len(notes) > len(changes):
        changes['plugins'] = plugins
    scope = profile.get('scope')
    held = scope.get('global_capabilities', ()) if isinstance(scope, dict) else ()
    if dropped := [name for name in held if name in DROPPED_CAPABILITIES]:
        changes['scope'] = {**scope, 'global_capabilities': [name for name in held if name not in dropped]}
        notes += [f'capability {name} removed' for name in dropped]
    if role['id'] == ORDUBASHY_ROLE and profile.get('assignment_brief', '').strip() in EARLIER_ASSIGNMENTS:
        changes['assignment_brief'] = runtime_text('initial-ordubashy-assignment').strip()
        notes.append('assignment of an earlier release replaced with the current one')
    return changes, notes


def removed_tools(assignment, registry):
    """The removed tools an assignment names. One that an installed extension provides again is an ordinary tool."""
    known = getattr(registry, 'known', None)
    return sorted(name for name in set(re.findall(r'\w+', assignment)) & REMOVED if not (callable(known) and known(name)))


def plan(runtime, workspace, paths):
    """What ``apply`` would do; writes nothing. ``assignments``: one line for each agent whose assignment names a removed
    tool."""
    from qorqut.catalog.packages import load_package
    from qorqut.catalog.sources import load_sources
    from qorqut.management.identity import configured_ordubashy

    result = {'packages': [], 'profiles': [], 'conflicts': []}
    refs, ours, assignments = {}, {}, []
    with runtime.database.read() as uow:
        agents = [(row, json.loads(row['profile_json'])) for row in uow.connection.execute(
            "SELECT agent_id, name, revision, profile_json FROM agent_profiles WHERE status='active' ORDER BY name")]
        held_roles = {profile['role']['id'] for _, profile in agents}
        roles = role_adoption.RoleCarry(runtime, uow.connection, ours)
        for source, (kind, root, manifest) in sorted(load_sources(workspace, paths=paths).items()):
            package = load_package(root, manifest, kind, runtime.registry)
            ref = package.ref
            if kind == 'role':
                ours[ref['id']] = package
            stored = uow.connection.execute('SELECT digest FROM artifacts WHERE kind=? AND artifact_id=? AND version=?',
                                            (kind, ref['id'], ref['version'])).fetchone()
            if stored is None or stored['digest'] == ref['digest']:
                refs[(kind, ref['id'])] = ref
                result['packages'].append({'source': source, 'kind': kind, 'id': ref['id'], 'version': ref['version'],
                                           'action': 'publish' if stored is None else 'present'})
            elif not (kind == 'role' and ref['id'] in held_roles and roles.number_taken(ref['id'])):
                # An owner's role under this number is no conflict: every holder gets the release's role carried.
                result['conflicts'].append({'source': source, 'kind': kind, 'version': ref['version'],
                                            'reason': 'A different package is already published under this version'})
        # An archived project counts too: only an installation that never had a project gets the right to make its first.
        none_yet = uow.connection.execute('SELECT 1 FROM projects LIMIT 1').fetchone() is None
        configured = configured_ordubashy(uow) if none_yet else None
        for row, profile in agents:
            carried = roles.target(profile['role'])
            if carried is None:
                changes, notes = profile_changes(profile, refs)
            else:
                changes, notes = profile_changes(profile, {key: ref for key, ref in refs.items() if key[0] != 'role'})
                if carried[0] != profile['role']:
                    changes['role'] = carried[0]
                notes = [*carried[1], *notes]
            scope = changes.get('scope') or profile.get('scope')
            if row['agent_id'] == configured and isinstance(scope, dict):
                capabilities = scope.get('global_capabilities', ())
                if 'coordinate_projects' not in capabilities:
                    changes['scope'] = {**scope, 'global_capabilities': [*capabilities, 'coordinate_projects']}
                    notes.append('capability coordinate_projects granted')
            gone = removed_tools(changes.get('assignment_brief') or profile.get('assignment_brief', ''), runtime.registry)
            if gone:
                assignments.append(f"agent {row['name']}: the assignment names {', '.join(gone)}, which no longer exists; "
                                   "it stays as written")
            if changes:
                result['profiles'].append({'agent_id': row['agent_id'], 'name': row['name'], 'revision': row['revision'],
                                           'changes': changes, 'summary': notes})
        watcher = refs.get(('role', WATCHER_ROLE))
        if roles.carries:
            result['carried'] = roles.carries
        if watcher is not None and holder(uow.connection) is None:
            result['watcher'] = {'action': 'create', 'role': watcher}
        if assignments:
            result['assignments'] = assignments
    return result


def _out_of_date(error):
    return DomainError('instructions_out_of_date', 'The installed instructions do not match this release; run the instruction update '
                       f'before this step (what was done so far is kept; run it again afterwards): {error}')


def apply(runtime, owner_context, plan_, broken=frozenset(), main=None):
    """Carry out a plan through the owner's operations. A refused change of an agent in ``broken`` leaves it as it was, listed under
    ``unchanged``; a refused change of ``main`` always stops the step."""
    try:
        return _apply(runtime, owner_context, plan_, broken, main)
    except ValueError as error:         # what a profile raises against instruction text of another release
        raise _out_of_date(error) from error


def _apply(runtime, owner_context, plan_, broken, main):
    done = {'published': [], 'profiles': [], 'watcher': None}

    def invoke(operation, arguments, key, **options):
        return runtime.application.invoke(owner_context, operation, arguments, InvocationOptions(idempotency_key=f'adopt-{key}', **options))

    def published(result, what, kind, item):
        if result.status != 'ok':
            raise DomainError('adoption_failed', f"Publishing {what} {item['version']} was refused: {result.error}")
        done['published'].append(f"{kind} {item['id']}@{item['version']}")
    for item in plan_['packages']:
        if item['action'] == 'publish':
            operation = 'roles_publish' if item['kind'] == 'role' else 'plugins_publish'
            published(invoke(operation, {'source_id': item['source']}, f"{item['source']}-{item['version']}"),
                      item['source'], item['kind'], item)
    for item in plan_.get('carried', ()):
        key = f"{item['id']}-{item['source']}-{item['version']}"
        published(role_adoption.publish(runtime, item, lambda operation, arguments: invoke(operation, arguments, key)),
                  f"role {item['id']}", 'role', item)
    for item in plan_['profiles']:
        agent = item['agent_id']
        try:
            result = invoke('agents_update', {'agent_id': agent, 'changes': item['changes']}, f"{agent}-r{item['revision']}",
                            expected_revision=item['revision'])
        except ValueError as error:
            if agent == main:
                raise role_adoption.stopped(_out_of_date(error))
            raise
        if result.status == 'ok':
            done['profiles'].append({'agent_id': agent, 'name': item['name'], 'summary': item['summary']})
        elif agent == main:
            error = result.error or {'message': 'The change of his profile was not made', 'code': result.status}
            raise role_adoption.stopped(DomainError(error['code'], error['message']))
        elif agent in broken:
            done.setdefault('unchanged', []).append(agent)
        else:
            raise DomainError('adoption_failed', f"Updating the pins of {item['name']} was refused: {result.error}")
    if plan_.get('watcher'):
        done['watcher'] = {'action': 'created', 'agent_id': ensure_watcher(runtime, owner_context, role_ref=plan_['watcher']['role'])}
    return done


def adopt(runtime, owner_context, plan_):
    """``apply`` between two builds of every active agent. ``named`` are the agents that could not be built before either."""
    before, main = role_adoption.builds(runtime), role_adoption.main_agent(runtime)
    broken = frozenset(agent for agent, (_, role, error) in before.items()
                       if error is not None and role_adoption.role_problem(runtime, role) is None)
    done = apply(runtime, owner_context, plan_, broken, main)
    if named := role_adoption.judge(runtime, before, main, done.get('unchanged', ())):
        done['named'] = named
    return done


def run(options):
    from qorqut.bootstrap.initialize import owner_context
    from qorqut.composition.assembly import host_assembly, open_database
    from qorqut.composition.extension_tables import recorded
    from qorqut.extensions import installed_selection
    from qorqut.installation import extensions_configuration
    from qorqut.service.changes import ChangeFeed
    from qorqut.service.runtime import build_runtime

    paths = instance_paths_from_arguments(options, required=('app', 'dashboard'))
    config = options.extensions_config
    selection = installed_selection() if config is None else installed_selection(extensions_configuration(config))
    database, runtime = open_database(paths, host_assembly(ChangeFeed(), selection, tables=recorded(paths.database))), None
    try:
        # With the extensions' code, because moving a pin checks every setting of the profile, also one of an extension's operation.
        runtime = build_runtime(options.workspace, paths=paths, database=database, extensions=selection, extension_code=True)
        with runtime.owned_preparation():
            with database.read() as uow:
                owner = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()[0]
            result = {'plan': plan(runtime, options.workspace, paths)}
            if options.command == 'apply':
                result['done'] = adopt(runtime, owner_context(owner), result['plan'])
        return result
    finally:
        if runtime is not None:
            runtime.domains.shared_context.close()
        database.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=['inspect', 'apply'])
    parser.add_argument('--workspace', type=Path, required=True, help='The release folder the service is started with')
    add_instance_arguments(parser)
    parser.add_argument('--extensions-config', type=Path)
    options = parser.parse_args(argv)
    try:
        result = run(options)
        response, status = {'ok': True, **result}, 1 if result['plan']['conflicts'] else 0
    except DomainError as error:
        response, status = {'ok': False, 'error': error.to_dict()}, 1
    sys.stdout.write(json.dumps(response, indent=1, default=str) + '\n')
    return status


if __name__ == '__main__':
    raise SystemExit(main())
