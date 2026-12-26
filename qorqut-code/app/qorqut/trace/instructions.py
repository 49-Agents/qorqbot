from __future__ import annotations

from collections import namedtuple
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cached_property, partial
from hashlib import sha256
import json
from operator import attrgetter, itemgetter
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import Callable, NamedTuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError

# Sizes are in characters; the MCP layer cuts a result at 40,000.
RESULT_LIMIT = 30_000
TEXT_PAGE = 22_000
UNRECOVERABLE_ITEM = 320
MAX_UNRECOVERABLE = 10
MAX_SIMILAR = 5
FIND = object()

NO_HISTORY = "The layer's Git history cannot be read, so the text cannot be shown."
START_POINTER = (
    "The text an agent was actually given when a conversation started is in that conversation's session_start event: trace_read with "
    'kinds ["session_start"] (and the agent, around this time), then trace_open with the event id. That is the most exact source: this '
    "lookup rebuilds the layer's texts and cannot see what the host assembled from them.")
CODE_ONLY = (
    "This text lived only in the release's own code (its bundled defaults) at that time, not in the layer, so it cannot be shown. The "
    'release in force then is under "release"; the source of that release holds the text.')
DESCRIPTION = (
    "Learning Applier and Watcher only. What an agent's instructions said at a past time. time is an ISO date-time (a bare date or "
    "time is read in the owner's time zone; a bare date means 00:00 that day); it must have passed. Without path: the pieces in force "
    'at that time, each with its commit or version, the time it took effect and its size, grouped (shared instructions, the shared '
    'instruction documents, tool-instruction texts, and with agent, a name or id, its role file and brief, role skills and plugin '
    'skills), with the folder and name to pass as path; the release last recorded before that time; and which pieces lived only in the '
    "release's own code then and cannot be shown. With path: the text of that file as it was then, in pages (pass next_cursor as "
    'cursor while it is there), with its commit, the time it took effect and whether it has the hash the change ledger recorded; a '
    'file that was renamed is followed. When a text cannot be recovered the result says why. The text an agent was actually given when '
    "a conversation started is in that conversation's session_start event (trace_read with kinds [\"session_start\"], then trace_open): "
    'that is the most exact source. Changes nothing.')
SCHEMA = {
    'scope': {'const': 'global'},
    'time': {'type': 'string', 'minLength': 1, 'maxLength': 40, 'pattern': r'\S'},
    'agent': {'type': 'string', 'minLength': 1, 'maxLength': 100, 'description': "An agent's name or id. Used without path only."},
    'path': {'type': 'string', 'minLength': 1, 'maxLength': 300, 'pattern': r'\S', 'description':
             'A file as listed without path: a path in the layer, a shared instruction document, or artifact:<role>@<version>/<file>.'},
    'cursor': {'type': 'string', 'pattern': r'^[0-9]{1,9}$'}}

ARTIFACT = re.compile(r'^artifact:([A-Za-z0-9._-]+)@([A-Za-z0-9._+-]+)/(.+)$')

# (label, paths, whether the text was in the release's code before the layer held it). The layer's top folder was packages/ in
# older versions. Only app/qorqut/ counts as built-in texts: the host never read the older copy in app/bazarlyk/.
GROUPS = [(label, re.compile(f'^{paths}$'), in_code) for label, paths, in_code in (
    ("Shared instructions: the host's built-in texts (identity, scope, response style, role work loop, toolkit, inbox, orientation)",
     r'(?:operations|packages)/imported-host-builtins/native/app/qorqut/(?:agentic/assets/[^/]+\.md|agents/skills/[^/]+/SKILL\.md)', True),
    ("Shared instructions: runtime and hook texts (Ordubashy's Core Working Rules and the messages hooks send)",
     r'(?:operations|packages)/runtime-instructions/messages/[^/]+\.md', True),
    ('Shared instructions: user preferences', r'user-preferences/SKILL\.md', False),
    ('Tool-instruction texts (the wording of the tool descriptions)',
     r'(?:operations|packages)/tool-instructions/messages\.json', True))]


