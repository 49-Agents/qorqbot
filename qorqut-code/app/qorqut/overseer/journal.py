from collections.abc import Mapping
import json
import sqlite3
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import private_files

from .archive import PrivateArchive
from .common import check_selection, is_namespace, refuse
from .provenance import canonical, content_hash

SCAN_SECONDS = 3.0
PENDING_BATCH = 100
STATE_VERSION = 2
# Second part of a saved source key -> the kind of the source it pages through.
PARTS = {'task_thread': 'task', 'signoff_notes': 'signoff', 'action_history': 'action', 'action_thread': 'action',
         'document_history': 'document', 'transcript': 'transcript'}
FILTERS = ('agent_ids', 'task_ids', 'work_types', 'workflow_refs')
UNREADABLE = {'code': 'continuation_unresolvable', 'state': 'blocked',
              'reason': 'Saved continuation does not identify a readable source'}


def episode_id(namespace, kind, identity):
    return str(uuid5(NAMESPACE_URL, 'qorqut:experience:' + canonical([namespace, kind, identity])))


def exact_identity(ref):
    """The stored key of one exact revision; unlike canonical JSON it escapes non-ASCII text."""
    return json.dumps([ref.get(key) for key in ('provider', 'kind', 'namespace', 'record_id', 'revision', 'content_hash')],
                      sort_keys=True, separators=(',', ':'))


def _names(namespaces):
    return {frozenset(namespace.items()) for namespace in namespaces}


def resolve_selection(access, selection):
    check_selection(selection)
    for key in FILTERS:
        values = selection.get(key, [])
        refuse(not isinstance(values, list) or len(values) > 100
               or not all(isinstance(value, str) and value for value in values),
               'validation_error', 'Invalid evidence subject filter')
    refuse(selection.get('work_types') or selection.get('workflow_refs'), 'unsupported_filter',
           'Experience sources do not provide a complete work-type or workflow mapping')
    explicit, asked = selection['mode'] == 'explicit', selection.get('namespaces')
    refuse(explicit and (not isinstance(asked, list) or len(asked) > 100 or not all(
        isinstance(item, Mapping) and set(item) == {'kind', 'project_id'} for item in asked)),
        'validation_error', 'Explicit evidence selection requires namespaces')
    result = access.resolve_selection(dict(selection))
    refuse(not isinstance(result, Mapping) or not isinstance(result.get('namespaces'), list),
           'forbidden', 'Experience admission did not resolve namespaces')
    refuse(not all(isinstance(item, Mapping) and is_namespace(item) for item in result['namespaces']),
           'forbidden', 'Experience admission returned an invalid namespace')
    refuse(explicit and _names(asked) != _names(result['namespaces']),
           'forbidden', 'Every requested evidence namespace must be admitted')
    refuse(any(result.get(key, []) != selection.get(key, []) for key in FILTERS),
           'forbidden', 'Experience admission changed a requested filter')
    return dict(result)


def readmit(access, selection):
    """Check a saved scope again without widening it to what was granted since."""
    refuse(not _names(resolve_selection(access, selection)['namespaces']) >= _names(selection['namespaces']),
           'forbidden', 'Saved inventory scope includes a namespace that is no longer authorized')
    return dict(selection)


def entry_signature(ref):
    """What makes a transcript entry the same one although the receipt around it has grown."""
    return {**{key: value for key, value in ref.items() if key not in ('revision', 'material_ref')},
            'locator': {key: value for key, value in ref['locator'].items() if key != 'receipt_id'}}


