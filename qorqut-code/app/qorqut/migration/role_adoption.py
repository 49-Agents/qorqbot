from dataclasses import dataclass, field
from functools import cached_property
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tempfile

import yaml

from qorqut_operations.contracts import DomainError, Principal
from qorqut_operations.storage.structured import parse_yaml
from qorqut.catalog.packages import files_digest, load_package
from qorqut.migration import role_carry

MAIN_AGENT_UNUSABLE = 'ordubashy_unusable'
_CARRIED = 'carried-from-'


@dataclass(frozen=True)
class StoredRole:
    """One stored version, read from its published bytes because an old one may no longer load as a package. ``listed`` are the
    ``(version, sha256)`` of the shipped versions of the role."""
    version: str
    digest: str
    folder: Path
    manifest: str
    source: str
    listed: frozenset = field(repr=False)

    @cached_property
    def files(self):
        files = {path.relative_to(self.folder).as_posix(): path.read_bytes() for path in sorted(self.folder.rglob('*'))
                 if path.is_file() and not path.is_symlink()}
        if files_digest(files) != self.digest:
            raise DomainError('artifact_conflict', f'The stored bytes of role version {self.version} have changed')
        return files

    @cached_property
    def role(self):
        return parse_yaml(self.files[self.manifest].decode('utf-8'))

    @property
    def carried_for(self):
        """The release that a carried version was made for, None for any other version."""
        release = self.source.removeprefix(_CARRIED)
        return None if release == self.source else release.replace('-', '.')

    @cached_property
    def shipped(self):
        path = self.folder / self.manifest
        return path.is_file() and (self.version, f'sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}') in self.listed


def stored_roles(connection, catalog, role_id):
    """Oldest first."""
    listed = frozenset((row['version'], row['sha256']) for row in role_carry.shipped_roles() if row['id'] == role_id)
    result = []
    for version, digest, stored_path, metadata in connection.execute(
            "SELECT version, digest, stored_path, metadata_json FROM artifacts WHERE kind='role' AND artifact_id=? "
            'ORDER BY created_at, rowid', (role_id,)):
        metadata = json.loads(metadata)
        if not Path(stored_path).resolve().is_relative_to(catalog.root / 'artifacts'):
            raise DomainError('invalid_artifact', 'Published artifact is outside its registered store')
        result.append(StoredRole(version, digest, Path(stored_path), metadata['manifest_path'], str(metadata.get('source_id', '')), listed))
    return result


def origin(stored, current):
    """The shipped version that ``current`` was made from, None when the store does not tell: a carried version names its release,
    and a version of the owner comes from the newest shipped one before the owner's first, unless another was shipped since."""
    if current.carried_for is not None:
        return next((item for item in stored if item.shipped and item.version == current.carried_for), None)
    before = stored[:stored.index(current)]
    carried = max((place for place, item in enumerate(before) if item.carried_for is not None), default=None)
    if carried is not None:
        return None if any(item.shipped for item in before[carried:]) else origin(stored, before[carried])
    own = next((place for place, item in enumerate(before) if not item.shipped), len(before))
    return None if own == 0 or any(item.shipped for item in before[own:]) else before[own - 1]


class _Package:
    """Shown in a printed plan by its size."""

    def __init__(self, package):
        self.package = package

    def __str__(self):
        return f'{len(self.package.files)} files'


def _content(role):
    return {**role, 'version': None, 'external_connections': role.get('external_connections') or []}


