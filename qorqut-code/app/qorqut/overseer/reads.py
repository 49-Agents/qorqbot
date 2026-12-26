import json

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut.management.identity import installation_owner
from qorqut.native_chat import store
from qorqut_agentic.errors import AgenticError
from qorqut_agentic.overseer.views import Views
from qorqut_operations.contracts import DomainError

from .access import OwnerEvidenceAccess
from .archive import PrivateArchive
from .common import admit, listing, one, read_cursor, refuse, scoped, write_cursor
from .evidence import host_provider
from .retention_access import RetentionEventAccess

TARGETS = 'delta_id', 'delta_revision', 'application_id', 'plan_revision', 'batch_id'
HOST_PATHS = 'worktree_path', 'state_path'


def _pick(record, *keys):
    return {key: record[key] for key in keys}


def _finish(page, items, gaps):
    page.update(items=items, gaps=gaps)
    if gaps:
        page.update(availability='partial', complete=False)
    return page


def _shown(page, key, view):
    """The page with view(item, gaps) of each item; a refused one keeps only its key and leaves a gap."""
    items, gaps = [], []
    for item in page['items']:
        try:
            items.append(view(item, gaps))
        except DomainError as error:
            items.append({key: item[key], 'availability': 'unavailable'})
            gaps.append({'code': error.code})
    return _finish(page, items, gaps)


def _entry(row, actor, kind, text, targets, provider, source_kind, **source):
    return {'id': row['id'], 'at': row['created_at'], 'actor': dict(zip(('id', 'kind', 'label'), actor)),
            'kind': kind, 'text': text,
            'source_ref': {'provider': provider, 'kind': source_kind, 'id': row['id'], **source},
            'targets': targets, 'availability': 'available'}


def _public(value):
    if isinstance(value, dict):
        return {key: _public(item) for key, item in value.items() if key not in HOST_PATHS}
    return [_public(item) for item in value] if isinstance(value, list) else value


