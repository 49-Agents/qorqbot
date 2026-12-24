"""``instruction_at``: what an agent's instructions said at a past time (the Trace, ``docs/TRACE.md`` §5).

The app keeps no copy of the text an agent was given. It keeps four things this lookup reads, none of them written to:

* the agentic layer's Git history (``operations/agentic``): every authored text with its commit;
* the change ledger (``operations/.runtime/agentic/state.sqlite3``): when each file really changed, the hash of its text
  before and after, and why. A change can be committed long after it happened, and a commit can hold the end state of
  several changes, so the ledger's hash, not the commit's time, says which text was in force. A text is shown only when a
  commit holds exactly the text the ledger recorded for that time; otherwise the result says it cannot be shown;
* the role artifacts (what ``roles_get`` reads): the role brief and skills as published, for times before the layer;
* the shared instruction documents (``documents`` with their version history): the Universal Foundation, the Scope
  Operating Brief and the Ecosystem Orientation.

The release in force is read from the ledger's reasons. The caller names the layer root and the ledger file, so nothing
here depends on a live path. Git runs read-only: ``--no-optional-locks``, no hooks, no filters, never ``status``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import Callable
from urllib.parse import quote
from zoneinfo import ZoneInfo

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError

RESULT_LIMIT = 30_000          # a result stays under this many characters (the MCP layer cuts at 40,000)
TEXT_PAGE = 22_000             # characters of one text page as the result writes them (JSON escapes counted)
LIST_PAGE = 20_000             # characters of one page of the list of pieces
NEARBY = 5                     # paths offered when the asked path never existed
MAX_UNRECOVERABLE = 10         # pieces named apart as not recoverable, and how long each statement is
UNRECOVERABLE_ITEM = 320
LATE = 3600                    # a commit this many seconds after the ledger's change time is called late

STAGE = 'Resolve approved instruction update: stage'
START_POINTER = ('The text an agent was actually given when a conversation started is in that conversation\'s session_start '
                 'event: trace_read with kinds ["session_start"] (and the agent, around this time), then trace_open with the event '
                 'id. That is the most exact source: this lookup rebuilds the layer\'s texts and cannot see what the host '
                 'assembled from them.')
RELEASE_NOTE = ('A release that changed no instruction leaves no record, so the release in force may be newer than the last one '
                'recorded here.')
CODE_ONLY = ('This text lived only in the release\'s own code (its bundled defaults) at that time, not in the layer, so it cannot be '
             'shown. The release in force then is under "release"; the source of that release holds the text.')
DEPLOYMENT = re.compile(r'\bdeployment\b', re.IGNORECASE)
RELEASE_ID = re.compile(r'\bdeployment of ((?:[A-Za-z][A-Za-z0-9.]*-)+[0-9a-f]{7,40})(?![0-9A-Za-z-])', re.IGNORECASE)
ARTIFACT = re.compile(r'^artifact:([A-Za-z0-9._-]+)@([A-Za-z0-9._+-]+)/(.+)$')

# What feeds an agent's start from the layer, in the layout of today and the older one (``packages/``). The host's built-in
# texts count from the day the host began to read ``app/qorqut/``: the folder ``app/bazarlyk/`` the layer held before
# was a copy nothing read, and the host used its bundled defaults.
_AREA = r'(?:operations|packages)'
GROUPS = (       # label, paths, and whether the text lived in the release's own code before the layer held it
    ('Shared instructions: the host\'s built-in texts (identity, scope, response style, role work loop, toolkit, inbox, orientation)',
     re.compile(rf'^{_AREA}/imported-host-builtins/native/app/qorqut/(?:agentic/assets/[^/]+\.md|agents/skills/[^/]+/SKILL\.md)$'), True),
    ('Shared instructions: runtime and hook texts (Ordubashy\'s Core Working Rules and the messages hooks send)',
     re.compile(rf'^{_AREA}/runtime-instructions/messages/[^/]+\.md$'), True),
    ('Shared instructions: user preferences', re.compile(r'^user-preferences/SKILL\.md$'), False),
    ('Tool-instruction texts (the wording of the tool descriptions)', re.compile(rf'^{_AREA}/tool-instructions/messages\.json$'), True),
)
SHARED_DOCUMENTS = 'Shared instruction documents (Universal Foundation, Ecosystem Orientation, Scope Operating Brief)'
ROLE_FILES = re.compile(r'(?:^|/)(?:BRIEF\.md|role\.yaml|skills/[^/]+/SKILL\.md)$')


class Refusal(Exception):
    """The request cannot be answered as asked; ``code`` is the DomainError code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class Unavailable(Exception):
    """A source cannot be read; the message says which and why."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# ----- times -----------------------------------------------------------------------------------------------------------

def instant(text: str) -> float:
    """A stored instant (``2026-10-28T19:14:57.031534Z`` or ``…+00:00``) as epoch seconds."""
    return datetime.fromisoformat(text.strip().replace('Z', '+00:00')).astimezone(timezone.utc).timestamp()


def parse_time(text: str, zone, now: float) -> float:
    """The asked time as epoch seconds. An ISO date-time with an offset (or ``Z``) is exact; one without is read in the
    owner's zone; a bare date means 00:00 that day and a bare ``HH:MM`` means that time today, both in the owner's zone."""
    value = text.strip()
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            moment = datetime.fromisoformat(value + 'T00:00:00')
        elif re.fullmatch(r'\d{1,2}:\d{2}(?::\d{2})?', value):
            moment = datetime.fromisoformat(f'{datetime.fromtimestamp(now, zone).date().isoformat()}T{value.zfill(5)}')
        else:
            moment = datetime.fromisoformat(value.replace('Z', '+00:00').replace(' ', 'T', 1))
    except ValueError:
        raise Refusal('validation_error', f'time {text!r} is not an ISO date or date-time (for example 2026-12-03T12:00Z, '
                      '2026-12-03 or 2026-12-03T09:00:00-05:00)') from None
    return (moment if moment.tzinfo else moment.replace(tzinfo=zone)).timestamp()


def shown(epoch: float | None, zone) -> str | None:
    """A time as the owner reads it: ISO, in the owner's zone, with the offset."""
    return None if epoch is None else datetime.fromtimestamp(epoch, zone).isoformat(timespec='seconds')


def utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


# ----- the layer's Git history -----------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Commit:
    sha: str
    ts: int
    subject: str

    @property
    def short(self) -> str:
        return self.sha[:8]