class RoleCarry:
    """The role that each agent gets in one run. ``ours`` are the packages of the release by role id, ``carries`` the roles to
    publish."""

    def __init__(self, runtime, connection, ours):
        self.runtime, self.connection, self.ours = runtime, connection, ours
        self.carries, self._stored, self._targets = [], {}, {}

    def stored(self, role_id):
        if role_id not in self._stored:
            self._stored[role_id] = stored_roles(self.connection, self.runtime.catalog, role_id)
        return self._stored[role_id]

    def number_taken(self, role_id):
        """Whether a version of the owner has the number of the release's role."""
        ours = self.ours[role_id]
        return any(item.version == ours.version and item.digest != ours.digest and not item.shipped for item in self.stored(role_id))

    def target(self, reference):
        """``(reference, notes)`` for an agent that holds ``reference``, None when the agent follows the release's numbers."""
        role_id, version, digest = key = reference['id'], reference['version'], reference['digest']
        if role_id not in self.ours or reference == self.ours[role_id].ref:
            return None
        if key not in self._targets:
            held = self.connection.execute("SELECT 1 FROM artifacts WHERE kind='role' AND artifact_id=? AND version=? AND digest=?",
                                           key).fetchone()
            current = next((item for item in self.stored(role_id) if (item.version, item.digest) == (version, digest)), None) if held else None
            follows = current is None or (current.shipped and not self.number_taken(role_id))
            self._targets[key] = None if follows else self._carry(role_id, dict(reference), current)
        return self._targets[key]

    def _carry(self, role_id, reference, current):
        release, stored = self.ours[role_id], self.stored(role_id)
        if current.carried_for == release.version:
            return reference, []
        old = current if current.shipped else origin(stored, current)
        ours = parse_yaml(release.files[release.manifest_path].decode('utf-8'))
        installed = self.runtime.agentic_view.native_skill_ids('role', role_id)
        result = role_carry.carried_role(
            old and old.role, current.role, ours, self.runtime.registry,
            available_skills={skill['path'] for role in (ours, current.role) for skill in role.get('skills', []) if skill['id'] in installed},
            available_connections=tuple(self.runtime.resolver.native_connections or ()))
        role, content = result['role'], _content(result['role'])
        # Any other equal role is still published: it records the release that the owner's next change starts from.
        if old is not None and old.digest == release.digest and content == _content(current.role):
            return reference, []
        notes = self._notes(result, old, current)
        if content == _content(ours) and not self.number_taken(role_id):
            return release.ref, [f"role {role_id} {current.version} -> {release.version}, the release's own role", *notes]

        def carried(version):
            return [f"role {role_id} {current.version} -> {version}, release {release.version} with the owner's changes", *notes]

        def texts(files, manifest):
            return {name: data for name, data in files.items() if name != manifest}
        made = self._package(role, release, current)
        for item in stored:             # an interrupted run may have published this role
            if (item.carried_for == release.version and _content(item.role) == content
                    and texts(item.files, item.manifest) == texts(made.files, made.manifest_path)):
                return {'id': role_id, 'version': item.version, 'digest': item.digest}, carried(item.version)
        taken = {item.version for item in stored} | {item['version'] for item in self.carries if item['id'] == role_id}
        version = role['version']
        while version in taken:
            *first, last = version.split('.')
            version = '.'.join((*first, str(int(last) + 1)))
        if version != role['version']:
            made = self._package({**role, 'version': version}, release, current)
        self.carries.append({'id': role_id, 'version': made.version, 'from': current.version,
                             'source': _CARRIED + release.version.replace('.', '-'), 'package': _Package(made)})
        return made.ref, carried(made.version)

    @staticmethod
    def _notes(result, old, current):
        notes = [] if old else ['the shipped version this role came from is not known, so the stricter rule counts for each tool']
        notes += [f"{words}: {kind} {', '.join(names)}" for words, part in (('kept', 'replaced'), ('could not be kept', 'left_out'))
                  for kind, names in result[part].items() if names]
        if old and any(current.files.get(name, data) != data for name, data in old.files.items() if name != old.manifest):
            notes.append(f"the role's text follows the release; the owner's text stays stored in version {current.version}")
        return notes

    def _package(self, role, release, current):
        """``role`` with the texts of the release; a skill that the release lacks brings the owner's files."""
        files = {release.manifest_path: yaml.safe_dump(role, sort_keys=False, allow_unicode=True).encode('utf-8'),
                 role['brief']: release.files[role['brief']]}
        for skill in role['skills']:
            below = f"{PurePosixPath(skill['path']).parent}/"
            theirs, own = ({name: data for name, data in source.files.items() if name.startswith(below)} for source in (release, current))
            files.update(theirs or own)
        with folder(files) as root:
            return load_package(root, release.manifest_path, 'role', self.runtime.registry)


class folder:
    """A temporary folder that holds ``files`` (relative path -> bytes); entering gives its path."""

    def __init__(self, files):
        self.files = files

    def __enter__(self):
        self._temporary = tempfile.TemporaryDirectory(prefix='qorqbot-role-')
        root = Path(self._temporary.name).resolve()
        for name, data in self.files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(data)
        return root

    def __exit__(self, *_):
        self._temporary.cleanup()


def publish(runtime, carry, invoke):
    """``invoke(operation, arguments)`` publishes one of ``carries``; its source is registered only meanwhile."""
    package, sources, source = carry['package'].package, runtime.publisher.sources, carry['source']
    with folder(package.files) as root:
        sources[source] = ('role', root, package.manifest_path)
        try:
            return invoke('roles_publish', {'source_id': source})
        finally:
            del sources[source]