class OverseerReads:
    def __init__(self, runtime, context):
        self.runtime, self.context = runtime, context
        with runtime.database.read() as uow:
            ctx = runtime.application.current_context(context, uow)
            refuse(ctx.principal_kind != 'human' or ctx.principal_id != installation_owner(uow)
                   or ctx.source not in ('dashboard', 'worker'),
                   'forbidden', 'The current installation owner is required')
        self.views, self.overseer = Views(runtime.agentic_layer), runtime.agentic_layer.overseer
        self.gate = OwnerEvidenceAccess(runtime, context)

    def _delta(self, identity, revision=None):
        delta = self.overseer.deltas.get(identity, revision=revision)
        self.gate.proposals(delta)
        return delta

    def _application(self, identity, **options):
        application = self.overseer.applications.get(identity, **options)
        return application, self._delta(application['delta_id'])

    def overview(self):
        with self.runtime.database.read() as uow:
            holder = active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)
            session = store.latest_session(uow.connection, holder) if holder else None
            codes = [row[0] for row in uow.connection.execute(
                "SELECT DISTINCT gap_code FROM overseer_retention_events WHERE state='pending' AND gap_code IS NOT NULL "
                'ORDER BY gap_code LIMIT 20').fetchall()]
        if session is None:
            codes.insert(0, 'conversation_unavailable')
        availability, gaps = 'partial' if codes else 'available', [{'code': code} for code in codes]
        try:
            PrivateArchive(self.runtime.paths.overseer_archive, lambda ref: None)
        except (DomainError, OSError, ValueError):
            availability = 'unavailable'
            gaps.insert(0, {'code': 'overseer_storage_unavailable',
                            'detail': 'Run the explicit offline Overseer storage provisioner.'})
        batches = self.views.list_batches(limit=1)['items']
        return {'schema_version': 1, 'overseer': {
            'agent_id': holder, 'conversation_id': session['conversation_id'] if session else None},
            'latest_batch_id': batches[0]['id'] if batches else None, 'availability': availability, 'gaps': gaps}

    def batches(self, *, limit=20, cursor=None):
        page = self.views.list_batches(limit=limit, cursor=cursor)
        page['items'] = [{
            **_pick(batch, 'id', 'run_id', 'created_at'), 'item_count': len(batch['items']),
            'delta_refs': [{'id': item['delta_id'], 'revision': item['revision']} for item in batch['items']]}
            for batch in page['items']]
        return page

    def batch(self, identity):
        batch, items = self.overseer.review.get_batch(identity), []
        for item in batch['items']:
            try:
                detail, availability = self._summary(self._delta(item['delta_id'], item['revision'])), 'available'
            except (DomainError, AgenticError):
                detail, availability = None, 'unavailable'
            items.append({**_pick(item, 'delta_id', 'revision', 'ranking_reason'),
                          'detail': detail, 'availability': availability})
        return {'schema_version': 1, 'batch': batch, 'items': items, 'discussion': self.discussion('batch', identity)}

    def _input(self, binding, **displayed):
        """None when the owner cannot read the Signoff; it is actionable only for the displayed target revisions."""
        request, scope, targets = binding.get('request_ref'), binding['owner_scope'], binding['targets']
        if not request:
            return None
        result = self.runtime.signoffs.get(scoped(self.context, scope['project_id']), request['signoff_id'])
        if result.status != 'ok':
            return None
        row = result.to_dict()['data']['signoff']
        same = (all(row[key] == request[key] for key in ('proposal_revision', 'payload_hash'))
                and all(targets[key] == value for key, value in displayed.items() if value is not None))
        return {'binding_id': binding['id'], 'signoff_id': row['id'], 'review_scope': scope,
                'purpose': binding['purpose'], 'target_revision': targets['delta_revision'],
                'application_id': targets['application_id'], 'application_revision': targets.get('application_revision'),
                'plan_revision': targets['plan_revision'], **_pick(request, 'proposal_revision', 'payload_hash'),
                'status_revision': row['status_revision'], 'actionable': bool(row['actionable'] and same)}

    def _pending_reviews(self, delta_id, revision, rest):
        with self.runtime.database.read() as uow:
            return uow.connection.execute(f'''SELECT x.binding_id FROM overseer_signoffs x JOIN signoffs s
                ON s.id=x.signoff_id WHERE x.delta_id=? AND x.delta_revision=? AND x.purpose IN ('review','reopen')
                AND s.state='pending' AND s.superseded_by_id IS NULL {rest}''', (delta_id, revision)).fetchall()

    def _review_input(self, delta):
        """The one question open on this revision; it cannot be acted on once a later revision is current."""
        revision, found = delta['revision']['revision'], []
        for row in self._pending_reviews(delta['id'], revision, "AND s.category='input_request' "
                                         'ORDER BY s.created_at DESC,s.id DESC LIMIT 2'):
            binding = self.overseer.inputs.get(row['binding_id'])
            if binding['purpose'] in ('review', 'reopen'):
                found.append(self._input(binding, delta_revision=revision))
        found = [item for item in found if item is not None]
        if len(found) != 1:
            return None
        if revision != delta['current_revision']:
            found[0]['actionable'] = False
        return found[0]

    def _delta_gaps(self, delta, application, review):
        if delta['decision'] == 'accepted' and application is None:
            yield {'code': 'application_unavailable'}
        target = delta['id'], delta['revision']['revision']
        if review is None and (self.views.has_unbound_review_input(*target) or self._pending_reviews(*target, 'LIMIT 1')):
            yield {'code': 'input_request_unavailable'}

    def _summary(self, delta):
        revision, application = delta['revision'], self.views.get_delta_application(delta['id'])
        return {'id': delta['id'], 'revision': revision['revision'], 'current_revision': delta['current_revision'],
                **_pick(revision, 'summary', 'change_direction', 'scope'), **_pick(delta, 'decision', 'accepted_revision'),
                'support': revision['support_summary'], **_pick(revision, 'ranking_reason', 'uncertainties'),
                'application_id': application['id'] if application else None,
                'review_input': self._review_input(delta), 'updated_at': delta['updated_at']}

    def deltas(self, *, decision=None, limit=20, cursor=None):
        def view(delta, gaps):
            self._delta(delta['id'])
            summary = self._summary(delta)
            gaps.extend(self._delta_gaps(delta, summary['application_id'], summary['review_input']))
            return summary
        return _shown(self.views.list_deltas(decision=decision, limit=limit, cursor=cursor), 'id', view)

    def revisions(self, delta_id, *, limit=20, cursor=None):
        def view(revision, gaps):
            self._delta(delta_id, revision['revision'])
            return _pick(revision, 'revision', 'summary', 'created_at')
        self._delta(delta_id)
        return _shown(self.views.list_delta_revisions(delta_id, limit=limit, cursor=cursor), 'revision', view)

    def decisions(self, delta_id, *, limit=20, cursor=None):
        self._delta(delta_id)
        delta = self.overseer.deltas.get(delta_id, history_limit=limit, history_cursor=cursor)
        items, gaps = [], []
        for item in delta['decision_history']:
            binding = self.overseer.inputs.get(item['binding_id'])
            try:
                self._delta(delta_id, binding['targets']['delta_revision'])
                readable = self._input(binding) is not None
            except DomainError:
                readable = False
            if not readable:
                gaps.append({'code': 'forbidden'})
                continue
            record = item['response']
            answer = record['canonical']
            items.append({'binding_id': binding['id'], **_pick(binding, 'purpose', 'targets', 'request_ref'),
                          'response_ref': answer['reference'], **_pick(answer, 'selected_choice_ids', 'notes'),
                          'interpretation': record['interpretation'], 'result': item['result'],
                          'at': answer['answered_at']})
        page = listing(items, delta['history_next_cursor'], gaps)
        return {**page, 'complete': delta['history_complete'] and not gaps}

    def delta_detail(self, identity, *, revision=None):
        delta = self.overseer.deltas.get(identity, revision=revision)
        proposals = self.gate.proposals(delta)
        shown = delta['revision']
        application = self.views.get_delta_application(identity)
        if application:
            application = self._application_summary(application, self._delta(identity))
        evidence = []
        for proposal in proposals:
            for index, link in enumerate(proposal['sources']):
                source = self._source(link)
                evidence.append({'id': f'{proposal["id"]}:{index}', 'proposal_id': proposal['id'], 'source_index': index,
                                 **_pick(source, 'role', 'ref', 'availability'), 'excerpt': None})
        review = self._review_input(delta)
        actions = {'open_signoff': review, 'open_application': application, 'view_evidence': evidence, 'view_history': True}
        result = {
            'schema_version': 1, 'delta': {'id': identity, **_pick(
                shown, 'summary', 'change_direction', 'scope', 'target_refs', 'ranking_reason', 'uncertainties')},
            'revision': shown['revision'], 'current_revision': delta['current_revision'],
            'historical': shown['revision'] != delta['current_revision'], **_pick(delta, 'decision', 'accepted_revision'),
            'support': shown['support_summary'], 'proposals': proposals, 'evidence': evidence,
            'discussion': self.discussion('delta', identity), 'decision_history': self.decisions(identity),
            'versions': self.revisions(identity), 'review_input': review, 'application': application or None,
            'available_actions': [action for action, possible in actions.items() if possible]}
        gaps = list(self._delta_gaps(delta, application, review))
        return {**result, 'gaps': gaps} if gaps else result

    def evidence(self, delta_id, proposal_id, source_index, *, revision=None):
        missing = 'not_found', 'Evidence is not a member of this delta revision'
        delta = self.overseer.deltas.get(delta_id, revision=revision)
        refuse(proposal_id not in delta['revision']['proposal_ids'], *missing)
        sources = self.overseer.proposals.get(proposal_id)['sources']
        refuse(source_index >= len(sources), *missing)
        return self._source(sources[source_index])

    def _source(self, link):
        with self.runtime.database.read() as uow:
            holder = active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)
        refuse(holder is None, 'evidence_unavailable', 'Overseer identity is unavailable')
        ref, availability, content, gaps = link['ref'], 'available', None, []
        try:
            content = host_provider(self.runtime, self.context, self.gate, holder).get_source(ref)['content']
        except DomainError as error:
            ref = {key: ref.get(key) for key in ('provider', 'kind', 'record_id', 'revision', 'namespace')}
            availability, gaps = 'unavailable', [{'code': error.code}]
        return {'schema_version': 1, 'ref': ref, 'role': link['role'], 'availability': availability,
                'content': content, 'gaps': gaps}

    def _application_summary(self, application, delta):
        waiting, shown = application.get('waiting_input_ref'), None
        if isinstance(waiting, dict) and waiting.get('binding_id'):
            shown = self._input(self.overseer.inputs.get(waiting['binding_id']),
                                plan_revision=application.get('plan_revision'))
        refuse('refresh' not in application,
               'operation_unavailable', 'The application refresh projection is not installed')
        return {**_pick(application, 'id', 'delta_id'), 'summary': delta['revision']['summary'],
                **_pick(application, 'revision', 'phase', 'accepted_revision', 'plan_revision'),
                'waiting_input_ref': shown, **_pick(application, 'merge', 'checks', 'refresh', 'external_tasks'),
                'outcome': application.get('outcome')}

    def applications(self, *, queue=None, delta_id=None, limit=20, cursor=None):
        if delta_id is not None:
            self._delta(delta_id)
        page = self.views.list_applications(queue=queue, delta_id=delta_id, limit=limit, cursor=cursor)
        return _shown(page, 'id', lambda application, gaps:
                      self._application_summary(application, self._delta(application['delta_id'])))

    def application_detail(self, identity, *, plan_revision=None):
        application, delta = self._application(identity, plan_revision=plan_revision)
        plan, current = application['plan'], application['plan_revision']
        if plan is not None:
            self._delta(application['delta_id'], plan['delta_revision'])
        displayed = plan['revision'] if plan else None
        historical = displayed is not None and displayed != current
        summary = self._application_summary(application, delta)
        waiting = summary['waiting_input_ref']
        if historical and waiting:
            waiting['actionable'] = False
        return {'schema_version': 1, 'application': summary, 'plan': plan, 'displayed_plan_revision': displayed,
                'current_plan_revision': current, 'historical': historical, 'plan_history': self.plans(identity),
                'events': self.events(identity), 'discussion': self.discussion('application', identity),
                'waiting_input': waiting, 'available_actions': ['open_signoff'] if waiting else []}

    def plans(self, application_id, *, limit=20, cursor=None):
        def view(plan, gaps):
            self._delta(application['delta_id'], plan['delta_revision'])
            return _pick(plan, 'revision', 'delta_revision', 'intended_outcome', 'created_at')
        application, _ = self._application(application_id)
        return _shown(self.views.list_application_plans(application_id, limit=limit, cursor=cursor), 'revision', view)

    def events(self, application_id, *, limit=20, cursor=None):
        self._application(application_id)
        page, items, gaps = self.views.list_application_events(application_id, limit=limit, cursor=cursor), [], []
        for event in page['items']:
            record = event.get('record')
            if not isinstance(record, dict) or not all(isinstance(text, str) and text for text in (
                    event.get('id'), event.get('created_at'), record.get('type'))):
                gaps.append({'code': 'event_metadata_unavailable'})
                continue
            parts = [record, *(record.get(name) for name in ('execution', 'check_run', 'required_input'))]
            revisions = [part.get('plan_revision') for part in parts if isinstance(part, dict)]
            if record['type'] == 'external_task_linked' and isinstance(record.get('task'), dict):
                revisions.append(record['task'].get('linked_plan_revision'))
            named = {revision for revision in revisions if type(revision) is int and revision > 0}
            items.append({'id': event['id'], 'at': event['created_at'], 'kind': record['type'],
                          'plan_revision': named.pop() if len(named) == 1 else None,
                          'data': _public({key: value for key, value in record.items() if key != 'path'}),
                          'availability': 'available'})
        return _finish(page, items, gaps)

    def discussion(self, kind, identity, *, limit=20, cursor=None):
        """kind is delta, application or batch."""
        if kind == 'batch':
            self.overseer.review.get_batch(identity)
        else:
            (self._delta if kind == 'delta' else self._application)(identity)
        after = {'at': '', 'note_id': ''}
        if cursor is not None:
            after = read_cursor(cursor, lambda value: (
                (value.get('kind'), value.get('id')) == (kind, identity)
                and all(isinstance(value.get(key), str) for key in ('at', 'note_id'))), 'Invalid discussion cursor')
        entries, gaps = [], []
        with self.runtime.database.read() as uow:
            # The notes of a linked Signoff and of the amendments its retention events name.
            rows = uow.connection.execute(f'''SELECT * FROM (
                SELECT n.id,n.created_at,n.signoff_id,n.created_by,x.review_project_id,
                    {','.join('x.' + name for name in TARGETS)},NULL AS material_key
                FROM overseer_signoffs x JOIN signoff_notes n ON n.signoff_id=x.signoff_id OR n.signoff_id IN (
                    SELECT json_extract(e.source_json,'$.signoff_id') FROM overseer_retention_events e
                    WHERE e.kind='signoff' AND json_extract(e.source_json,'$.binding_id')=x.binding_id)
                WHERE x.{kind}_id=:id
                UNION ALL
                SELECT entry_id,occurred_at,{'NULL,' * 8}MIN(material_key) FROM overseer_retained_links
                WHERE target_kind=:kind AND target_id=:id GROUP BY entry_id,occurred_at
                ) WHERE (created_at,id)>(:at,:note) ORDER BY created_at,id LIMIT :most''', {
                'id': identity, 'kind': kind, 'at': after['at'], 'note': after['note_id'], 'most': limit + 1}).fetchall()
            more, rows = len(rows) > limit, rows[:limit]
            for row in rows:
                retained = row['material_key'] is not None
                try:
                    entries.append(self._retained(row, uow, kind, identity) if retained else self._note(row, uow))
                except ((DomainError, OSError, ValueError) if retained else DomainError) as error:
                    gaps.append({'code': getattr(error, 'code', 'evidence_unavailable')})
        following = write_cursor({'kind': kind, 'id': identity, 'at': rows[-1]['created_at'],
                                  'note_id': rows[-1]['id']}) if more else None
        return listing(entries, following, gaps)

    def _retained(self, row, uow, kind, identity):
        def authorize(ref):
            event.authorize_source(ref)
            self.gate.authorize_source(ref)

        def shows(record):
            return (record.get('entry_id') == row['id'] and record.get('actor_kind') == 'agent'
                    and any((ref.get('type'), ref.get('id')) == (kind, identity) for ref in record.get('references', []))
                    or record.get('kind') == 'task_message' and record.get('message', {}).get('id') == row['id'])
        saved = one(uow, 'SELECT event_key,material_ref_json,targets_json FROM overseer_retained_materials '
                         'WHERE material_key=?', row['material_key'])
        refuse(saved is None, 'evidence_unavailable', 'Retained presentation is unavailable')
        event = RetentionEventAccess(self.runtime, saved['event_key'])
        material = PrivateArchive(self.runtime.paths.overseer_archive, authorize, self.gate.authorize_retention
                                  ).get_retention(json.loads(saved['material_ref_json']))
        found = [record for record in material['records'] if shows(record)]
        refuse(len(found) != 1, 'evidence_unavailable', 'The linked presentation is inconsistent')
        record, column = found[0], kind + '_id'
        if record.get('kind') != 'task_message':
            return _entry(row, (material['run_ref']['agent_id'], 'agent', 'Overseer'), 'presentation', record['text'],
                          {**dict.fromkeys(TARGETS), column: identity}, 'qorqut', 'retained_entry')
        targets, message = json.loads(saved['targets_json']), record['message']
        refuse(len(targets) != 1 or targets[0].get(column) != identity,
               'evidence_unavailable', 'The linked Task target is inconsistent')
        kind, author = message['kind'], message.get('author_kind')
        actor = 'system' if kind == 'system' else author if author in ('human', 'agent') else 'unknown'
        return _entry(row, (message['author_id'], actor, message.get('created_by_name')),
                      'comment' if kind == 'comment' else 'message', message['body'], targets[0],
                      'operations', 'task_message', task_id=record['task_id'])

    def _note(self, row, uow):
        signoff_id, project = row['signoff_id'], row['review_project_id']
        ctx = scoped(self.context, project)
        admit(self.runtime, ctx, uow, 'signoffs_notes_list', project)
        _, signoff = self.runtime.signoffs.notes.context(ctx, {'signoff_id': signoff_id}, uow)
        note = one(uow, '''SELECT n.body,p.kind,p.display_name FROM signoff_notes n JOIN principals p ON p.id=n.created_by
            WHERE n.id=? AND n.signoff_id=?''', row['id'], signoff_id)
        refuse(note is None, 'evidence_unavailable', 'Signoff note is unavailable')
        actor = note['kind'] if note['kind'] in ('human', 'agent', 'system') else 'unknown'
        decided = (signoff['decision_json'] or {}).get('message_id') == row['id']
        return _entry(row, (row['created_by'], actor, note['display_name']), 'decision' if decided else 'comment',
                      note['body'], _pick(row, *TARGETS), 'operations', 'signoff_note', signoff_id=signoff_id)