class CaptureJournal:
    """The private capture index. A captured source is offered until the coverage provider confirms its analysis."""

    def __init__(self, root, access, coverage, overseer_ids):
        self.access, self.coverage = access, coverage
        self.origin_check = None
        self.deadline = None  # time.monotonic() value at which an inventory request has to stop
        self.overseer_ids = frozenset(overseer_ids)
        refuse(not self.overseer_ids or not all(isinstance(item, str) and item for item in self.overseer_ids),
               'invalid_configuration', 'Current Overseer identities are required for source exclusion')
        self.archive = PrivateArchive(root, self.authorize, getattr(access, 'authorize_retention', None))
        self.path = self.archive.root / 'capture-index.sqlite3'
        private_files.ensure_entry(self.path.parent, self.path.name)
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS captures (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, identity TEXT NOT NULL UNIQUE, ref TEXT NOT NULL,
                    material_ref TEXT NOT NULL, episode_id TEXT NOT NULL, relations TEXT NOT NULL, gaps TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS selection_captures (
                    selection_key TEXT NOT NULL, identity TEXT NOT NULL,
                    PRIMARY KEY(selection_key, identity), FOREIGN KEY(identity) REFERENCES captures(identity));
                CREATE TABLE IF NOT EXISTS source_continuations (
                    selection_key TEXT NOT NULL, source_key TEXT NOT NULL, value TEXT,
                    PRIMARY KEY(selection_key, source_key));
                CREATE TABLE IF NOT EXISTS frontiers (
                    snapshot_id TEXT PRIMARY KEY, selection TEXT NOT NULL, selection_key TEXT NOT NULL,
                    captured_at TEXT NOT NULL, max_sequence INTEGER NOT NULL, gaps TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS frontier_members (
                    snapshot_id TEXT NOT NULL, identity TEXT NOT NULL, PRIMARY KEY(snapshot_id, identity));
                CREATE TABLE IF NOT EXISTS inventory (
                    selection_key TEXT NOT NULL, source_key TEXT NOT NULL, identity TEXT NOT NULL,
                    PRIMARY KEY(selection_key, source_key));
                CREATE TABLE IF NOT EXISTS scan_progress (
                    selection_key TEXT PRIMARY KEY, position TEXT, generation INTEGER NOT NULL);
            ''')

    def db(self):
        return sqlite3.connect(self.path)

    def _rows(self, sql, *args):
        with self.db() as db:
            return db.execute(sql, args).fetchall()

    def _saved(self, provider, kind, record_id, more='ORDER BY sequence', *args):
        return self._rows("SELECT ref,material_ref FROM captures WHERE json_extract(ref,'$.provider')=? "
                          "AND json_extract(ref,'$.kind')=? AND json_extract(ref,'$.record_id')=? " + more,
                          provider, kind, record_id, *args)

    def authorize(self, reference):
        pending, seen = [reference], set()
        while pending:
            ref = pending.pop()
            if id(ref) in seen:
                continue
            seen.add(id(ref))
            self.access.authorize_source(ref)
            if isinstance(ref, Mapping):
                linked = (*ref.get('provenance', {}).get('original_refs', []), ref.get('before_ref'), ref.get('after_ref'))
                pending.extend(item for item in linked if isinstance(item, Mapping)
                               and {'provider', 'kind', 'namespace', 'record_id', 'locator'} <= set(item))

    def excluded(self, ref):
        """Whether the source, or any original that it names, comes from the Overseer itself."""
        pending, seen = [ref], set()
        while pending:
            ref = pending.pop()
            key = ref.get('provider'), ref.get('kind'), ref.get('record_id'), str(ref.get('revision'))
            if key in seen:
                continue
            seen.add(key)
            meta = ref.get('provenance') or {}
            if self.origin_check(ref) or meta.get('overseer_origin') or meta.get('producer_id') in self.overseer_ids:
                return True
            for original in (*meta.get('original_refs', []), ref.get('before_ref')):
                if isinstance(original, Mapping):
                    if self.origin_check(original):
                        return True
                    found = self._original(original)
                    if found is not None:
                        pending.append(found)
        return False

    _authorize, _excluded = authorize, excluded  # names that installed input adapters call

    def _original(self, ref):
        if ref.get('provenance'):
            return ref
        for raw, _ in self._saved(ref.get('provider'), ref.get('kind'), ref.get('record_id')):
            found = json.loads(raw)
            if ref.get('revision') is None or found.get('revision') == ref['revision']:
                return found

    def admits(self, ref):
        try:
            self.authorize(ref)
            return not self.excluded(ref)
        except DomainError:
            return False

    def observe(self, scope, source_key, reference, content, *, relations=(), gaps=()):
        refuse(content_hash(content) != reference.get('content_hash'),
               'validation_error', 'Captured source does not match its content hash')
        self.authorize(reference)
        identity = exact_identity(reference)
        # Derived from the exact revision, so a crash before the rows below are written can be retried.
        material = self.archive.capture(reference, [content], [reference],
                                        'captured-source:' + content_hash({'identity': identity, 'ref': reference}))
        encoded = canonical(reference), canonical(material)
        with self.db() as db:
            old = db.execute('SELECT ref,material_ref FROM captures WHERE identity=?', (identity,)).fetchone()
            refuse(old and old != encoded,
                   'operation_conflict', 'Exact source identity has conflicting captured metadata')
            db.execute('INSERT OR IGNORE INTO captures(identity,ref,material_ref,episode_id,relations,gaps) VALUES(?,?,?,?,?,?)',
                       (identity, *encoded, reference['episode_id'], json.dumps(list(relations)), json.dumps(list(gaps))))
            db.execute('INSERT OR IGNORE INTO selection_captures(selection_key,identity) VALUES(?,?)', (scope, identity))
            db.execute('INSERT INTO inventory(selection_key,source_key,identity) VALUES(?,?,?) '
                       'ON CONFLICT(selection_key,source_key) DO UPDATE SET identity=excluded.identity',
                       (scope, source_key, identity))
        return {**reference, 'material_ref': material}

    def reusable_entry(self, candidate):
        signature = entry_signature(candidate)
        rows = self._saved(candidate['provider'], candidate['kind'], candidate['record_id'], 'ORDER BY sequence LIMIT 1001')
        for raw, _ in rows[:1000]:
            saved = json.loads(raw)
            if entry_signature(saved) == signature:
                self.authorize(saved)
                return saved
        refuse(len(rows) > 1000, 'coverage_incomplete', 'Entry provenance history exceeds the bounded lookup')

    def captured_revision(self, kind, namespace, record_id, revision):
        for raw, material in self._saved('operations', kind, record_id, "AND json_extract(ref,'$.revision')=? "
                                         'ORDER BY sequence DESC LIMIT 100', str(revision)):
            ref = json.loads(raw)
            if ref.get('namespace') == namespace:
                self.authorize(ref)
                return {**ref, 'material_ref': json.loads(material)}

    def get_source(self, reference):
        self.authorize(reference)
        refuse(self.excluded(reference), 'forbidden', 'Overseer-origin material is excluded from extraction')
        rows = self._rows('SELECT ref,material_ref FROM captures WHERE identity=?', exact_identity(reference))
        refuse(not rows, 'evidence_unavailable', 'Captured source revision is unavailable')
        saved, material = map(json.loads, rows[0])
        refuse({**saved, 'material_ref': material} != dict(reference),
               'evidence_unavailable', 'Captured source reference does not match')
        return self.archive.get(material)['records'][0]

    def _covered(self, refs):
        """(exact identities whose analysis is confirmed, whether the lookup failed)."""
        try:
            found = self.coverage.completed_sources(refs)
            if not isinstance(found, (list, tuple)):
                raise ValueError('invalid coverage result')
            return {exact_identity(ref) for ref in found if isinstance(ref, Mapping)}, False
        except Exception:
            return set(), True

    def pending(self, scope, after, limit):
        """(uncovered items in capture order, gaps, whether the captures are exhausted, sequence to resume after).

        Once exhausted, the resume position lies before the delivered items: they stay offered until covered."""
        stop = self.deadline if self.deadline is not None else time.monotonic() + SCAN_SECONDS
        items, gaps, cursor, first, lookup_failed = [], [], after, None, False
        while True:
            rows = self._rows('SELECT c.sequence,c.ref,c.material_ref FROM captures c JOIN selection_captures s '
                              'ON s.identity=c.identity WHERE s.selection_key=? AND c.sequence>? ORDER BY c.sequence LIMIT ?',
                              scope, cursor, PENDING_BATCH)
            screened = []
            for sequence, raw, material in rows:
                if screened and time.monotonic() >= stop:
                    break
                ref, code, excluded = {**json.loads(raw), 'material_ref': json.loads(material)}, None, False
                try:
                    self.authorize(ref)
                    excluded = self.excluded(ref)
                except DomainError as error:
                    code = error.code
                screened.append((sequence, ref, code, excluded))
            admitted = [ref for _, ref, code, excluded in screened if code is None and not excluded]
            covered, failed = self._covered(admitted) if admitted else (set(), False)
            lookup_failed |= failed
            for sequence, ref, code, excluded in screened:
                if len(items) >= limit:
                    break
                if code is not None:
                    gaps.append({'code': code, 'sequence': sequence})
                elif not excluded and exact_identity(ref) not in covered:
                    items.append(ref)
                    first = first or sequence
                cursor = sequence
            whole = not rows or cursor == rows[-1][0]
            exhausted = whole and len(rows) < PENDING_BATCH
            if exhausted or not whole or items or time.monotonic() >= stop:
                break
        if lookup_failed:
            gaps.append({'code': 'coverage_unavailable'})
        return items, gaps, exhausted, first - 1 if exhausted and first else cursor

    def scan_row(self, scope):
        """(saved pass, or a routing position or None from before passes; generation), or None when never scanned."""
        rows = self._rows('SELECT position,generation FROM scan_progress WHERE selection_key=?', scope)
        return (json.loads(rows[0][0]) if rows[0][0] else None, rows[0][1]) if rows else None

    def save_scan(self, scope, scan, generation):
        self._rows('INSERT INTO scan_progress(selection_key,position,generation) VALUES(?,?,?) ON CONFLICT(selection_key) '
                   'DO UPDATE SET position=excluded.position,generation=excluded.generation',
                   scope, json.dumps(scan, sort_keys=True), generation)

    def _pass(self, scope):
        row = self.scan_row(scope)
        return row[0]['pass'] if row and is_pass(row[0]) else None

    def _progress(self, raw, current):
        """The saved state if it belongs to the current pass; a bare position from before passes is unfinished work."""
        value = json.loads(raw)
        if value is None:
            return None
        if not (isinstance(value, dict) and value.get('v') == STATE_VERSION
                and value.get('status') in {'continuing', 'complete', 'blocked'}):
            return _state(current, 'continuing', value)
        return value if value.get('pass') == current else None

    def source_state(self, scope, source_key):
        rows = self._rows('SELECT value FROM source_continuations WHERE selection_key=? AND source_key=? '
                          'AND value IS NOT NULL', scope, source_key)
        return self._progress(rows[0][0], self._pass(scope)) if rows else None

    def save_source(self, scope, source_key, status, position=None, bound=None, origin=None, gap=None):
        self._rows('INSERT INTO source_continuations(selection_key,source_key,value) VALUES(?,?,?) '
                   'ON CONFLICT(selection_key,source_key) DO UPDATE SET value=excluded.value', scope, source_key,
                   json.dumps(_state(self._pass(scope), status, position, bound, origin, gap), sort_keys=True))

    def sources(self, scope, status):
        current = self._pass(scope)
        rows = self._rows("SELECT source_key,value FROM source_continuations WHERE selection_key=? AND value IS NOT NULL "
                          "AND value!='null' AND (json_extract(value,'$.v') IS NULL OR json_extract(value,'$.status')=?) "
                          'ORDER BY source_key', scope, status)
        found = [(key, self._progress(raw, current)) for key, raw in rows]
        return [(key, state) for key, state in found if state and state['status'] == status]

    def adopt(self, scope, pass_id, principal_id):
        """Take this principal's bare positions from before passes into the pass, each exactly where it stood."""
        with self.db() as db:
            rows = db.execute("SELECT source_key,value FROM source_continuations WHERE selection_key=? AND value IS NOT NULL "
                              "AND value!='null' AND json_extract(value,'$.v') IS NULL", (scope,)).fetchall()
            for key, raw in rows:
                principal = origin = None
                try:
                    principal, namespace, part, identity = json.loads(key)
                except (TypeError, ValueError):
                    pass
                else:
                    if part in PARTS and isinstance(namespace, dict):
                        origin = {'namespace': namespace, 'kind': PARTS[part], 'identity': identity}
                if principal is not None and principal != principal_id:
                    continue
                state = _state(pass_id, 'continuing' if origin else 'blocked', json.loads(raw), origin=origin,
                               gap=None if origin else UNREADABLE)
                db.execute('UPDATE source_continuations SET value=? WHERE selection_key=? AND source_key=?',
                           (json.dumps(state, sort_keys=True), scope, key))

    def frontier(self, selection, scope, gaps, items):
        resolved, gaps = readmit(self.access, selection), list(gaps)
        snapshot_id, at = str(uuid4()), utc_now()
        with self.db() as db:
            maximum = db.execute('SELECT COALESCE(MAX(sequence),0) FROM captures').fetchone()[0]
            if db.execute('SELECT COUNT(*) FROM selection_captures WHERE selection_key=?', (scope,)).fetchone()[0] > 1000:
                gaps.append({'code': 'frontier_members_truncated'})
            db.execute('INSERT INTO frontiers VALUES(?,?,?,?,?,?)', (
                snapshot_id, json.dumps(resolved, sort_keys=True), scope, at, maximum, json.dumps(gaps)))
            db.execute('INSERT INTO frontier_members(snapshot_id,identity) SELECT ?,c.identity FROM captures c '
                       'JOIN selection_captures s ON s.identity=c.identity WHERE s.selection_key=? ORDER BY CASE '
                       'WHEN c.identity IN (SELECT value FROM json_each(?)) THEN 0 '
                       'WHEN c.episode_id IN (SELECT value FROM json_each(?)) THEN 1 ELSE 2 END, c.sequence DESC LIMIT 1000',
                       (snapshot_id, scope, json.dumps([exact_identity(ref) for ref in items]),
                        json.dumps([*{ref['episode_id'] for ref in items}])))
            providers = db.execute("SELECT DISTINCT json_extract(c.ref,'$.provider') FROM captures c JOIN frontier_members m "
                                   'ON m.identity=c.identity WHERE m.snapshot_id=? ORDER BY 1', (snapshot_id,)).fetchall()
        return {'snapshot_id': snapshot_id, 'captured_at': at, 'gaps': gaps,
                'providers': [{'provider': provider, 'anchor': str(maximum)} for provider, in providers]}


def is_pass(value):
    return isinstance(value, dict) and value.get('v') == STATE_VERSION and isinstance(value.get('pass'), str)


def _state(pass_id, status, position, bound=None, origin=None, gap=None):
    return {'v': STATE_VERSION, 'pass': pass_id, 'status': status, 'position': position, 'bound': bound,
            'origin': origin, 'gap': gap}