def _reason(error):
    """Why an agent cannot be built. It may quote the profile; ``_shown_reason`` is for the owner's screen."""
    if not isinstance(error, DomainError):
        return str(error)
    for code, pattern, words in (
            ('missing_artifact', r'(?:Unpublished plugin|Missing pinned plugin:) (.+)@[^@]+', 'its plugin {} is not published any more'),
            ('missing_plugin_handler', r'Granted plugin (\S+) has no .+', 'this release has no code for its plugin {}')):
        if error.code == code and (found := re.fullmatch(pattern, error.message)):
            return words.format(found[1])
    return f'{error.message} ({error.code})'


# Their messages hold no more than ids of roles, plugins and skills.
_ID_CODES = {'missing_artifact', 'artifact_conflict', 'invalid_scope', 'registration_conflict', 'inactive_agent',
             'agentic_role_unavailable', 'agentic_skill_unavailable'}
_ONE_TOOL = (r'(?:Unknown canonical operation: |Operation |Owner-only operation cannot be granted: )[\w.-]+'
             r'(?: does not support deterministic signoff)?')


def _shown_reason(error):
    if not isinstance(error, DomainError) or error.code == 'instructions_out_of_date':
        return 'the installed instructions do not match this release'
    reason = _reason(error)
    if reason != f'{error.message} ({error.code})' or error.code in _ID_CODES or re.fullmatch(_ONE_TOOL, error.message):
        return reason
    if error.code == 'invalid_plugin_config' and (found := re.match(r'([\w.-]+): ', error.message)):
        return f'the settings of its plugin {found[1]} are not valid for this release'
    return f'the check of its profile and instructions failed ({error.code})'


def builds(runtime):
    """``{agent id: (name, role reference, error or None)}`` of building every active agent."""
    with runtime.database.read() as uow:
        agents = [tuple(row) for row in uow.connection.execute(
            "SELECT agent_id, name, profile_json FROM agent_profiles WHERE status='active' ORDER BY name")]
    result = {}
    for agent_id, name, profile in agents:
        problem = None
        try:
            # Without this snapshot the resolver keeps a connection to the instruction state open, and with it the state's WAL,
            # which the next instruction plan refuses.
            with runtime.resolver.require_agentic_view().read_snapshot():
                runtime.resolver.resolve_agent_config(Principal(agent_id, 'agent'), include_preparation=False)
        except DomainError as error:
            problem = DomainError(error.code, error.message)    # a copy: the caught error keeps the whole build alive
        except ValueError as error:
            problem = ValueError(str(error))
        result[agent_id] = name, json.loads(profile)['role'], problem
    return result


def role_problem(runtime, reference):
    """Why the role itself cannot be used, or None."""
    try:
        manifest = runtime.catalog.get('role', reference).manifest
    except DomainError as error:
        return error.message
    installed = runtime.agentic_view.native_skill_ids('role', reference['id'])
    connections = set(manifest.get('external_connections') or ()) - set(runtime.resolver.native_connections or ())
    for what, gone in (('Skills', [skill['id'] for skill in manifest['skills'] if skill['id'] not in installed]),
                       ('External connections', sorted(connections))):
        if gone:
            return f"{what} that are gone: {', '.join(gone)}"
    return None


def main_agent(runtime):
    """The id of the configured Ordubashy, also when his profile cannot be used."""
    with runtime.database.read() as uow:
        return uow.connection.execute("SELECT management_coordinator_id FROM installation WHERE id='service'").fetchone()[0]


def stopped(error):
    """The refusal, to raise, when the main agent would not start. The app shows its message, so the full reason is in the details."""
    refusal = DomainError(MAIN_AGENT_UNUSABLE, 'The update was stopped, because Ordubashy cannot be started with this release: '
                          f"{_shown_reason(error).rstrip('.')}.", details={'reason': _reason(error)})
    refusal.__cause__ = error
    return refusal


def judge(runtime, before, main, unchanged=()):
    """Refuse the step when an agent cannot be built, unless it could not be built ``before`` (from ``builds``) either, for the
    same reason and not because of its role. Such agents are returned as sentences; ``main`` never is one of them."""
    named = []
    for agent_id, (name, role, error) in builds(runtime).items():
        if error is None:
            continue
        if agent_id == main:
            raise stopped(error)
        earlier, problem = before.get(agent_id, (None,) * 3)[2], _reason(error)
        sentence = f'The agent {name} cannot be started with this release: '
        if earlier is None or _reason(earlier) != problem or role_problem(runtime, role) is not None:
            raise DomainError('agent_unusable', sentence + problem)
        named.append(f"{sentence}{problem.rstrip('.')}. " + (
            'Its role was not updated. The next update tries again.' if agent_id in unchanged else 'The update went on.'))
    return named