@dataclass(frozen=True)
class Event:
    """One commit's effect on one path: ``A`` added, ``M`` modified, ``D`` deleted, ``R`` renamed in (``other`` is the old
    path), ``X`` renamed away (``other`` is the new path)."""
    commit: Commit
    status: str
    other: str | None = None


class History:
    def __init__(self, commits: list[Commit], events: dict[str, list[Event]]):
        self.commits, self.events = commits, events

    def commit_at(self, t: float) -> Commit | None:
        return ([c for c in self.commits if c.ts <= t] or [None])[-1]

    def around(self, path: str, t: float) -> tuple[Event | None, Event | None]:
        """The last event of ``path`` at or before ``t`` and the first one after it."""
        events = self.events.get(path, [])
        return ([e for e in events if e.commit.ts <= t] or [None])[-1], next((e for e in events if e.commit.ts > t), None)

    def first_with(self, pattern: re.Pattern) -> int | None:
        times = [e.commit.ts for path, events in self.events.items() if pattern.search(path) for e in events if e.status in ('A', 'R')]
        return min(times) if times else None


def unquote(name: str) -> str:
    """A path as ``git log --name-status`` writes it: C-quoted only when it holds a control character, quote or backslash."""
    if not (len(name) >= 2 and name[0] == name[-1] == '"'):
        return name
    escapes = {'t': 9, 'n': 10, 'r': 13, '"': 34, '\\': 92, 'a': 7, 'b': 8, 'f': 12, 'v': 11}
    out, body, at = bytearray(), name[1:-1], 0
    while at < len(body):
        octal = re.match(r'\\([0-7]{3})', body[at:])
        if octal:
            out.append(int(octal.group(1), 8))
            at += 4
        elif body[at] == '\\' and at + 1 < len(body) and body[at + 1] in escapes:
            out.append(escapes[body[at + 1]])
            at += 2
        else:
            out.extend(body[at].encode('utf-8'))
            at += 1
    return out.decode('utf-8', 'replace')


