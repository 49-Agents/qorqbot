from collections.abc import Mapping
import json
import time
from uuid import uuid4

from qorqut_operations.contracts import DomainError

from .common import refuse
from .coverage import AnalysisCoverage
from .episode import decode_cursor, encode_cursor, episode_page
from .journal import FILTERS, SCAN_SECONDS, STATE_VERSION, UNREADABLE, CaptureJournal, is_pass, readmit, resolve_selection
from .provenance import canonical, content_hash
from .scanner import HostScanner, blocked_gap

MAX_PAGE_ITEMS = 20
MAX_BLOCKED_GAPS = 200


def host_provider(runtime, ctx, access, overseer_id):
    return EvidenceProvider(runtime, ctx, runtime.paths.overseer_archive, access, overseer_ids={overseer_id},
                            coverage=AnalysisCoverage(runtime.agentic_layer))


class EvidenceProvider:
    def __init__(self, runtime, context, archive_root, access, *, overseer_ids, coverage=None):
        refuse(not all(callable(getattr(access, name, None)) for name in ('resolve_selection', 'authorize_source')),
               'forbidden', 'Current experience-read admission is required')
        self.access = access
        self.journal = CaptureJournal(archive_root, access, coverage, overseer_ids)
        self.scanner = HostScanner(runtime, context, access, self.journal)
        self.journal.origin_check = self.scanner.origin_excluded

    def _saved_scope(self, cursor, current):
        """(the scope the cursor's scan began with, its key, sequence to continue after); the cursor grants nothing."""
        try:
            saved = decode_cursor(cursor)
            if (set(saved) != {'selection', 'provider', 'generation', 'after'} or saved['provider'] != 'host_inventory'
                    or not isinstance(saved['selection'], str) or type(saved['generation']) is not int
                    or saved['generation'] < 1 or type(saved['after']) is not int or saved['after'] < 0):
                raise ValueError('cursor fields')
            with self.journal.db() as db:
                row = db.execute('SELECT selection FROM frontiers WHERE selection_key=? ORDER BY captured_at DESC LIMIT 1',
                                 (saved['selection'],)).fetchone()
            frozen = json.loads(row[0]) if row else None
            if frozen is None or content_hash(frozen) != saved['selection']:
                raise ValueError('unknown inventory scope')
            # A scan of all namespaces goes on when the grants have changed; any other difference is another scan.
            if frozen != current and (
                    not frozen.get('mode') == current.get('mode') == 'all_authorized'
                    or any(frozen.get(key, []) != current.get(key, []) for key in FILTERS)):
                raise ValueError('wrong selection')
        except (ValueError, KeyError, TypeError) as exc:
            raise DomainError('validation_error', 'Cursor does not match this selection') from exc
        return readmit(self.access, frozen), saved['selection'], saved['after']

    def _open_pass(self, scope, uow, resumed):
        """(state, generation) of the pass to work on: routing within fixed bounds, then drain, then done.

        Only a scan without a cursor starts a pass after a finished one."""
        def started(phase, after=None):
            return {'v': STATE_VERSION, 'pass': uuid4().hex, 'phase': phase, 'after': after,
                    'bounds': self.scanner.routing_bounds(uow) if phase == 'routing' else None}
        scan, generation = self.journal.scan_row(scope) or (started('routing'), 1)
        if not is_pass(scan) or scan.get('phase') not in {'routing', 'drain', 'done'}:
            # Saved before there were passes: a position is a sweep under way, none means that the last one ended.
            scan = started('routing', scan) if isinstance(scan, list) else started('done')
            self.journal.save_scan(scope, scan, generation)
            self.journal.adopt(scope, scan['pass'], self.scanner.context.principal_id)
            if scan['phase'] == 'done' and self.journal.sources(scope, 'continuing'):
                scan['phase'] = 'drain'
        if scan['phase'] == 'done' and not resumed:
            scan = started('routing')
        self.journal.save_scan(scope, scan, generation)
        return scan, generation

    def _capture(self, scope, namespace, kind, identity, uow, gaps):
        """'read', 'blocked' (refused for good, and recorded so) or 'retry' (a passing failure; nothing is changed)."""
        try:
            gaps.extend(self.scanner.capture(scope, namespace, kind, identity, uow))
            return 'read'
        except DomainError as error:
            gaps.append({'code': error.code, 'provider': 'native_archive' if kind == 'transcript' else 'operations'})
            if error.retryable:
                return 'retry'
            self.scanner.block_source(scope, namespace, kind, identity, error)
            return 'blocked'

    def _route(self, scope, selection, scan, uow, limit, gaps):
        """Capture the next sources of the sweep; True while more remain. One to be retried stays the next one."""
        rows = self.scanner.keys(selection, uow, scan['after'], scan['bounds'], limit)
        for index, (key, *source) in enumerate(rows[:limit]):
            if index and self.scanner.expired() or self._capture(scope, *source, uow, gaps) == 'retry':
                return True
            scan['after'] = key
        return len(rows) > limit

    def _drain(self, scope, uow, limit, gaps):
        """Continue the unfinished sources of the pass; one that was read in full without progress is blocked."""
        groups = {}
        for key, state in self.journal.sources(scope, 'continuing'):
            groups.setdefault(canonical(state['origin']) if state['origin'] else key, []).append((key, state))
        for index, group in enumerate(list(groups.values())[:limit]):
            origin = group[0][1]['origin']
            if not origin:
                for key, state in group:
                    self.journal.save_source(scope, key, 'blocked', state['position'], state['bound'], gap=UNREADABLE)
                continue
            if index and self.scanner.expired():
                break
            if (self._capture(scope, origin['namespace'], origin['kind'], origin['identity'], uow, gaps) != 'read'
                    or self.scanner.expired()):
                continue
            for key, before in group:
                after = self.journal.source_state(scope, key)
                if after and after['status'] == 'continuing' and after['position'] == before['position']:
                    self.journal.save_source(
                        scope, key, 'blocked', after['position'], after['bound'], origin,
                        blocked_gap(origin, 'source', 'continuation_stalled', 'The source made no progress when read again'))

    def list_changes(self, selection, cursor=None, limit=50):
        refuse(type(limit) is not int or not 1 <= limit <= 100, 'validation_error', 'Limit must be from 1 through 100')
        limit = min(limit, MAX_PAGE_ITEMS)
        journal = self.journal
        journal.deadline = time.monotonic() + SCAN_SECONDS
        current = resolved = resolve_selection(self.access, selection)
        scope, after, gaps = content_hash(resolved), 0, []
        if cursor:
            resolved, scope, after = self._saved_scope(cursor, current)
        additional = [namespace for namespace in current['namespaces'] if namespace not in resolved['namespaces']]
        if additional:
            gaps.append({'code': 'inventory_scope_expanded',
                         'detail': 'Continuing the saved inventory scope. After its cursor drains, scan only '
                                   'additional_selection; do not restart this inventory.',
                         'additional_selection': {**selection, 'mode': 'explicit', 'namespaces': additional}})
        for key, code in (('task_ids', 'task_relation_scope_incomplete'), ('agent_ids', 'agent_relation_scope_incomplete')):
            if resolved.get(key):
                gaps.append({'code': code})
        with self.scanner.runtime.database.read() as uow:
            scan, generation = self._open_pass(scope, uow, bool(cursor))
            if scan['phase'] == 'routing':
                if not self._route(scope, resolved, scan, uow, limit, gaps):
                    scan['phase'], generation = 'drain', generation + 1
            elif scan['phase'] == 'drain':
                self._drain(scope, uow, limit, gaps)
            if scan['phase'] == 'drain' and not journal.sources(scope, 'continuing'):
                scan['phase'], generation = 'done', generation + 1
        journal.save_scan(scope, scan, generation)
        items, pending_gaps, exhausted, after = journal.pending(scope, after, limit)
        gaps.extend(pending_gaps)
        final = scan['phase'] == 'done' and exhausted
        if final:
            blocked = list({canonical(state['gap']): state['gap'] for _, state in journal.sources(scope, 'blocked')
                            if state.get('gap')}.values())
            gaps.extend(blocked[:MAX_BLOCKED_GAPS])
            if len(blocked) > MAX_BLOCKED_GAPS:
                gaps.append({'code': 'blocked_sources_truncated', 'count': len(blocked)})
        frontier = journal.frontier(resolved, scope, gaps, items)
        gaps = frontier['gaps']
        return {'schema_version': 1, 'items': items, 'frontier': frontier,
                'next_cursor': None if final else encode_cursor({
                    'selection': scope, 'provider': 'host_inventory', 'generation': generation, 'after': after}),
                'availability': 'partial' if gaps else 'available', 'complete': final and not gaps, 'gaps': gaps}

    def get_episode(self, episode_ref, frontier, cursor=None, max_chars=160000):
        return {'schema_version': 1, **episode_page(self.journal, episode_ref, frontier, cursor, max_chars)}

    def get_source(self, source_ref):
        return {'schema_version': 1, 'source_ref': source_ref, 'availability': 'available',
                'content': self.journal.get_source(source_ref)}

    def capture_presentation(self, run_ref, records, source_refs, operation_id):
        refuse(not isinstance(source_refs, list) or not all(isinstance(ref, Mapping) for ref in source_refs),
               'validation_error', 'Source references must be a list')
        refuse(any(ref.get('provider') == 'native_archive' and ref.get('kind') == 'transcript' for ref in source_refs),
               'forbidden', 'Raw transcript parents are not extraction presentations')
        return self.journal.archive.capture_retention(run_ref, records, source_refs, operation_id)
