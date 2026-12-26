from dataclasses import dataclass
import hashlib
from itertools import zip_longest
from uuid import UUID

from qorqut.composition.locations import project_root
from qorqut.domains.learnings import analysis, sources, verification
from qorqut.domains.learnings.scope import require_global
from qorqut_operations.application.plans import rows
from qorqut_operations.background.programs import ProgramResult
from qorqut_operations.contracts import DomainError, new_id, utc_now
from qorqut_operations.storage.database import labelled

from .providers import ProviderError

MAX_PASS_BYTES = 64 * 1024 * 1024  # saved-session content one pass selects at most
_MAX_SOURCE_BYTES = 16 * 1024 * 1024
_IDENTITY = (('session_id', 200), ('source_id', 2000), ('agent_id', 36), ('agent_kind', 200))
_INCONSISTENT = 'Transcript hash or session identity is inconsistent'


def _bad_transcript(message):
    return DomainError('invalid_transcript', message)


@dataclass
class ProjectBrief:
    row: dict
    profiles: list
    root: str = ''  # registered project folder; transcript paths are shown relative to it

    @property
    def id(self):
        return self.row['id']

    @property
    def slug(self):
        return self.row['slug']

    def header(self):
        config = self.row['config_json']
        return {'id': self.id, 'name': self.row['name'],
                **{key: config[key] for key in ('one_liner', 'owner') if key in config}}

    def agents(self):
        return [{'name': row['name'], 'kind': row['profile_json'].get('role', {}).get('id', '')}
                for row in self.profiles]


def unread_source(value):
    failure = value['source_failure']
    if (not isinstance(failure, dict) or 'content' in value or 'transcript_hash' in value
            or not isinstance(failure.get('code'), str) or not 1 <= len(failure['code']) <= 100
            or not isinstance(failure.get('reason'), str)):
        raise _bad_transcript('Transcript source failure is malformed')
    return {'code': failure['code'], 'reason': failure['reason'][:500],
            **{key: failure[key] for key in ('provider', 'receipt_id')
               if isinstance(failure.get(key), str) and len(failure[key]) <= 200}}


def _registered(source, agent_id):
    if not isinstance(source, dict):
        raise _bad_transcript('Transcript adapter must return registered snapshots')
    value = dict(source)
    for key, maximum in _IDENTITY:
        if not isinstance(value.get(key), str) or not 1 <= len(value[key]) <= maximum:
            raise _bad_transcript('Transcript identity is missing or unbounded')
    try:
        canonical = str(UUID(value['agent_id'])) == value['agent_id']
    except ValueError:
        canonical = False
    if not canonical:
        raise _bad_transcript('Transcript agent must use a registered UUID')
    if agent_id and value['agent_id'] != agent_id:
        raise DomainError('forbidden', "Transcript adapter returned another agent's session")
    return value


def _content(value):
    if 'source_failure' in value:
        return None, unread_source(value)
    content = value.get('content')
    if not isinstance(content, str):
        raise _bad_transcript('Transcript content must be UTF-8 JSONL text')
    try:
        raw = content.encode('utf-8')
    except UnicodeError:
        return None, {'code': 'invalid_transcript', 'reason': 'Transcript content is not valid UTF-8 text'}
    if len(raw) > _MAX_SOURCE_BYTES:
        return None, {'code': 'invalid_transcript', 'reason': 'Selected transcript input exceeds the bounded run limit'}
    return raw, None


def _existing_items(uow, project_id):
    decisions = {row['candidate_id']: row for row in rows(uow, 'learning_decisions', project_id)}
    existing = []
    for row in rows(uow, 'learning_candidates', project_id):
        candidate, decision = row['candidate_json'], decisions.get(row['id'])
        # Engine review items and retired procedural deltas are not comparable.
        if candidate.get('engine') or candidate.get('bucket') == 'delta' or candidate.get('reconciled_into'):
            continue
        if decision is None or decision['state'] in {'open', 'accepted'}:
            existing.append({
                **candidate, **(decision['changes_json'] if decision else {}),
                'state': row.get('work_state') or (decision['state'] if decision else 'open'),
                'reviewed': decision is not None or bool(row.get('filing_json')), 'revision': row['revision']})
    return existing


def _record_of(packet, **extra):
    return {'session_id': packet['key'], 'transcript_hash': packet['hash'],
            'source_id': packet['source']['resource_id'], 'agent_id': None,
            'source_kind': packet['source']['kind'], **extra}