class Refusal(Exception):
    """The question cannot be answered as asked; ``code`` becomes the DomainError's."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Unavailable(Refusal):
    """A source cannot be read. A Lookup reports it in ``gaps`` and never raises it."""


def _decode(data):
    return data.decode('utf-8', 'replace')


def _moment(text):
    return datetime.fromisoformat(text.strip().replace('Z', '+00:00').replace(' ', 'T', 1))


def parse_time(text: str, zone, now: float) -> float:
    """Epoch seconds. Without an offset the time is in ``zone``; a bare HH:MM is that time on the day of ``now``."""
    value = text.strip()
    if re.fullmatch(r'\d{1,2}:\d{2}(:\d{2})?', value):
        value = f'{shown(now, zone)[:10]}T{value.zfill(5)}'
    try:
        moment = _moment(value)
    except ValueError:
        raise Refusal('validation_error', f'time {text!r} is not an ISO date or date-time (for example 2026-12-03T12:00Z, 2026-12-03 or '
                                          '2026-12-03T09:00:00-05:00)') from None
    return (moment if moment.tzinfo else moment.replace(tzinfo=zone)).timestamp()


def shown(epoch: float | None, zone) -> str | None:
    if epoch is not None:
        return datetime.fromtimestamp(epoch, zone).isoformat(timespec='seconds')


def _utc(epoch):
    return shown(epoch, timezone.utc).replace('+00:00', 'Z')


def _around(items, t, when):
    """The last item at or before ``t`` and the first one after it, both in the order of ``items``."""
    return next((item for item in reversed(items) if when(item) <= t), None), next((item for item in items if when(item) > t), None)


class Commit(NamedTuple):
    sha: str
    ts: int
    subject: str

    @property
    def short(self) -> str:
        return self.sha[:8]


class Event(NamedTuple):
    """What a commit did to a path: A added, M modified, D deleted, R renamed from ``other``, X renamed to ``other``."""
    commit: Commit
    status: str
    other: str | None = None

    @property
    def holds(self):
        return self.status in 'AMR'


class History(NamedTuple):
    commits: list[Commit]
    events: dict[str, list[Event]]

    def commit_at(self, t):
        return _around(self.commits, t, attrgetter('ts'))[0]

    def around(self, path, t):
        return _around(self.events.get(path, []), t, attrgetter('commit.ts'))

    def first_with(self, pattern):
        return min((event.commit.ts for path, events in self.events.items() if pattern.search(path)
                    for event in events if event.status in 'AR'), default=None)


def unquote(name: str) -> str:
    """Undo the C quoting Git gives a path that holds a control character, a quote or a backslash."""
    if len(name) < 2 or not name[0] == name[-1] == '"':
        return name

    def plain(match):
        code = match[1]
        return bytes([int(code, 8)]) if len(code) == 3 else code.translate(bytes.maketrans(b'abtnvfr', b'\a\b\t\n\v\f\r'))

    return _decode(re.sub(rb'\\([0-7]{3}|[abtnvfr"\\])', plain, name[1:-1].encode()))


class Git:
    """Reads the layer's repository and never writes to it; with ``executable=None`` every read raises Unavailable."""

    def __init__(self, executable: str | None, root, *, timeout: float = 30.0):
        self.executable = executable
        self.root = None if root is None else Path(root)
        self.timeout = timeout
        self._history = None

    def _run(self, *args, data=None):
        if not self.executable:
            raise Unavailable('git_unavailable', "Git is not available on this system, so the layer's history cannot be read")
        if self.root is None or not (self.root / '.git').exists():
            raise Unavailable('layer_unavailable', 'The agentic layer has no Git repository here, so its history cannot be read')
        from qorqut import native_paths
        from qorqut_system import programs
        nothing = os.devnull
        environment = native_paths.environment({
            'PATH': programs.system_path(), 'LC_ALL': 'C', 'GIT_CEILING_DIRECTORIES': str(self.root.resolve().parent),
            **dict.fromkeys(('HOME', 'XDG_CONFIG_HOME', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_GLOBAL'), nothing),
            **dict.fromkeys(('GIT_CONFIG_NOSYSTEM', 'GIT_ATTR_NOSYSTEM', 'GIT_NO_REPLACE_OBJECTS'), '1'),
            **dict.fromkeys(('GIT_OPTIONAL_LOCKS', 'GIT_TERMINAL_PROMPT'), '0')})
        command = [self.executable, '--no-optional-locks', '--no-pager', '-C', str(self.root)]
        for setting in ('core.fsmonitor=false', f'core.hooksPath={nothing}', f'core.attributesFile={nothing}', 'core.quotepath=off',
                        'diff.external='):
            command += '-c', setting
        try:
            done = subprocess.run([*command, *args], input=data, capture_output=True, env=environment, timeout=self.timeout, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            raise Unavailable('git_unavailable', f'Git could not be run: {error}') from None
        if done.returncode:
            raise Unavailable('git_failed', 'Git could not read the layer: ' + _decode(done.stderr)[:200].strip())
        return done.stdout

    def history(self) -> History:
        """Commits by time; the events of a path in Git's order. Read once."""
        if self._history:
            return self._history
        log = self._run('log', '--reverse', '-M', '--name-status', '--no-color', '--format=%x01%H%x00%ct%x00%s')
        commits, events = [], {}

        def add(path, *event):
            events.setdefault(path, []).append(Event(commit, *event))

        for entry in _decode(log).split('\x01')[1:]:
            head, _, changes = entry.partition('\n')
            sha, ts, subject = head.split('\0', 2)
            commit = Commit(sha, int(ts), subject)
            commits.append(commit)
            for change in changes.splitlines():
                status, *paths = change.split('\t')
                match [status[:1], *map(unquote, paths)]:
                    case ['A' | 'M' | 'D' | 'T' as kind, path]:
                        add(path, 'M' if kind == 'T' else kind)
                    case ['R', old, new]:
                        add(new, 'R', old)
                        add(old, 'X', new)
                    case ['C', _, new]:
                        add(new, 'A')
        self._history = History(sorted(commits, key=attrgetter('ts')), events)
        return self._history

    def tree(self, commit: str) -> set[str]:
        return set(_decode(self._run('ls-tree', '-r', '--name-only', '-z', commit)).split('\0')) - {''}

    def read_many(self, specs: list[tuple[str, str]]) -> dict[tuple[str, str], bytes | None]:
        """The file at each (commit, path), in one Git call."""
        if not specs:
            return {}
        raw = self._run('cat-file', '--batch', data=''.join(f'{commit}:{path}\n' for commit, path in specs).encode())
        found, at = dict.fromkeys(specs), 0
        try:
            for spec in specs:
                start, at = at, raw.index(b'\n', at) + 1
                match raw[start:at].split(b' '):
                    case [_, b'blob', size]:
                        start, at = at, at + int(size) + 1
                        found[spec] = raw[start:at - 1]
        except ValueError:
            raise Unavailable('git_failed', 'Git answered in a form that could not be read') from None
        return found


class Row(NamedTuple):
    """One file of one change; ``before`` and ``after`` are SHA-256 digests of its text."""
    sequence: int
    at: float
    kind: str
    trust: str
    reason: str
    path: str
    action: str
    before: str | None
    after: str | None
    commit: str | None


class Ledger:
    """The layer's change ledger. It, not a commit's time, says when a text came into force."""

    def __init__(self, path):
        self.path = None if path is None else Path(path)
        self.rows = {}  # by path, in order of time
        self.by_change = {}  # by sequence
        self.releases = []  # (time, the release id its reason names or None, reason)
        self.count = 0
        self._loaded = False

    def load(self) -> 'Ledger':
        if self._loaded:
            return self
        if not (self.path and self.path.is_file()):
            raise Unavailable('ledger_unavailable', 'The change ledger of the agentic layer is not there')
        try:
            connection = sqlite3.connect(f'file:{quote(str(self.path))}?mode=ro', uri=True, timeout=5)
            try:
                for sequence, at, *rest in connection.execute(
                        'SELECT c.sequence, c.created_at, c.kind, c.trust, c.reason, f.path, f.action, f.before_sha256, f.after_sha256, '
                        'f.commit_id FROM changes c JOIN change_files f USING (change_id) ORDER BY c.sequence, f.ordinal'):
                    row = Row(sequence, _moment(at).timestamp(), *rest)
                    self.rows.setdefault(row.path, []).append(row)
                    self.by_change.setdefault(sequence, []).append(row)
                for at, reason in connection.execute('SELECT created_at, reason FROM changes ORDER BY sequence'):
                    self.count += 1
                    if re.search(r'\bdeployment\b', reason, re.I):
                        named = re.search(r'\bdeployment of ((?:[a-z][a-z0-9.]*-)+[0-9a-f]{7,40})(?![0-9a-z-])', reason, re.I)
                        self.releases.append((_moment(at).timestamp(), named and named[1], reason))
            finally:
                connection.close()
        except (sqlite3.Error, ValueError) as error:
            raise Unavailable('ledger_unavailable', f'The change ledger could not be read: {error}') from None
        for rows in self.rows.values():
            rows.sort(key=attrgetter('at', 'sequence'))
        self._loaded = True
        return self

    def release_around(self, t: float):
        """The last named release at or before ``t``, the first after it, and the deployments since that last one that name none."""
        last, following = _around([release for release in self.releases if release[1]], t, itemgetter(0))
        return last, following, [release for release in self.releases
                                 if not release[1] and release[0] <= t and (not last or release[0] > last[0])]


@dataclass
class Resolution:
    asked: str
    status: str  # found, absent or unrecoverable
    path: str | None = None  # the name the file had then
    commit: Commit | None = None
    ref: str | None = None  # names the version of a text that no commit holds
    text: bytes | None = None
    sha256: str | None = None  # of text, or the ledger's of a text that cannot be recovered
    verified: bool | None = None  # None: the ledger has no digest to check against
    effective_at: float | None = None
    row: Row | None = None
    origin: str | None = None  # the older name to look under when absent
    reason: str = ''
    notes: list = field(default_factory=list)

    def __post_init__(self):
        if self.text is not None:
            self.sha256 = sha256(self.text).hexdigest()

    @property
    def source(self) -> str:
        return self.commit.short if self.commit else self.ref or '-'


# state and upcoming are the ledger's rows around the time, target the digest of the text in force, likely the commits to look in first.
Plan = namedtuple('Plan', 'before after state upcoming target likely')


@dataclass
class Sources:
    git: Git | None = None
    ledger: Ledger | None = None
    role_versions: Callable[[str], list] = lambda role: []  # [{id, version, digest, at}], oldest first
    role_files: Callable[[dict], dict] = lambda ref: {}  # one of role_versions -> {name: bytes}
    documents: Callable[[], list] = lambda: []  # [{path, versions: [{version, at, content, reason}]}]


def _check_cursor(cursor, size, what):
    if cursor >= max(size, 1):
        raise Refusal('validation_error', f'The cursor is beyond the end of this {what}')


class Lookup:
    """Answers one question and caches what it reads: build one per call."""

    def __init__(self, sources: Sources, *, zone, now: float):
        self.sources = sources
        self.zone = zone
        self.now = now
        self.scope_brief = None
        self._shown = partial(shown, zone=zone)
        self._git = sources.git or Git(None, None)
        self._ledger = sources.ledger or Ledger(None)
        self._blobs, self._files, self._failures = {}, {}, {}

    @cached_property
    def _documents(self):
        return [(document['path'], sorted(document['versions'], key=itemgetter('at'))) for document in self.sources.documents()]

    def _guard(self, source, read):
        """None once ``source`` has failed, also for what could be read before."""
        if source not in self._failures:
            try:
                return read()
            except Unavailable as error:
                self._failures[source] = error.message

    def history(self) -> History | None:
        return self._guard('layer', self._git.history)

    def ledger(self) -> Ledger | None:
        return self._guard('ledger', self._ledger.load)

    def gaps(self) -> list:
        return list(self._failures.values())

    def read(self, specs: list) -> None:
        missing = [spec for spec in dict.fromkeys(specs) if spec not in self._blobs]
        if missing and self.history():
            self._blobs |= self._guard('layer', lambda: self._git.read_many(missing)) or {}

    def blob(self, commit: str, path: str) -> bytes | None:
        self.read([(commit, path)])
        return self._blobs.get((commit, path))

    def files(self, ref: dict) -> dict:
        key = ref['id'], ref['version']
        if key not in self._files:
            self._files[key] = self.sources.role_files(ref)
        return self._files[key]

    def plan(self, path: str, t: float) -> Plan:
        history, ledger = self.history(), self.ledger()
        before, after = history.around(path, t) if history else (None, None)
        state, upcoming = _around(ledger.rows.get(path, []) if ledger else [], t, attrgetter('at'))
        if state:
            target = None if state.action == 'delete' else state.after
        else:
            target = upcoming and upcoming.before
        likely = state and state.commit, before and before.holds and before.commit.sha
        return Plan(before, after, state, upcoming, target, list(dict.fromkeys(filter(None, likely))))

    def prefetch(self, paths: list, t: float) -> None:
        self.read([(sha, path) for path in paths for sha in self.plan(path, t).likely])

    def resolve(self, path: str, t: float) -> Resolution:
        """The text of ``path`` at ``t``, followed back through renames."""
        name, seen = path, []
        for _ in range(10):
            found = self._resolve(name, t)
            seen.append(name)
            name = found.origin
            if not name or name in seen:
                break
        found.asked = path
        if found.status == 'found' and found.path != path:
            found.notes.insert(0, f"It had another name then: the text lived at {found.path}; {path} is that file's later name.")
        return found

    def _resolve(self, path, t):
        plan, ledger = self.plan(path, t), self.ledger()
        before, after, state, upcoming, target, _ = plan
        origin = after.other if after and after.status == 'R' else None
        absent = partial(Resolution, path, 'absent', path)
        if state and state.action == 'delete':
            moved = [row.path for row in ledger.by_change[state.sequence]
                     if state.before and row.action == 'create' and row.after == state.before]
            return absent(row=state, effective_at=state.at, reason=(
                f'The file did not exist at that time: the ledger records it deleted at {self._shown(state.at)} (change {state.sequence}: '
                f'{state.reason}).' + (f' The same text was created at {moved[0]} in that change: the file was renamed.' if moved else '')))
        if upcoming and not state and upcoming.before is None:
            return absent(row=upcoming, effective_at=upcoming.at, origin=origin, reason=(
                f'The file did not exist yet: the ledger first records it at {self._shown(upcoming.at)} (change {upcoming.sequence}).'))
        if target is not None:
            return self._recorded(path, t, plan)
        if not self.history():
            return Resolution(path, 'unrecoverable', path, reason=NO_HISTORY)
        if not before:
            if origin:
                return absent(origin=origin, reason=f'The file had another name then ({origin}).')
            return absent(reason=f'The file did not exist yet: the layer first holds it at {self._shown(after.commit.ts)} (commit '
                                 f'{after.commit.short}).' if after else "No file with this path appears in the layer's history.")
        commit = before.commit
        if before.status == 'D':
            return absent(reason=f'The file did not exist at that time: commit {commit.short} deleted it at {self._shown(commit.ts)}.')
        if before.status == 'X':
            return absent(notes=[f'Read {before.other} for its text.'], reason=(
                f'The file did not exist under this name at that time: commit {commit.short} renamed it to {before.other}.'))
        data = self.blob(commit.sha, path)
        if data is None:
            return Resolution(path, 'unrecoverable', path, reason=f'Commit {commit.short} should hold the file but Git has no such text.')
        unchecked = 'The change ledger has no record of this path' if ledger else 'The change ledger could not be read'
        return self._found(path, t, commit, data, commit.ts, notes=[
            unchecked + ', so the text is the last committed one at or before the asked time and is not checked against a recorded hash.'])

    def _recorded(self, path, t, plan):
        before, after, state, upcoming, target, likely = plan
        if history := self.history():
            others = [event.commit.sha for event in reversed(history.events.get(path, [])) if event.holds]
            for shas in likely, others:
                self.read([(sha, path) for sha in shas])
                for sha in shas:
                    data = self.blob(sha, path)
                    if data is None or sha256(data).hexdigest() != target:
                        continue
                    for commit in history.commits:
                        if commit.sha == sha:
                            since = state.at if state else (before.commit if before else commit).ts
                            return self._found(path, t, commit, data, since, row=state, verified=True)
        row, why = state or upcoming, NO_HISTORY
        if self.history():
            why = ('No commit of the layer holds a text with that hash, so it cannot be shown: the layer committed only other states of the '
                   'file.')
            near = [f'{side} {event.commit.short} at {self._shown(event.commit.ts)}'
                    for side, event in (('before', before), ('after', after)) if event and event.holds]
            if near:
                why += f" Commits nearest in time: {'; '.join(near)}. Ask for the text at one of those times to read that state."
        return Resolution(path, 'unrecoverable', path, sha256=target, row=row, reason=(
            f'The change ledger records this file with a text of hash {target[:16]}… from {self._shown(row.at)} (change {row.sequence}: '
            f'{row.reason}). {why}'))

    def _found(self, path, t, commit, data, since, notes=(), **recorded):
        notes = [*notes]
        if commit.ts > t:
            notes.append(f'This text was in force then, but the layer committed it only at {self._shown(commit.ts)} (commit {commit.short}), '
                         'after the asked time.')
        if commit.subject.startswith('Resolve approved instruction update: stage'):
            notes.append("This commit is the first half of a managed update: for a few minutes the file holds the release's text, and the "
                         'next "restore" commit puts the owner\'s own lines back.')
        return Resolution(path, 'found', path, commit, text=data, effective_at=since, notes=notes, **recorded)

    def at(self, t: float, agent: dict | None, path: str | None, cursor: int) -> dict:
        if t > self.now + 60:
            raise Refusal('validation_error', 'time is in the future: instructions can be read for a time that has passed')
        result = {'time': {'utc': _utc(t), 'owner_zone': self._shown(t), 'zone': getattr(self.zone, 'key', str(self.zone))}}
        result = self.text(t, path, cursor, result) if path else self.pieces(t, agent, cursor, result)
        if self._failures:
            result['could_not_read'] = self.gaps()
        result['conversation_start'] = START_POINTER
        return result

    def text(self, t: float, path: str, cursor: int, result: dict) -> dict:
        found, fields = self._outside(path, t) or self._inside(path, t)
        result.update(path=path, status=found.status)
        if found.text is None:
            result.update(why=found.reason, **fields)
            return result
        result.update(fields)
        if b'\0' in found.text:
            result.update(text=None, why=f'The file is binary ({len(found.text)} bytes); its text is not shown.')
            return result
        body = _decode(found.text)
        _check_cursor(cursor, len(body), 'text')
        size = min(TEXT_PAGE, len(body) - cursor)
        while size > 1 and len(json.dumps(body[cursor:cursor + size], ensure_ascii=False)) > TEXT_PAGE:
            size = size * 9 // 10
        end = cursor + size
        result.update(characters=len(body), from_character=cursor, to_character=end, text=body[cursor:end])
        if end < len(body):
            result['next_cursor'] = str(end)
        return result

    def _outside(self, path, t):
        """For a published role file or a shared document: the Resolution and the fields ``text`` shows. None for a path of the layer."""
        def missing(status, reason):
            return Resolution(path, status, path, reason=reason), {}

        if artifact := ARTIFACT.match(path):
            role, version, name = artifact.groups()
            ref = next((ref for ref in self.sources.role_versions(role) if ref['version'] == version), None)
            files = self.files(ref) if ref else {}
            if name not in files:
                return missing('absent', f'No published copy of the role {role} version {version} has the file {name}.' if ref else
                               f'No published artifact of the role {role} has version {version}.')
            copy = Resolution(path, 'found', path, ref=f'published copy {version}', text=files[name], effective_at=ref['at'])
            return copy, {'published_at': self._shown(ref['at']), 'sha256': copy.sha256, 'matches_ledger': None, 'notes': [
                'A published copy of the role: the text an agent received came from the layer, which can differ.']}
        versions = next((versions for name, versions in self._documents if name == path), None)
        if versions is None:
            return None

        def why(version):
            return f' ("{version["reason"]}")' if version.get('reason') else ''

        version, first = _around(versions, t, itemgetter('at'))
        if not version:
            return missing('unrecoverable', f'The history of this document starts at {self._shown(first["at"])}{why(first)}: earlier edits '
                           'were not recorded, so its text before then cannot be shown.' if first else 'This document has no recorded version.')
        number = version['version']
        copy = Resolution(path, 'found', path, ref=f'version {number}', text=version['content'].encode(), effective_at=version['at'])
        return copy, {'version': number, 'in_force_since': self._shown(version['at']), 'matches_ledger': None, 'sha256': copy.sha256,
                      'notes': [f'Version {number} of this shared instruction document{why(version)}.']}

    def _inside(self, path, t):
        found = self.resolve(path, t)
        row, commit, fields = found.row, found.commit, {}
        if commit:
            if re.search('imported-host-builtins/native/app/(?!qorqut/)', found.path):
                found.notes.append('The host read its bundled defaults, not this folder, until it began to read app/qorqut/: '
                                   'this is a copy that no agent was given.')
            fields = {'file': found.path, 'commit': commit.sha, 'commit_subject': commit.subject, 'committed_at': self._shown(commit.ts),
                      'in_force_since': self._shown(found.effective_at), 'sha256': found.sha256, 'matches_ledger': found.verified}
        fields['notes'] = found.notes
        if row:
            fields['change'] = {'sequence': row.sequence, 'at': self._shown(row.at), 'kind': row.kind, 'trust': row.trust,
                                'reason': row.reason, 'action': row.action}
        if found.reason.startswith('No file'):
            fields['similar_paths'] = self._similar(path)
        return found, fields

    def _similar(self, path):
        segments = path.split('/')
        for count in 2, 1:
            ending = '/' + '/'.join(segments[-count:])
            known = sorted(name for name in self.history().events if f'/{name}'.endswith(ending))
            if known and (count == 2 or len(known) <= MAX_SIMILAR):
                return known[:MAX_SIMILAR]
        return []

    def pieces(self, t: float, agent: dict | None, cursor: int, result: dict) -> dict:
        history, ledger = self.history(), self.ledger()
        notes, in_code, lost, listed, of_role = [], [], [], [], []
        if agent is None:
            notes.append('No agent was named: only the pieces every agent shares are listed. Name an agent for its role brief, role skills '
                         'and plugin skills.')
        else:
            result['agent'] = {key: agent.get(key) for key in ('id', 'name', 'role', 'status', 'plugins')}
            notes.append("The role and the plugins are those on the agent's profile now; earlier pins are not kept, but the role file below "
                         'is the one in force at that time.')
        if ledger:
            last, following, since = ledger.release_around(t)
            result['release'] = {
                'last_recorded': self._release(last), 'next_recorded': self._release(following),
                'deployments_without_a_release_id': [self._release(release) for release in since[-3:]],
                'note': 'A release that changed no instruction leaves no record, so the release in force may be newer than the last one '
                        'recorded here.'}
        if history:
            existing = self._existing(t, history, ledger)
            begins = history.commits[0].ts if history.commits else None
            result['layer'] = {'first_commit': self._shown(begins), 'commits': len(history.commits),
                               'ledger_changes': ledger.count if ledger else None}
            if begins is not None and t < begins:
                notes.append(f"The layer's history begins at {self._shown(begins)}: no text of it is kept for an earlier time, only the "
                             'published copies of roles and the shared instruction documents.')
            for label, pattern, was_in_code in GROUPS:
                start = history.first_with(pattern) if was_in_code else None
                if start is not None and start > t:
                    in_code.append({'piece': label, 'first_in_the_layer': _utc(start), 'before_then': CODE_ONLY})
                listed += [(label, path) for path in existing if pattern.search(path)]
            if agent is not None:
                of_role = self._role_pieces(t, agent, existing)
        else:
            notes.append("The layer's history could not be read, so none of its texts are listed.")
        listed += of_role + self._document_pieces(t, lost)
        if agent is not None:
            if self.scope_brief is None:
                notes.append("The scope operating brief is named by the agent's role file, which could not be read for that time, so it is "
                             'not listed.')
            if not of_role:
                listed += self._published_pieces(t, agent, notes)
        outside = {path: self._outside(path, t) for _, path in listed}
        self.prefetch([path for path, found in outside.items() if not found], t)
        rows = [(label, path, outside[path][0] if outside[path] else self.resolve(path, t)) for label, path in dict.fromkeys(listed)]
        lost += [f'{path}: {found.reason}' for _, path, found in rows if found.status == 'unrecoverable']
        if len(lost) > MAX_UNRECOVERABLE:
            lost[MAX_UNRECOVERABLE:] = [f'and {len(lost) - MAX_UNRECOVERABLE} more: ask for each path']
        extras = {'only_in_release_code': in_code, 'not_recoverable': [item[:UNRECOVERABLE_ITEM] for item in lost], 'notes': notes}
        result.update((key, value) for key, value in extras.items() if value)
        # The list gets what the rest of the result leaves, less a reserve for the keys around it.
        room = RESULT_LIMIT - 1500 - len(json.dumps({**result, 'conversation_start': START_POINTER}, ensure_ascii=False))
        result.update(self._page(rows, cursor, t, min(max(room, 2000), 20_000)))
        return result

    def _release(self, release):
        return release and {'id': release[1], 'at': self._shown(release[0]), 'reason': release[2][:160]}

    def _existing(self, t, history, ledger):
        # A change can be committed long after it was made, so the ledger corrects the last commit's tree.
        commit = history.commit_at(t)
        paths = commit and self._guard('layer', lambda: self._git.tree(commit.sha)) or set()
        for path, rows in ledger.rows.items() if ledger else ():
            if state := _around(rows, t, attrgetter('at'))[0]:
                (paths.discard if state.action == 'delete' else paths.add)(path)
        return sorted(paths)

    def _yaml(self, path, t, existing):
        text = self.resolve(path, t).text if path in existing else None
        try:
            import yaml
            loaded = yaml.safe_load(_decode(text or b''))
        except Exception:
            loaded = None
        return loaded if isinstance(loaded, dict) else {}

    def _role_pieces(self, t, agent, existing):
        """The files of the role and of its plugins; empty when the layer holds no role file. Sets ``scope_brief``."""
        role = (agent.get('role') or {}).get('id')
        role_file = next((path for path in existing if role and f'/{path}'.endswith(f'/roles/{role}/role.yaml')), None)
        if not role_file:
            return []

        def under(folder, label, ending=''):
            return [(label, path) for path in existing if path.startswith(folder + '/') and path.endswith(ending)]

        manifest = self._yaml(role_file, t, existing)
        scope_brief, brief = manifest.get('scope_brief'), manifest.get('brief')
        if isinstance(scope_brief, str):
            self.scope_brief = scope_brief
        if brief not in existing:
            brief = role_file.removesuffix('role.yaml') + 'BRIEF.md'
        pieces = [(f'Role {role}: role file and brief', path) for path in (role_file, brief) if path in existing]
        for item in manifest.get('skills') or []:
            skill = item.get('path') if isinstance(item, dict) else None
            if skill in existing:
                pieces += under(skill.rpartition('/')[0], f'Role {role}: skills')
        plugins = agent.get('plugins') or []
        # A -templates folder only seeds new copies; no agent reads it.
        folders = sorted({match[0] for path in existing if plugins
                          and (match := re.match(r'(?:plugins|packages)/[^/]+(?<!-templates)(?=/)', path))})
        self.prefetch([f'{folder}/agentic.yaml' for folder in folders], t)
        owners = {}
        for folder in folders:
            name = folder.partition('/')[2]
            owners[folder] = [name, name.removeprefix('imported-')]
            native = self._yaml(f'{folder}/agentic.yaml', t, existing).get('native')
            if isinstance(native, dict):
                owners[folder] += native.get('owner'), native.get('extension')
        for plugin in plugins:
            for folder in folders:
                if plugin in owners[folder]:
                    pieces += under(folder, f'Plugin {plugin}: skills and guidance', '.md')
        return pieces

    def _document_pieces(self, t, lost):
        pieces = []
        for path, versions in self._documents:
            wanted = [f'{self.scope_brief}.md'] if path.startswith('context/operating/') else ['agent-foundation.md', 'ecosystem.md']
            if path.rpartition('/')[2] not in wanted:
                continue
            if versions and versions[0]['at'] <= t:
                pieces.append(('Shared instruction documents (Universal Foundation, Ecosystem Orientation, Scope Operating Brief)', path))
            else:
                lost.append(f'{path}: ' + (f'its recorded history starts at {self._shown(versions[0]["at"])}; earlier edits were not recorded.'
                                           if versions else 'it has no recorded version.'))
        return pieces

    def _published_pieces(self, t, agent, notes):
        role = (agent.get('role') or {}).get('id')
        if not role:
            notes.append('This agent has no role recorded.')
            return []
        ref, _ = _around(self.sources.role_versions(role), t, itemgetter('at'))
        if not ref:
            notes.append(f'No role file of {role} is in the layer at that time and no published version of it dates from before then.')
            return []
        version = ref['version']
        notes.append(f'The layer did not hold the role then, so a published copy is all that is kept: version {version} of {role} is the '
                     f'newest published by then ({self._shown(ref["at"])}); the version the agent held is not recorded.')
        return [(f'Role {role}: published copy', f'artifact:{role}@{version}/{name}') for name in sorted(self.files(ref))
                if re.search(r'(?:^|/)(?:BRIEF\.md|role\.yaml|skills/[^/]+/SKILL\.md)$', name)]

    def _page(self, rows, cursor, t, budget):
        _check_cursor(cursor, len(rows), 'list')
        lines, size, end, heading, place = [], 0, cursor, None, None
        for label, path, found in rows[cursor:]:
            folder, _, name = path.rpartition('/')
            block = [self._line(name, found, t)]
            if (label, folder) != place:
                block.insert(0, f'{folder}/' if folder else '(top level)')
            if label != heading:
                block.insert(0, f'## {label}')
            size += sum(len(line) + 1 for line in block)
            if lines and size > budget:
                break
            lines += block
            heading, place, end = label, (label, folder), end + 1
        page = {'pieces_total': len(rows), 'from_piece': cursor + 1 if rows else 0, 'to_piece': end,
                'how_to_read': 'Each line is a file name under the folder above it: pass the folder and the name as path to read that text as '
                               'it was at this time. Columns: name, commit (or version), in force since (owner zone), size in characters.',
                'pieces': '\n'.join(lines)}
        if end < len(rows):
            page['next_cursor'] = str(end)
        return page

    def _line(self, name, found, t):
        if found.status == 'unrecoverable':
            return f'{name}   [text not recoverable: see not_recoverable]'
        if found.status == 'absent':
            return f'{name}   [{found.reason}]'
        columns = [name, found.source, self._shown(found.effective_at), str(len(_decode(found.text)))]
        if commit := found.commit:
            if found.verified is None:
                columns.append('[not checked against the ledger]')
            if commit.ts > t:
                columns.append(f'[committed {self._shown(commit.ts)}, after this time]')
            elif commit.ts > found.effective_at + 3600:
                columns.append(f'[committed late: {self._shown(commit.ts)}]')
        return '   '.join(columns)


def _git_program():
    from qorqut import native_paths
    from qorqut_system import programs
    if native_paths.root():
        return native_paths.executable('git')
    return native_paths.shipped('git') or programs.find('git')


def _profile(row):
    try:
        profile = json.loads(row['profile_json'] or '{}')
    except ValueError:
        profile = None
    return profile if isinstance(profile, dict) else {}


def find_agent(connection, reference: str, *, expert_root=None) -> dict:
    """An agent by id, else by display or profile name in any letter case; of several, the only active one."""
    rows = connection.execute("SELECT pr.id, pr.display_name, p.name, p.status, p.profile_json FROM principals pr "
                              "LEFT JOIN agent_profiles p ON p.agent_id=pr.id WHERE pr.kind='agent'").fetchall()
    if expert_root is not None:
        from qorqut.expert_agents.identity import principal_ids
        hidden = principal_ids(expert_root)
        rows = [row for row in rows if row['id'] not in hidden]

    def answers(row):
        profile = _profile(row)
        names = row['display_name'], row['name'], profile.get('display_name'), profile.get('name')
        return reference.casefold() in [str(name).casefold() for name in names if name]

    matches = [row for row in rows if row['id'] == reference] or list(filter(answers, rows))
    if not matches:
        raise Refusal('not_found', f'No agent has the name or id {reference!r}')
    matches = [row for row in matches if row['status'] == 'active'] or [row for row in matches if row['profile_json']] or matches
    if len(matches) > 1:
        choices = ', '.join(f"{row['id']} ({row['status'] or 'no profile'})" for row in matches[:10])
        raise Refusal('validation_error', f'Several agents are named {reference!r}; pass one id: {choices}')
    row = matches[0]
    profile = _profile(row)
    role = profile.get('role')
    return {
        'id': row['id'], 'name': profile.get('display_name') or row['display_name'] or row['name'],
        'role': {'id': role['id'], 'version': role.get('version')} if isinstance(role, dict) and role.get('id') else None,
        'status': row['status'],
        'plugins': [plugin['id'] if isinstance(plugin, dict) else str(plugin) for plugin in profile.get('plugins') or []
                    if not isinstance(plugin, dict) or 'id' in plugin]}


def _shared_documents(connection):
    return [{'path': document['path'], 'versions': [
        {'version': row['version'], 'at': _moment(row['created_at']).timestamp(), 'content': row['content'] or '', 'reason': row['reason']}
        for row in connection.execute('SELECT version, content, created_at, reason FROM qdv_document_versions '
                                      'WHERE namespace=? AND document_id=? ORDER BY version', (document['namespace'], document['id'])).fetchall()]}
        for document in connection.execute("SELECT id, namespace, path FROM documents WHERE kind='shared_instruction'").fetchall()]


class InstructionAt:
    def __init__(self, runtime, reader, *, zone: Callable[[], str], clock: Callable[[], datetime], git=FIND):
        """``reader(app, ctx, uow)`` raises unless the caller may read the Trace; ``git=None`` is a system without Git."""
        self.runtime = runtime
        self.app = runtime.application
        self.reader = reader
        self.zone = zone
        self.clock = clock
        self.git = git

    def register(self):
        self.runtime.registry.register(OperationDescriptor(
            'instruction_at', schema(SCHEMA, ('time',)), description=DESCRIPTION, effect_kind='read', read=self.read,
            exposure=frozenset({'mcp'}), scope_kinds=frozenset({'global'}), global_capability='read_global_context',
            supports_signoff=False, resolve_namespace=lambda ctx, args: 'global'))
        return self

    def read(self, ctx, args, options, uow):
        self.reader(self.app, ctx, uow)
        try:
            zone = ZoneInfo(self.zone())
        except Exception:
            zone = timezone.utc
        now = self.clock().timestamp()
        agent = path = None
        try:
            if args.get('path'):
                path = self.clean(args['path'])
            t = parse_time(args['time'], zone, now)
            if args.get('agent') and not path:
                experts = getattr(getattr(self.runtime, 'paths', None), 'expert_agents', None)
                agent = find_agent(uow.connection, args['agent'], expert_root=experts)
            return Lookup(self.sources(uow.connection), zone=zone, now=now).at(t, agent, path, int(args.get('cursor') or 0))
        except Refusal as refusal:
            raise DomainError(refusal.code, refusal.message) from None

    @staticmethod
    def clean(path: str) -> str:
        cleaned = re.sub(r'^(?:\./)+', '', path.strip().replace('\\', '/'))
        if not cleaned.strip('/') or '..' in cleaned.split('/') or re.search(r'[\0-\x1f]', cleaned):
            raise Refusal('validation_error', 'path is a path inside the layer, a shared instruction document or an artifact')
        return cleaned.lstrip('/')

    def sources(self, connection) -> Sources:
        from qorqut_agentic.store import DB_NAME
        paths = self.runtime.paths
        state = getattr(paths, 'agentic_runtime', None)

        def role_versions(role):
            rows = connection.execute("SELECT version, digest, created_at FROM artifacts WHERE kind='role' AND artifact_id=? "
                                      'ORDER BY created_at, version', (role,))
            return [{'id': role, 'version': row['version'], 'digest': row['digest'], 'at': _moment(row['created_at']).timestamp()} for row in rows]

        def role_files(ref):
            wanted = {key: ref[key] for key in ('id', 'version', 'digest')}
            try:
                return dict(self.runtime.catalog.get('role', wanted, connection=connection).files)
            except Exception:  # a published copy that cannot be opened is listed as one without files
                return {}

        return Sources(Git(_git_program() if self.git is FIND else self.git, getattr(paths, 'agentic_root', None)),
                       Ledger(state / DB_NAME if state else None), role_versions, role_files, lambda: _shared_documents(connection))


def register(experience) -> InstructionAt:
    from qorqut.experience.access import trace_reader
    return InstructionAt(experience.runtime, trace_reader, zone=lambda: experience.runs.zone, clock=experience.clock).register()