class Git:
    """Read-only access to the layer's Git repository through one explicit executable. ``executable=None`` is a system
    without Git: every read says so."""

    def __init__(self, executable: str | None, root, *, timeout: float = 30.0):
        self.executable, self.root, self.timeout = executable, Path(root) if root is not None else None, timeout
        self._history: History | None = None

    def _run(self, *args: str, data: bytes | None = None) -> bytes:
        if not self.executable:
            raise Unavailable('git_unavailable', 'Git is not available on this system, so the layer\'s history cannot be read')
        if self.root is None or not (self.root / '.git').exists():
            raise Unavailable('layer_unavailable', 'The agentic layer has no Git repository here, so its history cannot be read')
        from qorqut import native_paths
        from qorqut_system import programs
        environment = native_paths.environment({
            'PATH': programs.system_path(), 'HOME': os.devnull, 'XDG_CONFIG_HOME': os.devnull, 'LC_ALL': 'C',
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_SYSTEM': os.devnull, 'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_ATTR_NOSYSTEM': '1', 'GIT_OPTIONAL_LOCKS': '0', 'GIT_TERMINAL_PROMPT': '0', 'GIT_NO_REPLACE_OBJECTS': '1',
            'GIT_CEILING_DIRECTORIES': str(self.root.resolve().parent)})
        command = [self.executable, '--no-optional-locks', '--no-pager', '-C', str(self.root), '-c', 'core.fsmonitor=false',
                   '-c', f'core.hooksPath={os.devnull}', '-c', f'core.attributesFile={os.devnull}', '-c', 'core.quotepath=off',
                   '-c', 'diff.external=', *args]
        try:
            done = subprocess.run(command, input=data, capture_output=True, env=environment, timeout=self.timeout, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            raise Unavailable('git_unavailable', f'Git could not be run: {error}') from None
        if done.returncode != 0:
            raise Unavailable('git_failed', 'Git could not read the layer: ' + done.stderr.decode('utf-8', 'replace')[:200].strip())
        return done.stdout

    def history(self) -> History:
        """Every commit with the paths it touched, oldest first (one ``git log``, read once)."""
        if self._history is None:
            text = self._run('log', '--reverse', '-M', '--name-status', '--no-color',
                             '--format=%x01%H%x00%ct%x00%s').decode('utf-8', 'replace')
            commits, events = [], {}
            for block in text.split('\x01')[1:]:
                head, _, body = block.partition('\n')
                sha, ts, subject = head.split('\x00', 2)
                commit = Commit(sha, int(ts), subject)
                commits.append(commit)
                for line in body.splitlines():
                    parts = line.split('\t')
                    kind = parts[0][:1]
                    if kind in ('A', 'M', 'D', 'T') and len(parts) == 2:
                        events.setdefault(unquote(parts[1]), []).append(Event(commit, 'M' if kind == 'T' else kind))
                    elif kind == 'R' and len(parts) == 3:
                        old, new = unquote(parts[1]), unquote(parts[2])
                        events.setdefault(new, []).append(Event(commit, 'R', old))
                        events.setdefault(old, []).append(Event(commit, 'X', new))
                    elif kind == 'C' and len(parts) == 3:
                        events.setdefault(unquote(parts[2]), []).append(Event(commit, 'A'))
            commits.sort(key=lambda commit: commit.ts)        # stable: commits made in one second keep Git's order
            self._history = History(commits, events)
        return self._history

    def tree(self, commit: str) -> set[str]:
        """Every file of ``commit``."""
        return {path.decode('utf-8', 'replace') for path in self._run('ls-tree', '-r', '--name-only', '-z', commit).split(b'\0') if path}

    def read_many(self, specs: list[tuple[str, str]]) -> dict[tuple[str, str], bytes | None]:
        """The bytes of each ``(commit, path)`` in one Git call, or ``None`` where the commit has no such file."""
        if not specs:
            return {}
        raw, found, at = self._run('cat-file', '--batch', data=''.join(f'{c}:{p}\n' for c, p in specs).encode('utf-8')), {}, 0
        try:
            for spec in specs:
                end = raw.index(b'\n', at)
                header = raw[at:end].split(b' ')
                at = end + 1
                if len(header) == 3 and header[1] == b'blob':
                    found[spec] = raw[at:at + int(header[2])]
                    at += int(header[2]) + 1
                else:
                    found[spec] = None
        except ValueError:
            raise Unavailable('git_failed', 'Git answered in a form that could not be read') from None
        return found


# ----- the change ledger -----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Row:
    """One file of one ledger change."""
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
    """The agentic module's change ledger, read once into memory through a read-only connection."""

    def __init__(self, path):
        self.path = None if path is None else Path(path)
        self._loaded = False
        self.rows: dict[str, list[Row]] = {}
        self.by_change: dict[int, list[Row]] = {}
        self.releases: list[tuple[float, str | None, str]] = []      # (time, release id if the reason names one, reason)
        self.count = 0

    def load(self) -> 'Ledger':
        if self._loaded:
            return self
        if self.path is None or not self.path.is_file():
            raise Unavailable('ledger_unavailable', 'The change ledger of the agentic layer is not there')
        try:
            connection = sqlite3.connect(f'file:{quote(str(self.path))}?mode=ro', uri=True, timeout=5)
            try:
                connection.row_factory = sqlite3.Row
                for row in connection.execute(
                        'SELECT c.sequence, c.created_at, c.kind, c.trust, c.reason, f.path, f.action, f.before_sha256, '
                        'f.after_sha256, f.commit_id FROM change_files f JOIN changes c ON c.change_id=f.change_id '
                        'ORDER BY c.sequence, f.ordinal'):
                    made = Row(row['sequence'], instant(row['created_at']), row['kind'], row['trust'], row['reason'], row['path'],
                               row['action'], row['before_sha256'], row['after_sha256'], row['commit_id'])
                    self.rows.setdefault(made.path, []).append(made)
                    self.by_change.setdefault(made.sequence, []).append(made)
                for row in connection.execute('SELECT created_at, reason FROM changes ORDER BY sequence'):
                    self.count += 1
                    if DEPLOYMENT.search(row['reason']):
                        found = RELEASE_ID.search(row['reason'])
                        self.releases.append((instant(row['created_at']), found.group(1) if found else None, row['reason']))
            finally:
                connection.close()
        except (sqlite3.Error, ValueError) as error:
            raise Unavailable('ledger_unavailable', f'The change ledger could not be read: {error}') from None
        for rows in self.rows.values():
            rows.sort(key=lambda made: (made.at, made.sequence))
        self._loaded = True
        return self

    def release_around(self, t: float):
        """``(last, next, since)``: the last release named in a reason at or before ``t``, the first one after it (each ``(time,
        release id, reason)``), and the deployments up to ``t`` whose reasons name no release (older ones do not), newer than
        that last release."""
        named = [item for item in self.releases if item[1]]
        last = ([item for item in named if item[0] <= t] or [None])[-1]
        since = [item for item in self.releases if not item[1] and item[0] <= t and (last is None or item[0] > last[0])]
        return last, next((item for item in named if item[0] > t), None), since


# ----- what is found for one path --------------------------------------------------------------------------------------

@dataclass
class Resolution:
    asked: str
    status: str                                  # found | absent | unrecoverable
    path: str | None = None                      # where the text lived then (differs from ``asked`` after a rename)
    commit: Commit | None = None
    ref: str | None = None                       # where a text outside the layer comes from ("version 1", "published copy 1.2.0")
    text: bytes | None = None
    sha256: str | None = None
    verified: bool | None = None                 # the text has the hash the ledger recorded; None: the ledger has none to check
    effective_at: float | None = None
    row: Row | None = None
    origin: str | None = None                    # absent under this name because it was named so (``origin``) then
    reason: str = ''
    notes: list = field(default_factory=list)

    @property
    def source(self) -> str:
        return self.commit.short if self.commit else (self.ref or '-')


@dataclass
class Plan:
    """What the history and the ledger say about one path at one time, before any text is read."""
    path: str
    before: Event | None
    after: Event | None
    done: list                                   # ledger rows at or before the time, oldest first
    later: list                                  # ledger rows after it
    state: Row | None
    target: str | None                           # the hash the ledger says the text had

    def first_commits(self) -> list:
        """The commits most likely to hold the text: the ledger's own, then the last one touching the path."""
        found = ([self.state.commit] if self.state and self.state.commit else []) \
            + ([self.before.commit.sha] if self.before and self.before.status in ('A', 'M', 'R') else [])
        return list(dict.fromkeys(found))


@dataclass
class Sources:
    """What a lookup reads. Anything may be ``None`` or empty: the result then says what it could not read."""
    git: Git | None = None
    ledger: Ledger | None = None
    role_versions: Callable[[str], list] = lambda role: []        # role id -> [{id, version, digest, at}] oldest first
    role_files: Callable[[dict], dict] = lambda ref: {}           # one of those -> {file name: bytes}
    documents: Callable[[], list] = lambda: []                    # shared instruction documents: {path, versions: [{version, at, content, reason}]}


class Lookup:
    """One question: what did these instructions say at time ``t``? Build one per call; it caches what it reads."""

    def __init__(self, sources: Sources, *, zone, now: float):
        self.sources, self.zone, self.now = sources, zone, now
        self._blobs: dict[tuple[str, str], bytes | None] = {}
        self._failures: dict[str, Unavailable] = {}
        self._files: dict[str, dict] = {}
        self.scope_brief: str | None = None

    # ----- sources, each read once; a failure is kept to be said, never raised -----------------------------------------------

    def history(self) -> History | None:
        return self._guard('layer', lambda: self._git().history())

    def ledger(self) -> Ledger | None:
        return self._guard('ledger', lambda: self._ledger().load())

    def _git(self) -> Git:
        if self.sources.git is None:
            raise Unavailable('git_unavailable', 'Git is not available on this system, so the layer\'s history cannot be read')
        return self.sources.git

    def _ledger(self) -> Ledger:
        if self.sources.ledger is None:
            raise Unavailable('ledger_unavailable', 'The change ledger of the agentic layer is not there')
        return self.sources.ledger

    def _guard(self, key: str, read):
        if key in self._failures:
            return None
        try:
            return read()
        except Unavailable as error:
            self._failures[key] = error
            return None

    def gaps(self) -> list:
        return [error.message for error in self._failures.values()]

    def read(self, specs: list) -> None:
        """Load the blobs of ``specs`` that are not loaded yet, in one Git call."""
        wanted = [spec for spec in dict.fromkeys(specs) if spec not in self._blobs]
        if wanted and self.history() is not None:
            found = self._guard('layer', lambda: self._git().read_many(wanted))
            self._blobs.update(found or {})

    def blob(self, commit: str, path: str) -> bytes | None:
        self.read([(commit, path)])
        return self._blobs.get((commit, path))

    def files(self, ref: dict) -> dict:
        key = f'{ref["id"]}@{ref["version"]}'
        if key not in self._files:
            self._files[key] = self.sources.role_files(ref)
        return self._files[key]

    # ----- one path at one time ----------------------------------------------------------------------------------------------

    def plan(self, path: str, t: float) -> Plan:
        history, ledger = self.history(), self.ledger()
        before, after = history.around(path, t) if history else (None, None)
        rows = ledger.rows.get(path, []) if ledger else []
        done, later = [row for row in rows if row.at <= t], [row for row in rows if row.at > t]
        state = done[-1] if done else None
        # The text in force is the one the last change at or before ``t`` left, or the one the next change started from.
        target = state.after if state and state.action != 'delete' else (later[0].before if not done and later else None)
        return Plan(path, before, after, done, later, state, target)

    def prefetch(self, paths: list, t: float) -> None:
        """Read the likeliest blob of each path in one Git call, so that listing many pieces costs one call."""
        self.read([(sha, p) for p in paths for sha in self.plan(p, t).first_commits()])

    def resolve(self, path: str, t: float) -> Resolution:
        """The text of ``path`` at ``t``. A path that was named otherwise then is followed back to its old name."""
        current, followed = path, []
        while True:
            found = self._resolve(path, current, t)
            if found.status != 'absent' or not found.origin or found.origin in followed or len(followed) > 8:
                break
            followed.append(current)
            current = found.origin
        if found.status == 'found' and found.path != path:
            found.notes.insert(0, f'It had another name then: the text lived at {found.path}; {path} is that file\'s later name.')
        return found

    def _resolve(self, asked: str, path: str, t: float) -> Resolution:
        plan, ledger, history = self.plan(path, t), self.ledger(), self.history()
        out = Resolution(asked, 'absent', path)
        state = plan.state
        if state is not None and state.action == 'delete':
            out.row, out.effective_at = state, state.at
            out.reason = (f'The file did not exist at that time: the ledger records it deleted at {shown(state.at, self.zone)} '
                          f'(change {state.sequence}: {state.reason}).')
            moved = [row.path for row in ledger.by_change.get(state.sequence, []) if row.action == 'create' and row.after == state.before]
            if moved and state.before:
                out.reason += f' The same text was created at {moved[0]} in that change: the file was renamed.'
            return out
        if state is None and plan.later and plan.later[0].before is None:
            first = plan.later[0]
            out.row, out.effective_at = first, first.at
            out.reason = f'The file did not exist yet: the ledger first records it at {shown(first.at, self.zone)} (change {first.sequence}).'
            out.origin = plan.after.other if plan.after is not None and plan.after.status == 'R' else None
            return out
        if plan.target is None:
            return self._from_history(out, plan)
        if history is None:
            return self._unrecoverable(out, plan)
        every = [e.commit.sha for e in reversed(history.events.get(path, [])) if e.status in ('A', 'M', 'R')]
        for group in (plan.first_commits(), [sha for sha in every if sha not in plan.first_commits()]):
            self.read([(sha, path) for sha in group])
            for sha in group:
                data = self._blobs.get((sha, path))
                if data is not None and sha256(data).hexdigest() == plan.target:
                    commit = next(c for c in history.commits if c.sha == sha)
                    out.row = state
                    return self._found(out, commit, data, True, state.at if state else (plan.before.commit.ts if plan.before else commit.ts), t)
        return self._unrecoverable(out, plan)

    def _unrecoverable(self, out: Resolution, plan: Plan) -> Resolution:
        row = plan.state or plan.later[0]
        out.status, out.row, out.sha256 = 'unrecoverable', row, plan.target
        out.reason = (f'The change ledger records this file with a text of hash {plan.target[:16]}… from {shown(row.at, self.zone)} '
                      f'(change {row.sequence}: {row.reason}). ')
        if self.history() is None:
            out.reason += 'The layer\'s Git history cannot be read, so the text cannot be shown.'
            return out
        out.reason += 'No commit of the layer holds a text with that hash, so it cannot be shown: the layer committed only other states of the file.'
        near = [f'{label} {event.commit.short} at {shown(event.commit.ts, self.zone)}'
                for label, event in (('before', plan.before), ('after', plan.after)) if event is not None and event.status in ('A', 'M', 'R')]
        if near:
            out.reason += ' Commits nearest in time: ' + '; '.join(near) + '. Ask for the text at one of those times to read that state.'
        return out

    def _from_history(self, out: Resolution, plan: Plan) -> Resolution:
        """The ledger has no record of the path: the last commit at or before the time decides, and the text is not checked."""
        if self.history() is None:
            out.status, out.reason = 'unrecoverable', 'The layer\'s Git history cannot be read, so the text cannot be shown.'
            return out
        before, after = plan.before, plan.after
        if before is None:
            if after is not None and after.status == 'R':
                out.origin, out.reason = after.other, f'The file had another name then ({after.other}).'
            elif after is not None:
                out.reason = (f'The file did not exist yet: the layer first holds it at {shown(after.commit.ts, self.zone)} '
                              f'(commit {after.commit.short}).')
            else:
                out.reason = 'No file with this path appears in the layer\'s history.'
            return out
        if before.status == 'D':
            out.reason = f'The file did not exist at that time: commit {before.commit.short} deleted it at {shown(before.commit.ts, self.zone)}.'
        elif before.status == 'X':
            out.reason = f'The file did not exist under this name at that time: commit {before.commit.short} renamed it to {before.other}.'
            out.notes.append(f'Read {before.other} for its text.')
        else:
            data = self.blob(before.commit.sha, plan.path)
            if data is None:
                out.status, out.reason = 'unrecoverable', f'Commit {before.commit.short} should hold the file but Git has no such text.'
                return out
            out.notes.append(('The change ledger has no record of this path' if self.ledger() is not None else
                              'The change ledger could not be read') + ', so the text is the last committed one at or before the asked '
                             'time and is not checked against a recorded hash.')
            return self._found(out, before.commit, data, None, before.commit.ts, None)
        return out

    def _found(self, out: Resolution, commit: Commit, data: bytes, verified: bool | None, since: float, t: float | None) -> Resolution:
        out.status, out.commit, out.text, out.verified = 'found', commit, data, verified
        out.sha256, out.effective_at = sha256(data).hexdigest(), since
        if t is not None and commit.ts > t:
            out.notes.append(f'This text was in force then, but the layer committed it only at {shown(commit.ts, self.zone)} '
                             f'(commit {commit.short}), after the asked time.')
        if commit.subject.startswith(STAGE):
            out.notes.append('This commit is the first half of a managed update: for a few minutes the file holds the release\'s text, '
                             'and the next "restore" commit puts the owner\'s own lines back.')
        return out

    # ----- the answer --------------------------------------------------------------------------------------------------------

    def at(self, t: float, agent: dict | None, path: str | None, cursor: int) -> dict:
        if t > self.now + 60:
            raise Refusal('validation_error', 'time is in the future: instructions can be read for a time that has passed')
        result = {'time': {'utc': utc(t), 'owner_zone': shown(t, self.zone), 'zone': getattr(self.zone, 'key', str(self.zone))}}
        out = self.text(t, path, cursor, result) if path else self.pieces(t, agent, cursor, result)
        if self.gaps():
            out['could_not_read'] = self.gaps()
        out['conversation_start'] = START_POINTER
        return out

    # ----- with a path: one text ---------------------------------------------------------------------------------------------

    def text(self, t: float, path: str, cursor: int, result: dict) -> dict:
        result['path'] = path
        artifact = ARTIFACT.match(path)
        if artifact:
            return self._artifact_text(artifact, cursor, result)
        for document in self.sources.documents():
            if document['path'] == path:
                return self._document_text(t, document, cursor, result)
        found = self.resolve(path, t)
        result['status'] = found.status
        if found.status != 'found':
            result['why'] = found.reason or 'The text cannot be recovered.'
            result['notes'] = found.notes
            if found.row is not None:
                result['change'] = self._change(found.row)
            if found.status == 'absent' and self.history() is not None and not found.reason.startswith(('The file did not', 'The file had')):
                result['similar_paths'] = self._similar(path)
            return result
        if re.search(r'imported-host-builtins/native/app/(?!qorqut/)', found.path or ''):
            found.notes.append('The host read its bundled defaults, not this folder, until it began to read app/qorqut/: '
                               'this is a copy that no agent was given.')
        result.update(file=found.path, commit=found.commit.sha, commit_subject=found.commit.subject,
                      committed_at=shown(found.commit.ts, self.zone), in_force_since=shown(found.effective_at, self.zone),
                      sha256=found.sha256, matches_ledger=found.verified, notes=found.notes)
        if found.row is not None:
            result['change'] = self._change(found.row)
        return self._paged(result, found.text, cursor)

    def _change(self, row: Row) -> dict:
        return {'sequence': row.sequence, 'at': shown(row.at, self.zone), 'kind': row.kind, 'trust': row.trust, 'reason': row.reason,
                'action': row.action}

    def _similar(self, path: str) -> list:
        """Paths of the history that end like the asked one: the last two segments, else the file name when few files share it."""
        known = self.history().events
        for count in (2, 1):
            tail = '/'.join(path.split('/')[-count:])
            found = sorted(p for p in known if p == tail or p.endswith('/' + tail))
            if found and (count == 2 or len(found) <= NEARBY):
                return found[:NEARBY]
        return []

    def _paged(self, result: dict, data: bytes, cursor: int) -> dict:
        if b'\0' in data:
            result.update(text=None, why=f'The file is binary ({len(data)} bytes); its text is not shown.')
            return result
        body = data.decode('utf-8', 'replace')
        if cursor > len(body) or (cursor == len(body) and body):
            raise Refusal('validation_error', 'The cursor is beyond the end of this text')
        end = min(len(body), cursor + TEXT_PAGE)
        while end > cursor + 1 and len(json.dumps(body[cursor:end], ensure_ascii=False)) > TEXT_PAGE:
            end = cursor + max(1, (end - cursor) * 9 // 10)
        result.update(characters=len(body), from_character=cursor, to_character=end, text=body[cursor:end])
        if end < len(body):
            result['next_cursor'] = str(end)
        return result

    def _artifact_text(self, match, cursor: int, result: dict) -> dict:
        role, version, name = match.groups()
        refs = [ref for ref in self.sources.role_versions(role) if ref['version'] == version]
        files = self.files(refs[0]) if refs else {}
        if name not in files:
            result.update(status='absent', why=f'No published copy of the role {role} version {version} has the file {name}.'
                          if refs else f'No published artifact of the role {role} has version {version}.')
            return result
        result.update(status='found', published_at=shown(refs[0]['at'], self.zone), sha256=sha256(files[name]).hexdigest(),
                      matches_ledger=None,
                      notes=['A published copy of the role: the text an agent received came from the layer, which can differ.'])
        return self._paged(result, files[name], cursor)

    def _document_text(self, t: float, document: dict, cursor: int, result: dict) -> dict:
        versions = sorted(document['versions'], key=lambda item: item['at'])
        done = [item for item in versions if item['at'] <= t]
        if not done:
            first = versions[0] if versions else None
            result.update(status='unrecoverable', why=(
                f'The history of this document starts at {shown(first["at"], self.zone)}'
                + (f' ("{first["reason"]}")' if first.get('reason') else '')
                + ': earlier edits were not recorded, so its text before then cannot be shown.') if first
                else 'This document has no recorded version.')
            return result
        version = done[-1]
        result.update(status='found', version=version['version'], in_force_since=shown(version['at'], self.zone), matches_ledger=None,
                      sha256=sha256(version['content'].encode('utf-8')).hexdigest(),
                      notes=[f'Version {version["version"]} of this shared instruction document'
                             + (f' ("{version["reason"]}")' if version.get('reason') else '') + '.'])
        return self._paged(result, version['content'].encode('utf-8'), cursor)

    # ----- without a path: the pieces in force -------------------------------------------------------------------------------

    def pieces(self, t: float, agent: dict | None, cursor: int, result: dict) -> dict:
        history, ledger = self.history(), self.ledger()
        notes, only_in_code, unrecoverable = [], [], []
        if agent is not None:
            result['agent'] = {key: agent.get(key) for key in ('id', 'name', 'role', 'status', 'plugins')}
            notes.append('The role and the plugins are those on the agent\'s profile now; earlier pins are not kept, but the role '
                         'file below is the one in force at that time.')
        else:
            notes.append('No agent was named: only the pieces every agent shares are listed. Name an agent for its role brief, role '
                         'skills and plugin skills.')
        if ledger is not None:
            last, nxt, since = ledger.release_around(t)
            result['release'] = {'last_recorded': last and self._release(last), 'next_recorded': nxt and self._release(nxt),
                                 'deployments_without_a_release_id': [self._release(item) for item in since[-3:]], 'note': RELEASE_NOTE}
        pieces = []
        if history is not None:
            existing = self._existing(t, history, ledger)
            result['layer'] = {'first_commit': shown(history.commits[0].ts, self.zone) if history.commits else None,
                               'commits': len(history.commits), 'ledger_changes': ledger.count if ledger else None}
            if history.commits and t < history.commits[0].ts:
                notes.append(f'The layer\'s history begins at {shown(history.commits[0].ts, self.zone)}: no text of it is kept for an earlier '
                             'time, only the published copies of roles and the shared instruction documents.')
            for label, pattern, in_code in GROUPS:
                start = history.first_with(pattern)
                if in_code and start is not None and start > t:
                    only_in_code.append({'piece': label, 'first_in_the_layer': utc(start), 'before_then': CODE_ONLY})
                pieces += [(label, path) for path in sorted(p for p in existing if pattern.search(p))]
            if agent is not None:
                pieces += self._agent_pieces(t, agent, existing)
        else:
            notes.append('The layer\'s history could not be read, so none of its texts are listed.')
        pieces += self._document_pieces(t, unrecoverable)
        if agent is not None and self.scope_brief is None:
            notes.append('The scope operating brief is named by the agent\'s role file, which could not be read for that time, so it is not listed.')
        if agent is not None and not any(label.startswith('Role') for label, _ in pieces):
            pieces += self._artifact_pieces(t, agent, notes)
        pieces = list(dict.fromkeys(pieces))
        self.prefetch([path for _, path in pieces if not self._outside(path)], t)
        rows = [(label, path, self._piece(path, t)) for label, path in pieces]
        unrecoverable += [f'{path}: {found.reason}' for _, path, found in rows if found.status == 'unrecoverable']
        if len(unrecoverable) > MAX_UNRECOVERABLE:
            unrecoverable = unrecoverable[:MAX_UNRECOVERABLE] + [f'and {len(unrecoverable) - MAX_UNRECOVERABLE} more: ask for each path']
        for key, value in (('only_in_release_code', only_in_code), ('not_recoverable', [item[:UNRECOVERABLE_ITEM] for item in unrecoverable]),
                           ('notes', notes)):
            if value:
                result[key] = value
        # The list takes what the rest of the result leaves under the limit.
        room = RESULT_LIMIT - len(json.dumps({**result, 'conversation_start': START_POINTER}, ensure_ascii=False)) - 1500
        result.update(self._render(rows, cursor, t, min(LIST_PAGE, max(room, 2000))))
        return result

    def _release(self, item: tuple) -> dict:
        return {'id': item[1], 'at': shown(item[0], self.zone), 'reason': item[2][:160]}

    def _existing(self, t: float, history: History, ledger: Ledger | None) -> set:
        """The layer's files at ``t``: the tree of the last commit at or before it, corrected by what the ledger knows of when a
        file was created or deleted."""
        commit = history.commit_at(t)
        existing = (self._guard('layer', lambda: self._git().tree(commit.sha)) or set()) if commit else set()
        for path, rows in (ledger.rows.items() if ledger else ()):
            done = [row for row in rows if row.at <= t]
            if done:
                (existing.discard if done[-1].action == 'delete' else existing.add)(path)
        return existing

    def _outside(self, path: str) -> bool:
        return bool(ARTIFACT.match(path)) or any(document['path'] == path for document in self.sources.documents())

    def _piece(self, path: str, t: float) -> Resolution:
        artifact = ARTIFACT.match(path)
        if artifact:
            role, version, name = artifact.groups()
            ref = next(ref for ref in self.sources.role_versions(role) if ref['version'] == version)
            data = self.files(ref)[name]
            return Resolution(path, 'found', path, ref=f'published copy {version}', text=data, sha256=sha256(data).hexdigest(),
                              effective_at=ref['at'])
        for document in self.sources.documents():
            if document['path'] == path:
                version = [v for v in sorted(document['versions'], key=lambda item: item['at']) if v['at'] <= t][-1]
                data = version['content'].encode('utf-8')
                return Resolution(path, 'found', path, ref=f'version {version["version"]}', text=data, sha256=sha256(data).hexdigest(),
                                  effective_at=version['at'])
        return self.resolve(path, t)

    def _agent_pieces(self, t: float, agent: dict, existing: set) -> list:
        role = (agent.get('role') or {}).get('id')
        if not role:
            return []
        pattern = re.compile(rf'(?:^|/)roles/{re.escape(role)}/role\.yaml$')
        files = sorted(p for p in existing if pattern.search(p))
        if not files:
            return []
        role_file = files[0]
        manifest = self._yaml(self.resolve(role_file, t).text)
        self.scope_brief = manifest.get('scope_brief') if isinstance(manifest.get('scope_brief'), str) else None
        brief = manifest['brief'] if isinstance(manifest.get('brief'), str) and manifest['brief'] in existing \
            else role_file.rsplit('/', 1)[0] + '/BRIEF.md'
        pieces = [(f'Role {role}: role file and brief', role_file)] + ([(f'Role {role}: role file and brief', brief)] if brief in existing else [])
        for item in manifest.get('skills') or []:
            skill = item.get('path') if isinstance(item, dict) else None
            if isinstance(skill, str) and skill in existing:
                folder = skill.rsplit('/', 1)[0] + '/'
                pieces += [(f'Role {role}: skills', p) for p in sorted(existing) if p.startswith(folder)]
        for plugin in agent.get('plugins') or []:
            pieces += [(f'Plugin {plugin}: skills and guidance', p) for p in self._plugin_files(plugin, existing, t)]
        return pieces

    @staticmethod
    def _yaml(data: bytes | None) -> dict:
        try:
            import yaml
            loaded = yaml.safe_load(data.decode('utf-8', 'replace')) if data else {}
        except Exception:                               # a file that does not parse is still listed, just not read
            return {}
        return loaded if isinstance(loaded, dict) else {}

    def _plugin_files(self, plugin: str, existing: set, t: float) -> list:
        folders = {}
        for path in existing:
            match = re.match(r'^((?:plugins|packages)/[^/]+)/', path)
            if match and not match.group(1).endswith('-templates'):        # a templates folder seeds new copies, nobody reads it
                folders.setdefault(match.group(1), []).append(path)
        out = []
        for folder, paths in sorted(folders.items()):
            native = None
            if folder + '/agentic.yaml' in existing and folder.rsplit('/', 1)[-1] not in (plugin, 'imported-' + plugin):
                native = self._yaml(self.resolve(folder + '/agentic.yaml', t).text).get('native')
            if folder.rsplit('/', 1)[-1] in (plugin, 'imported-' + plugin) or (isinstance(native, dict)
                                                                              and plugin in (native.get('owner'), native.get('extension'))):
                out += sorted(p for p in paths if p.endswith('.md'))
        return out

    def _document_pieces(self, t: float, unrecoverable: list) -> list:
        out = []
        for document in self.sources.documents():
            name = document['path']
            versions = sorted(document['versions'], key=lambda item: item['at'])
            leaf = name.rsplit('/', 1)[-1]
            if name.startswith('context/operating/') and leaf != f'{self.scope_brief}.md':
                continue
            if not name.startswith('context/operating/') and leaf not in ('agent-foundation.md', 'ecosystem.md'):
                continue
            if any(item['at'] <= t for item in versions):
                out.append((SHARED_DOCUMENTS, name))
            else:
                unrecoverable.append(f'{name}: ' + (f'its recorded history starts at {shown(versions[0]["at"], self.zone)}; earlier edits '
                                                    'were not recorded.' if versions else 'it has no recorded version.'))
        return out

    def _artifact_pieces(self, t: float, agent: dict, notes: list) -> list:
        role = (agent.get('role') or {}).get('id')
        refs = [ref for ref in self.sources.role_versions(role) if ref['at'] <= t] if role else []
        if not refs:
            notes.append(f'No role file of {role} is in the layer at that time and no published version of it dates from before then.'
                         if role else 'This agent has no role recorded.')
            return []
        ref = refs[-1]
        notes.append(f'The layer did not hold the role then, so a published copy is all that is kept: version {ref["version"]} of {role} is '
                     f'the newest published by then ({shown(ref["at"], self.zone)}); the version the agent held is not recorded.')
        return [(f'Role {role}: published copy', f'artifact:{role}@{ref["version"]}/{name}')
                for name in sorted(self.files(ref)) if ROLE_FILES.search(name)]

    def _render(self, rows: list, cursor: int, t: float, budget: int) -> dict:
        total = len(rows)
        if cursor > total or (cursor == total and total):
            raise Refusal('validation_error', 'The cursor is beyond the end of this list')
        lines, size, at, last = [], 0, cursor, None
        while at < total:
            label, path, found = rows[at]
            folder, _, name = path.rpartition('/')
            block = ([f'## {label}'] if last is None or last[0] != label else []) \
                + ([(folder + '/') if folder else '(top level)'] if (label, folder) != last else []) + [self._line(name, found, t)]
            weight = sum(len(line) + 1 for line in block)
            if lines and size + weight > budget:
                break
            lines, size, last, at = lines + block, size + weight, (label, folder), at + 1
        out = {'pieces_total': total, 'from_piece': cursor + 1 if total else 0, 'to_piece': at,
               'how_to_read': 'Each line is a file name under the folder above it: pass the folder and the name as path to read that '
                              'text as it was at this time. Columns: name, commit (or version), in force since (owner zone), size in '
                              'characters.',
               'pieces': '\n'.join(lines)}
        if at < total:
            out['next_cursor'] = str(at)
        return out

    def _line(self, name: str, found: Resolution, t: float) -> str:
        if found.status == 'found':
            flags = ''.join((
                '   [not checked against the ledger]' if found.verified is None and found.commit else '',
                f'   [committed {shown(found.commit.ts, self.zone)}, after this time]' if found.commit and found.commit.ts > t else '',
                f'   [committed late: {shown(found.commit.ts, self.zone)}]'
                if found.commit and t >= found.commit.ts and found.commit.ts > found.effective_at + LATE else ''))
            return f'{name}   {found.source}   {shown(found.effective_at, self.zone)}   {len(found.text.decode("utf-8", "replace"))}{flags}'
        if found.status == 'unrecoverable':
            return f'{name}   [text not recoverable: see not_recoverable]'
        return f'{name}   [{found.reason or "no text at that time"}]'


# ----- the operation ---------------------------------------------------------------------------------------------------

DESCRIPTION = (
    'Learning Applier and Watcher only. What an agent\'s instructions said at a past time. time is an ISO date-time (a bare date or time is read '
    'in the owner\'s time zone; a bare date means 00:00 that day); it must have passed. Without path: the pieces in force at that '
    'time, each with its commit or version, the time it took effect and its size, grouped (shared instructions, the shared '
    'instruction documents, tool-instruction texts, and with agent, a name or id, its role file and brief, role skills and plugin '
    'skills), with the folder and name to pass as path; the release last recorded before that time; and which pieces lived only in '
    'the release\'s own code then and cannot be shown. With path: the text of that file as it was then, in pages (pass next_cursor '
    'as cursor while it is there), with its commit, the time it took effect and whether it has the hash the change ledger recorded; '
    'a file that was renamed is followed. When a text cannot be recovered the result says why. The text an agent was actually given '
    'when a conversation started is in that conversation\'s session_start event (trace_read with kinds ["session_start"], then '
    'trace_open): that is the most exact source. Changes nothing.')
FIND = object()
IDENTITY = {'type': 'string', 'minLength': 1, 'maxLength': 100}
CURSOR = {'type': 'string', 'pattern': r'^[0-9]{1,9}$'}
SCHEMA = {
    'time': {'type': 'string', 'minLength': 1, 'maxLength': 40, 'pattern': r'\S'},
    'agent': {**IDENTITY, 'description': 'An agent\'s name or id. Used without path only.'},
    'path': {'type': 'string', 'minLength': 1, 'maxLength': 300, 'pattern': r'\S',
             'description': 'A file as listed without path: a path in the layer, a shared instruction document, or artifact:<role>@<version>/<file>.'},
    'cursor': CURSOR}


def git_executable() -> str | None:
    """The Git program, found as the rest of the host finds it."""
    from qorqut import native_paths
    from qorqut_system import programs
    return native_paths.executable('git') if native_paths.root() else native_paths.shipped('git') or programs.find('git')


def find_agent(connection, reference: str, *, expert_root=None) -> dict:
    """An agent by id, or by name (its display name or profile name, any letter case). A name several agents share names the
    active agent when there is exactly one; otherwise the answer lists the ids."""
    rows = connection.execute('SELECT pr.id, pr.display_name, p.name, p.status, p.profile_json FROM principals pr '
                              'LEFT JOIN agent_profiles p ON p.agent_id=pr.id WHERE pr.kind=\'agent\'').fetchall()
    if expert_root is not None:
        from qorqut.expert_agents.identity import principal_ids
        experts = principal_ids(expert_root)
        rows = [row for row in rows if row['id'] not in experts]

    def profile(row):
        try:
            data = json.loads(row['profile_json']) if row['profile_json'] else {}
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def names(row):
        data = profile(row)
        return {str(n).casefold() for n in (row['display_name'], row['name'], data.get('display_name'), data.get('name')) if n}

    matches = [row for row in rows if row['id'] == reference] or [row for row in rows if reference.casefold() in names(row)]
    if not matches:
        raise Refusal('not_found', f'No agent has the name or id {reference!r}')
    pool = [r for r in matches if r['status'] == 'active'] or [r for r in matches if r['profile_json']] or matches
    if len(pool) > 1:
        raise Refusal('validation_error', f'Several agents are named {reference!r}; pass one id: '
                      + ', '.join(f'{r["id"]} ({r["status"] or "no profile"})' for r in pool[:10]))
    row, data = pool[0], profile(pool[0])
    role = data.get('role') if isinstance(data.get('role'), dict) else {}
    plugins = data.get('plugins') or []
    return {'id': row['id'], 'name': data.get('display_name') or row['display_name'] or row['name'],
            'role': {'id': role['id'], 'version': role.get('version')} if role.get('id') else None, 'status': row['status'],
            'plugins': [p['id'] if isinstance(p, dict) else str(p) for p in plugins if not isinstance(p, dict) or 'id' in p]}


def shared_documents(connection) -> list:
    """The shared instruction documents with their recorded versions."""
    out = []
    for document in connection.execute("SELECT id, namespace, path FROM documents WHERE kind='shared_instruction'").fetchall():
        versions = connection.execute('SELECT version, content, created_at, reason FROM qdv_document_versions WHERE namespace=? '
                                      'AND document_id=? ORDER BY version', (document['namespace'], document['id'])).fetchall()
        out.append({'path': document['path'], 'versions': [
            {'version': v['version'], 'at': instant(v['created_at']), 'content': v['content'] or '', 'reason': v['reason']} for v in versions]})
    return out


class InstructionAt:
    """The ``instruction_at`` operation: reads the layer, the ledger, the role artifacts and the shared documents of the
    instance and answers one question."""

    def __init__(self, runtime, reader, *, zone: Callable[[], str], clock: Callable[[], datetime], git=FIND):
        """``git``: the Git program, or ``None`` for a system without one; by default the host finds it."""
        self.runtime, self.app, self.reader, self.zone, self.clock = runtime, runtime.application, reader, zone, clock
        self.git = git

    def register(self):
        self.runtime.registry.register(OperationDescriptor(
            'instruction_at', schema({'scope': {'const': 'global'}, **SCHEMA}, ('time',)), description=DESCRIPTION,
            effect_kind='read', read=self.read, exposure=frozenset({'mcp'}), scope_kinds=frozenset({'global'}),
            global_capability='read_global_context', supports_signoff=False, resolve_namespace=lambda ctx, args: 'global'))
        return self

    def read(self, ctx, args, options, uow):
        self.reader(self.app, ctx, uow)
        try:
            zone = ZoneInfo(self.zone())
        except Exception:                                # an unknown zone name: the lookup still answers, in UTC
            zone = timezone.utc
        now = self.clock().timestamp()
        connection = uow.connection
        try:
            path = self.clean(args['path']) if args.get('path') else None
            t = parse_time(args['time'], zone, now)
            paths = getattr(self.runtime, 'paths', None)
            agent = find_agent(connection, args['agent'], expert_root=getattr(paths, 'expert_agents', None)) if args.get('agent') and not path else None
            return Lookup(self.sources(connection), zone=zone, now=now).at(t, agent, path, int(args.get('cursor') or 0))
        except Refusal as refusal:
            raise DomainError(refusal.code, refusal.message) from None

    @staticmethod
    def clean(path: str) -> str:
        text = path.strip().replace('\\', '/')
        while text.startswith('./'):
            text = text[2:]
        if '..' in text.split('/') or not text.strip('/') or any(ord(char) < 32 for char in text):
            raise Refusal('validation_error', 'path is a path inside the layer, a shared instruction document or an artifact')
        return text.lstrip('/') if not ARTIFACT.match(text) else text

    def sources(self, connection) -> Sources:
        from qorqut_agentic.store import DB_NAME
        paths = self.runtime.paths
        root, state = getattr(paths, 'agentic_root', None), getattr(paths, 'agentic_runtime', None)

        def role_versions(role):
            return [{'id': role, 'version': row['version'], 'digest': row['digest'], 'at': instant(row['created_at'])}
                    for row in connection.execute("SELECT version, digest, created_at FROM artifacts WHERE kind='role' AND artifact_id=? "
                                                  'ORDER BY created_at, version', (role,))]

        def role_files(ref):
            try:
                return dict(self.runtime.catalog.get('role', {k: ref[k] for k in ('id', 'version', 'digest')}, connection=connection).files)
            except Exception:                              # a published copy that cannot be opened is a copy that cannot be shown
                return {}

        return Sources(git=Git(git_executable() if self.git is FIND else self.git, root), ledger=Ledger(state / DB_NAME if state else None),
                       role_versions=role_versions, role_files=role_files, documents=lambda: shared_documents(connection))


def register(experience) -> InstructionAt:
    """Register ``instruction_at`` on the host's registry. Called once from ``Experience.register``, which holds the Trace
    reader check (the Learning Applier or the Watcher, in person) and the owner's time zone."""
    from qorqut.experience.access import trace_reader
    return InstructionAt(experience.runtime, trace_reader, zone=lambda: experience.runs.zone, clock=experience.clock).register()