class LearningProgram:
    def __init__(self, models, transcripts):
        self.models, self.transcripts = models, transcripts  # transcripts(agent_id) -> iterable of source dicts

    def snapshots(self, control, agent_id=None, limit=100, seen=None, exclude=frozenset(), listed=None, only=None,
                  limit_bytes=MAX_PASS_BYTES, limits=None, source_errors=None):
        """``listed`` (dict) gets session -> (hash, size); ``only`` restricts to these sessions; ``limits`` (set) gets
        'count' or 'bytes' when a bound stopped the pass; ``source_errors`` (list) collects unreadable sources, else they raise."""
        if self.transcripts is None:
            raise DomainError('operation_unavailable', 'Project transcript adapter is not configured')
        count, total, sessions = 0, 0, set()
        limit_bytes = min(limit_bytes, MAX_PASS_BYTES)
        for source in self.transcripts(agent_id):
            control.check()
            value = _registered(source, agent_id)
            if value['agent_id'] in exclude:
                continue
            with labelled(control.service.database, 'background.learnings.snapshots'), control.service.database.read() as uow:
                profile = uow.repository('agent_profiles').get(value['agent_id'])
                if profile is None:
                    raise DomainError('forbidden', 'Transcript agent is outside the selected workspace')
                role = profile['profile_json'].get('role', {}).get('id')
                if role == 'learning-applier':
                    if agent_id:
                        raise DomainError('forbidden', 'Learning Applier chats are excluded from automatic learning')
                    continue
                if control.project_id is None:
                    value['agent_kind'] = role
            session = value['session_id']
            raw, failure = _content(value)
            digest = None if failure else hashlib.sha256(raw).hexdigest()
            if session in sessions or (not failure and value.get('transcript_hash', digest) != digest):
                raise _bad_transcript(_INCONSISTENT)
            sessions.add(session)
            selected = only is None or session in only
            if failure:
                if source_errors is None:
                    raise DomainError(failure['code'], failure['reason'])
                if selected:
                    source_errors.append({**{key: value[key] for key, _ in _IDENTITY}, **failure})
                continue
            value['transcript_hash'] = digest
            if listed is not None:
                listed[session] = (digest, len(raw))
            if (seen or {}).get(session) == digest or not selected:
                continue
            count += 1
            total += len(raw)
            bound = 'count' if count > limit else 'bytes' if total > limit_bytes else None
            if bound:
                if limits is not None:
                    limits.add(bound)
                break
            yield value

    def run(self, control, args):
        require_global(control.project_id)  # before anything reads or changes historical project learning
        project_id = control.project_id
        with labelled(control.service.database, 'background.learnings.run'), control.service.database.read() as uow:
            project_row = (uow.repository('projects').get(project_id, required=True) if project_id else
                           {'id': None, 'slug': 'Global', 'name': 'Global', 'config_json': {}})
            project = ProjectBrief(project_row, uow.repository('agent_profiles').list(limit=200),
                                   str(project_root(control.service.paths, project_row)) if project_id else '')
            scan = {row['session_id']: row for row in rows(uow, 'learning_scan_state', project_id)}
            seen = {key: row['transcript_hash'] for key, row in scan.items()
                    if sources.counted(row['state_json'], args.get('retry_failed'))}
            existing = _existing_items(uow, project_id)
            # Owner contributions of Global and every active project.
            packets = [] if args.get('agent_id') else sources.snapshots(
                uow, seen, retry_failed=bool(args.get('retry_failed')), limit=50)
        run_id, cores, processed, fresh, errors = new_id(), {}, [], [], []
        recorded, diagnostics, unread = [], [], []
        # A migrated note whose earlier progress cannot be proven is paused for reconciliation, never extracted.
        for packet in packets:
            origin = packet.get('unresolved')
            if origin:
                recorded.append(_record_of(
                    packet, status='needs_attention',
                    last_error=f"{sources.UNRESOLVED}: {origin['source_table']} {origin['source_id']}"))
                diagnostics.append({'source': packet['key'], 'stage': 'source_identity', 'reason': sources.UNRESOLVED,
                                    'project_id': packet['source']['project_id'], **origin})
        budget = args.get('max_usd', 1.0)
        model = None

        def chat(system, user, model):
            if control.spent_usd() >= budget:
                raise analysis.LearnError('Soft model budget reached; no further calls started')
            try:
                return self.models.ask(control, system, user, json_object=True, thinking=False, max_tokens=16000,
                                       model=model, empty_retries=0)
            except DomainError as exc:
                if exc.code in {'cancelled', 'timeout', 'service_stopping'}:
                    raise
                raise analysis.LearnError(exc.message) from exc

        def contributions():
            for packet in packets:
                if packet.get('unresolved'):
                    continue
                try:
                    yield sources.core(packet, project), _record_of(packet)
                except DomainError as exc:
                    errors.append({'source': packet['key'], 'error': exc.message})

        def transcripts():
            for source in self.snapshots(control, args.get('agent_id'), args.get('max_sessions', 100), seen,
                                         source_errors=unread):
                core = analysis.build_core(source, project, source['agent_id'], source['agent_kind'],
                                           source.get('subagents', []))
                core['header']['session'] = source['session_id']
                core['source'] = {key: source[key]
                                  for key in ('session_id', 'source_id', 'transcript_hash', 'agent_id')}
                yield core, core['source']

        # Alternate the two families so that neither always gets the rest of the budget.
        inputs = (entry for pair in zip_longest(contributions(), transcripts()) for entry in pair if entry is not None)
        for core, record in inputs:
            control.check()
            if control.spent_usd() >= budget or len(recorded) >= 100:
                break
            identity = record['session_id']
            items = []
            guarded = project_id is None and record.get('agent_id') is not None
            prior = scan.get(identity)
            if guarded:
                record = {**record, 'expected_scan_revision': prior['revision'] if prior else 0}
            state = prior['state_json'] if prior and prior['transcript_hash'] == record['transcript_hash'] else {}
            attempts = 1 + (state.get('attempts', 0) if state.get('status') == 'retry' else 0)

            def failed(message):
                errors.append({'source': identity, 'error': message})
                if guarded:
                    diagnostics.append({'source': identity, 'stage': 'source_failure', 'reason': message,
                                        'proposals': items})
                    recorded.append({**record, 'status': 'needs_attention' if attempts >= 3 else 'retry',
                                     'attempts': attempts, 'last_error': message[:2000]})

            if len(core['markdown']) > 200000:
                failed('Pruned core exceeds the extraction limit')
                continue
            cores[identity] = core
            if core.get('stats', {}).get('owner_messages') == 0:  # nothing to extract evidence from
                processed.append(record)
                recorded.append(record)
                continue
            if model is None and self.models.factory:
                try:
                    model = self.models.factory(project_id).config.model
                except ProviderError as exc:
                    raise DomainError(exc.code, str(exc)) from exc
            try:
                rejected = []
                items, _, issues = analysis.extract(core, project, run_id, model=model, passes=args.get('passes', 3),
                                                    chat=chat, diagnostics=rejected)
                diagnostics.extend({'source': identity, **entry} for entry in rejected)
                if not guarded:
                    issues = [*issues, *[f"pass {entry.get('pass')} item {entry.get('item')}: {entry.get('reason')}"
                                         for entry in rejected if entry.get('stage') == 'evidence']]
                elif issues:
                    failed('; '.join(issues))
                    continue
                else:
                    items, reviewed = verification.verify(items, core, model, chat=chat)
                    diagnostics.extend({'source': identity, **entry} for entry in reviewed)
            except analysis.LearnError as exc:
                failed(str(exc))
                continue
            # Only factual Context is kept; procedural deltas belong to Overseer.
            from qorqut.domains.learnings import legacy
            fresh.extend(legacy.context_only_items(items))
            errors.extend({'source': identity, 'error': issue} for issue in issues)
            # Partial or invalid extraction stays unrecorded, so it is retried.
            if not issues:
                processed.append(record)
                recorded.append({**record, 'status': 'complete', 'attempts': attempts} if guarded else record)
            if len(fresh) >= 1800:
                break
        # Unreadable sources get no scan state, so the next run is offered them again.
        for failure in unread:
            errors.append({'source': failure['session_id'], 'error': f"{failure['code']}: {failure['reason']}"})
            diagnostics.append({
                'source': failure['session_id'], 'stage': 'source_failure', 'reason': failure['reason'],
                **{key: value for key, value in failure.items() if key not in {'session_id', 'reason'}}})
        evidence, stats = [], {'merged': 0, 'duplicates': 0, 'contradictions': 0, 'ignored': 0}
        if fresh or args.get('supersession_mode'):
            try:
                fresh, evidence, stats, _ = analysis.dedup(
                    fresh, existing, project, run_id, model=model, chat=chat,
                    supersession_mode=args.get('supersession_mode'))
            except analysis.LearnError as exc:
                errors.append({'error': 'Dedup skipped: ' + str(exc)})
        partial = bool(errors or any(isinstance(entry, dict) and entry.get('stage') in {'evidence', 'source_failure'}
                                     for entry in diagnostics))
        status = 'complete'
        if partial:
            status = 'completed_with_warnings' if processed or fresh else 'failed'
        states = {key: row['state_json'] for key, row in scan.items()}
        states.update({record['session_id']: record for record in recorded})
        run = {
            'id': run_id, 'cores': cores, 'started': control.job['created_at'], 'finished': utc_now(),
            'supersession_mode': args.get('supersession_mode'), 'processed': len(processed),
            'processed_by_source': {kind: sum(entry.get('source_kind', 'transcript') == kind for entry in processed)
                                    for kind in ('transcript', *sources.KINDS)},
            'items': len(fresh), 'dedup': stats, 'errors': errors, 'diagnostics': diagnostics, 'partial': partial,
            'status': status, 'source_states': recorded,
            'paused_sources': [entry for entry in states.values() if entry.get('status') == 'needs_attention'],
            'cost_usd': control.spent_usd(), 'max_usd': budget, 'job_id': control.job['id']}
        failure = None
        if errors and not processed and not fresh:
            failure = DomainError('learning_extraction_failed', 'No changed source completed extraction').to_dict()
        return ProgramResult(
            outputs=({'operation': 'learnings_record_batch',
                      'arguments': {'items': fresh, 'evidence': evidence, 'processed': recorded, 'run': run}},),
            data={key: value for key, value in run.items() if key != 'cores'}, cost_usd=run['cost_usd'],
            completion_error=failure)
