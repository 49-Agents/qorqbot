from dataclasses import replace
from functools import partial
import json
import time
from types import SimpleNamespace

from qorqut_docs_versioning import HistoryStore, NotFound
from qorqut_operations.application.plans import page_position
from qorqut_operations.contracts import DomainError, InvocationOptions, plain, utc_now
from qorqut_operations.tasks.relocation import moved_location

from .common import locate, namespace_of, one, refuse, scoped, space_of
from .journal import entry_signature, episode_id
from .provenance import canonical, content_hash, native_event_id

MAX_PAGE_NOTES = 20
MAX_HISTORY_REVISIONS = 100
MAX_SIGNOFF_CHAIN = 8
OPERATIONS = {'tasks_list', 'tasks_get', 'tasks_thread_get', 'actions_list', 'actions_get', 'actions_thread_get',
              'signoffs_list', 'signoffs_get', 'signoffs_notes_list'}

_TASKS, _AGENTS = '(SELECT value FROM json_each(:tasks))', '(SELECT value FROM json_each(:agents))'
# kind, table, project column, condition for selected Tasks (None: such a selection has none), for selected agents
_ROUTES = (
    ('action', 'action_logs', 'project_id', f"json_extract(refs_json,'$.task') IN {_TASKS}",
     f'(performed_by IN {_AGENTS} OR recorded_by IN {_AGENTS})'),
    ('document', 'documents', 'project_id', None, f'owning_agent_id IN {_AGENTS}'),
    ('signoff', 'signoffs', 'review_project_id',
     "EXISTS (SELECT 1 FROM json_each(expected_targets_json) t WHERE json_extract(t.value,'$.resource.resource_type')='tasks' "
     f"AND json_extract(t.value,'$.resource.resource_id') IN {_TASKS})",
     f'(proposer_agent_id IN {_AGENTS} OR proposer_principal_id IN {_AGENTS})'),
    ('task', 'tasks', 'project_id', f'id IN {_TASKS}',
     f'(created_by IN {_AGENTS} OR EXISTS (SELECT 1 FROM thread_messages m WHERE m.project_id IS tasks.project_id '
     f"AND m.item_type='task' AND m.item_id=tasks.id AND (m.author_id IN {_AGENTS} OR m.recorder_id IN {_AGENTS})))"),
)
# kind -> read operation, name of its list, name of its next cursor, argument that takes the cursor
_NOTES = {'task': ('tasks_thread_get', 'notes', 'next_cursor', 'cursor'),
          'action': ('actions_thread_get', 'messages', 'next_cursor', 'cursor'),
          'signoff': ('signoffs_notes_list', 'notes', 'next_before', 'before')}
# type of a referenced item -> two principals it may come from, its id and its project
_ORIGINS = {'task': 'SELECT created_by,NULL,id,project_id FROM tasks WHERE project_id IS :project AND id=:id',
            'action': 'SELECT recorded_by,performed_by,id,project_id FROM action_logs WHERE project_id IS :project AND id=:id',
            'signoff': 'SELECT proposer_agent_id,proposer_principal_id,id,review_project_id FROM signoffs WHERE id=:id'}
_RESOURCES = {'tasks': 'task', 'documents': 'document', 'action_logs': 'action', 'signoffs': 'signoff',
              'agent_profiles': 'agent'}


class _Part:
    def __init__(self, scanner, scope, namespace, kind, identity, part):
        self.journal, self.scope = scanner.journal, scope
        self.key = canonical([scanner.context.principal_id, namespace, part, identity])
        self.origin = {'namespace': dict(namespace), 'kind': kind, 'identity': identity}
        state = self.journal.source_state(scope, self.key)
        running = state is not None and state['status'] == 'continuing'
        self.position, self.bound = (state['position'], state['bound']) if running else (None, None)
        self.settled = state if state and not running and state['pass'] is not None else None

    def save(self, position, *, done, bound=None):
        self.journal.save_source(self.scope, self.key, 'complete' if done else 'continuing', position, bound, self.origin)

    def block(self, position, bound, gap):
        self.journal.save_source(self.scope, self.key, 'blocked', position, bound, self.origin, gap)


def blocked_gap(origin, part, code, reason, **detail):
    kind, identity = origin['kind'], origin['identity']
    return {'code': code, 'state': 'blocked', 'reason': reason, 'source': {
        'provider': 'native_archive' if kind == 'transcript' else 'operations', 'kind': kind,
        'namespace': origin['namespace'], 'record_id': canonical(identity) if kind == 'transcript' else identity,
        'part': part, **detail}}


def _scope(namespace):
    project = namespace['project_id']
    return {'description': 'Project ' + project if project else 'Global', 'project_ids': [project] if project else [],
            **{key: [] for key in ('work_types', 'workflow_refs', 'conditions', 'exceptions')}}


class HostScanner:
    """Finds sources by their routing columns and reads bodies only through the ordinary, authorized readers.

    Installed input adapters are handed this object as the first argument of evidence(). They may use its
    names readers, _ops and _locator, and _authorize and _excluded of its journal."""

    _locator = staticmethod(locate)

    def __init__(self, runtime, context, access, journal):
        self.runtime, self.context, self.access, self.journal = runtime, context, access, journal
        self.readers = SimpleNamespace(transcript=self._archived_transcript, document_revision=self._document_revision)

    def expired(self):
        return self.journal.deadline is not None and time.monotonic() >= self.journal.deadline

    def routing_bounds(self, uow):
        """Where each routing table ends now: later rows sort anywhere among the ids and belong to a later pass."""
        tables = [route[1] for route in _ROUTES] + ['native_captures']
        return {'rowid': {table: one(uow, f'SELECT MAX(rowid) FROM {table}')[0] or 0 for table in tables}, 'at': utc_now()}

    def keys(self, selection, uow, after, bounds, limit):
        """Up to limit + 1 ordered (key, namespace, kind, identity) after the key, within the bounds of the pass."""
        tasks, agents = selection.get('task_ids', []), selection.get('agent_ids', [])
        old = after or ('', '', '')
        found = []
        for namespace in sorted(selection['namespaces'], key=canonical):
            name, project = canonical(namespace), namespace['project_id']
            params = {'project': project, 'tasks': json.dumps(tasks), 'agents': json.dumps(agents), 'at': bounds['at']}

            def fetch(kind, table, sql, condition, order, **more):
                rows = uow.connection.execute(
                    f'{sql}{condition} AND {table}.rowid<=:rowid AND {table}.created_at<=:at ORDER BY {order} LIMIT :limit',
                    {**params, **more, 'rowid': bounds['rowid'][table], 'limit': limit + 1 - len(found)})
                for row in rows.fetchall():
                    identity = list(row) if kind == 'transcript' else row[0]
                    found.append(([name, kind, identity], namespace, kind, identity))
            for kind, table, column, of_tasks, of_agents in _ROUTES:
                if tasks and of_tasks is None or (name, kind) < (old[0], old[1]):
                    continue
                fetch(kind, table, f'SELECT id FROM {table} WHERE {column} IS :project AND id>:after',
                      (f' AND {of_tasks}' if tasks else '') + (f' AND {of_agents}' if agents else ''), 'id',
                      after=old[2] if (name, kind) == (old[0], old[1]) else '')
            if not tasks and project is None and (name, 'transcript') >= (old[0], old[1]):
                position = old[2] if (name, 'transcript') == (old[0], old[1]) else ['', '', '']
                refuse(not isinstance(position, list) or len(position) != 3,
                       'validation_error', 'Invalid transcript enumeration cursor')
                columns = 'native_captures.agent_id,native_captures.provider,native_captures.conversation_id'
                fetch('transcript', 'native_captures', f'SELECT {columns} FROM native_captures JOIN agent_profiles p '
                      'ON p.agent_id=native_captures.agent_id WHERE native_captures.receipt_id IS NOT NULL '
                      f'AND native_captures.captured_length>0 AND ({columns})>(:agent,:provider,:conversation)',
                      f' AND native_captures.agent_id IN {_AGENTS}' if agents else '', columns,
                      agent=position[0], provider=position[1], conversation=position[2])
            if len(found) > limit:
                break
        return found

    def origin_excluded(self, ref):
        """Whether a Task was created by the Overseer, or a Signoff descends from one of its own questions."""
        kind = ref.get('kind')
        if ref.get('provider') != 'operations':
            return False
        if kind in ('signoff', 'signoff_note', 'signoff_response', 'execution_outcome'):
            with self.runtime.database.read() as uow:
                return self._review_signoff(ref.get('locator', {}).get('signoff_id') or ref.get('record_id'), uow)
        if kind != 'task':
            return False
        namespace, task_id = ref.get('namespace') or {}, ref.get('record_id')
        refuse(namespace.get('kind') not in {'global', 'project'} or not task_id,
               'evidence_unavailable', 'Task ancestry is unavailable')
        self.access.authorize_source(ref)
        with self.runtime.database.read() as uow:
            creator = self._creator(namespace.get('project_id'), task_id, uow)
        refuse(creator is None, 'evidence_unavailable', 'Task ancestry is unavailable')
        return creator[0] in self.journal.overseer_ids

    @staticmethod
    def _creator(project, task_id, uow):
        return one(uow, 'SELECT created_by FROM tasks WHERE project_id IS ? AND id=?', project, task_id)

    @staticmethod
    def _review_signoff(identity, uow):
        return one(uow, '''WITH RECURSIVE ancestry(id) AS (SELECT ? UNION SELECT s.supersedes_id FROM signoffs s
            JOIN ancestry a ON s.id=a.id WHERE s.supersedes_id IS NOT NULL)
            SELECT 1 FROM ancestry a JOIN overseer_signoffs x ON x.signoff_id=a.id LIMIT 1''', identity) is not None

    def _readable(self, ref):
        try:
            self.access.authorize_source(ref)
            return True
        except DomainError:
            return False

    def _read(self, operation, arguments, ref, uow):
        namespace = ref['namespace']
        if operation.startswith('signoffs_') and namespace['kind'] == 'global':
            arguments = {**arguments, 'scope': 'global'}
        return self._ops(namespace).read(operation, arguments, ref, uow)

    def _ops(self, namespace):
        return SimpleNamespace(read=partial(self._read_as, scoped(self.context, namespace['project_id'])))

    def _read_as(self, context, operation, arguments, source_ref, uow):
        refuse(operation not in OPERATIONS, 'validation_error', 'Unsupported experience source operation')
        app = self.runtime.application
        self.access.authorize_source(source_ref)
        descriptor = app.registry.get(operation)
        refuse(descriptor.effect_kind != 'read' or descriptor.transport_only,
               'operation_unavailable', 'Experience source is not an ordinary read')
        arguments = app.registry.bind_arguments(operation, dict(arguments))
        options = InvocationOptions()
        ctx = app._options_context(app.current_context(context, uow), options)
        plugin = app.registry.required_plugin_for(operation)
        refuse(plugin and ctx.principal_kind == 'agent' and plugin not in {item.id for item in ctx.enabled_plugin_refs},
               'forbidden', 'Required source plugin is not enabled')
        space = app.namespace(ctx, descriptor, arguments)
        if space == 'global':
            ctx = scoped(ctx)
        elif space.startswith('project:') and ctx.project_id is None:
            options = replace(options, project_id=space.removeprefix('project:'))
            ctx = app._options_context(ctx, options)
        app.authorize(ctx, descriptor, (), uow, namespace=space)
        return plain(descriptor.validate_output(app.result(ctx, descriptor.read(ctx, arguments, options, uow))).data)

    def _save(self, scope, pre, content, *, revision, episode, actor_id=None, actor_kind=None, occurred_at=None,
              producer_id=None, original_refs=(), event_id=None, relations=(), gaps=(), before=None, after=False,
              provenance=None, archive=None, own=False):
        """Capture one exact revision; after marks a change, whose after_ref is the revision itself."""
        exact = {
            'provider': pre['provider'], 'kind': pre['kind'], 'record_id': pre['record_id'], 'revision': revision,
            'content_hash': content_hash(content), 'origin_event_id': event_id, 'episode_id': episode,
            'actor_id': actor_id, 'actor_kind': actor_kind, 'occurred_at': occurred_at, 'locator': pre['locator'],
            'scope': _scope(pre['namespace']), 'namespace': pre['namespace'],
            'provenance': {'producer_id': producer_id, 'original_refs': list(original_refs),
                           'overseer_origin': own or producer_id in self.journal.overseer_ids,
                           'independence': 'known_origin' if event_id else 'unknown', **(provenance or {})},
            'availability': 'available'}
        exact.update({**({'before_ref': before} if before is not None else {}),
                      **({'after_ref': dict(exact)} if after else {})})
        if archive is not None:
            saved = self.journal.reusable_entry(exact)
            if saved is None:
                exact['revision'] = 'entry-sha256:' + content_hash(entry_signature(exact))
            else:
                self._check_entry(saved['locator'], archive)
                exact = saved
        return self.journal.observe(scope, canonical([pre['namespace'], pre['kind'], pre['record_id']]), exact, content,
                                    relations=relations, gaps=gaps)

    @staticmethod
    def _check_entry(locator, archive):
        try:
            receipt = archive.load_receipt(locator['receipt_id'])
            position, length = locator['position'], locator['length']
            if (any(getattr(receipt, key) != locator[key] for key in ('agent_id', 'provider', 'conversation_id', 'archive_id'))
                    or position + length > receipt.record_boundary
                    or len(archive.read_raw(receipt, offset=position, limit=length).data) != length):
                raise ValueError('saved entry is outside its receipt')
        except Exception as exc:
            raise DomainError('evidence_unavailable', 'Earlier transcript evidence cannot be verified') from exc

    def capture(self, scope, namespace, kind, identity, uow):
        if kind == 'signoff':
            return self._signoff(scope, namespace, identity, uow)[1]
        # Compared, not looked up: a saved kind of any other type is read as a transcript.
        read = (self._task if kind == 'task' else self._action if kind == 'action' else
                self._document if kind == 'document' else self._transcript)
        return read(scope, namespace, identity, uow)

    def block_source(self, scope, namespace, kind, identity, error):
        source = _Part(self, scope, namespace, kind, identity, kind)
        gap = blocked_gap(source.origin, 'source', error.code, error.message[:200])
        for key, state in self.journal.sources(scope, 'continuing'):
            if state['origin'] == source.origin:
                self.journal.save_source(scope, key, 'blocked', state['position'], state['bound'], source.origin, gap)
        source.block(None, None, gap)

    def _admit_notes(self, namespace, identity, kind, uow, cursor=None):
        """Authorize a page of notes, and the one after it, before any body is read."""
        if kind == 'signoff':
            rows = uow.connection.execute(
                'SELECT id FROM signoff_notes WHERE signoff_id=? AND sequence<? ORDER BY sequence DESC LIMIT ?',
                (identity, cursor or 2**63 - 1, MAX_PAGE_NOTES + 1))
            part, name = 'signoff_note', 'note_id'
        else:
            item_id, project = identity, namespace['project_id']
            if kind == 'action':
                action = one(uow, 'SELECT id,project_id FROM action_logs WHERE id=?', identity)
                refuse(action is None, 'evidence_unavailable', 'Action is unavailable')
                item_id, project = action
            _, after = page_position({'item_id': item_id, 'principal_id': self.context.principal_id, 'limit': MAX_PAGE_NOTES,
                                      'kinds': ['comment', 'system'], **({'cursor': cursor} if cursor else {})},
                                     project, _NOTES[kind][0])
            rows = uow.connection.execute(
                'SELECT id FROM thread_messages WHERE project_id IS ? AND item_type=? AND item_id=?'
                + (' AND (created_at,id)<(?,?)' if after else '') + ' ORDER BY created_at DESC,id DESC LIMIT ?',
                (project, kind, item_id, *(after or ()), MAX_PAGE_NOTES + 1))
            part, name = kind + '_message', 'message_id'
        for note_id, in rows:
            self.access.authorize_source(locate(namespace, part, note_id, **{kind + '_id': identity, name: note_id}))

    def _notes(self, scope, pre, part, episode, uow, bound=None):
        """Capture the next page of notes, newest first; returns (gap of an unfinished thread, gap of unclear origins)."""
        namespace, kind, identity = pre['namespace'], pre['kind'], pre['record_id']
        operation, listed, following, argument = _NOTES[kind]
        cursor, unresolved = part.position, False
        self._admit_notes(namespace, identity, kind, uow, cursor)
        page = self._read(operation, {kind + '_id': identity, 'limit': MAX_PAGE_NOTES,
                                      **({argument: cursor} if cursor else {})}, pre, uow)
        for note in page[listed]:
            status, originals = self._mirror_status(note, uow, namespace)
            if status != 'clear':
                unresolved |= status == 'unknown'
                continue
            note_id = note['id']
            if kind == 'signoff':
                ref = locate(namespace, 'signoff_note', note_id, signoff_id=identity, note_id=note_id)
                author = producer = note.get('created_by')
                event_id = note_id
            else:
                ref = locate(namespace, kind + '_message', note_id, **{kind + '_id': identity, 'message_id': note_id})
                author, producer = note.get('author_id'), note.get('recorder_id')
                attribution = note.get('attribution') or {}
                source = attribution.get('source')
                event_id = note_id if attribution.get('kind') in ('self', 'system') else None
                if isinstance(source, dict):
                    originals = [source, *originals]
                    native = [source.get(key) for key in ('provider', 'session_id', 'message_id')]
                    if all(native):
                        event_id = native_event_id(*native)
            self.access.authorize_source(ref)
            self._save(scope, ref, note, revision='1', episode=episode, actor_id=author, actor_kind=note.get('author_kind'),
                       occurred_at=note.get('created_at'), producer_id=producer, original_refs=originals,
                       event_id=event_id, relations=note.get('refs', []))
        cursor = page.get(following)
        part.save(cursor, done=not cursor, bound=bound)
        name = 'signoff_notes' if kind == 'signoff' else kind + '_thread'
        return ([{'code': name + '_continuation_pending'}] if cursor else [],
                [{'code': 'unresolved_provenance'}] if unresolved else [])

    def _mirror_status(self, note, uow, namespace):
        """('clear', the readable sources a note names), ('excluded', []) for the Overseer's own, or ('unknown', [])."""
        originals, own = [], self.journal.overseer_ids
        source = (note.get('attribution') or {}).get('source')
        if isinstance(source, dict) and source.get('provider') and source.get('session_id'):
            engine, conversation = source['provider'], source['session_id']
            agents = [row[0] for row in uow.connection.execute(
                'SELECT c.agent_id FROM native_captures c JOIN agent_profiles p ON p.agent_id=c.agent_id '
                'WHERE c.provider=? AND c.conversation_id=?', (engine, conversation))]
            if own.intersection(agents):
                return 'excluded', []
            if len(agents) != 1:
                return 'unknown', []
            originals.append(locate(namespace_of(None), 'transcript', canonical([agents[0], engine, conversation]),
                                    agent_id=agents[0], provider=engine, conversation_id=conversation))
            if not self._readable(originals[-1]):
                return 'unknown', []
        for ref in note.get('refs', []):
            if not isinstance(ref, dict) or ref.get('unavailable'):
                return 'unknown', []
            kind, identity, project = ref.get('type'), ref.get('id'), None
            if kind == 'agent':
                creators = [identity]
            elif kind in [*_ORIGINS]:  # a list, so that a type that cannot be hashed is skipped like an unknown one
                row = uow.connection.execute(_ORIGINS[kind], {'project': namespace['project_id'], 'id': identity}).fetchone()
                if row is None:
                    return 'unknown', []
                *creators, identity, project = row
            else:
                continue
            if own.intersection(creators) or kind == 'signoff' and self._review_signoff(identity, uow):
                return 'excluded', []
            originals.append(locate(namespace_of(project), kind, identity, **{kind + '_id': identity}))
            if not self._readable(originals[-1]):
                return 'unknown', []
        return 'clear', originals

    # The head of a Task or Signoff is captured once per pass, before its notes; while they are paged through, its
    # later changes belong to a later pass.

    def _task(self, scope, namespace, identity, uow):
        pre = locate(namespace, 'task', identity, task_id=identity)
        self.access.authorize_source(pre)
        part = _Part(self, scope, namespace, 'task', identity, 'task_thread')
        if part.settled:
            return []
        episode, bound, gaps = episode_id(namespace, 'task', identity), part.bound, []
        if 'revision' not in (bound or {}):
            self._admit_notes(namespace, identity, 'task', uow)
            item = self._read('tasks_get', {'task_id': identity}, pre, uow)['task']
            item.pop('notes_next_cursor', None)
            item.pop('notes', None)
            creator, parent = item.get('created_by'), item.get('parent_id')
            self._save(scope, pre, item, revision=str(item['revision']), episode=episode, occurred_at=item.get('updated_at'),
                       producer_id=creator, relations=[{'kind': 'parent_task', 'record_id': parent}] if parent else [],
                       gaps=[{'code': 'task_edit_history_unavailable'}])
            if creator in self.journal.overseer_ids:
                part.save(None, done=True)
                return []
            bound = {'revision': item['revision']}
            part.save(part.position, done=False, bound=bound)
            if item.get('related_tasks_next_cursor') or item.get('children_has_more'):
                gaps.append({'code': 'task_relations_truncated'})
        unfinished, unresolved = self._notes(scope, pre, part, episode, uow, bound)
        return unfinished + gaps + unresolved

    def _signoff(self, scope, namespace, identity, uow, depth=0):
        """(the captured Signoff or None, gaps)."""
        if self._review_signoff(identity, uow):
            return None, []
        pre = locate(namespace, 'signoff', identity, signoff_id=identity)
        self.access.authorize_source(pre)
        part = _Part(self, scope, namespace, 'signoff', identity, 'signoff_notes')
        bound = part.settled['bound'] if part.settled else part.bound
        episode, gaps = episode_id(namespace, 'signoff', identity), []
        known = 'revision' in (bound or {})
        if part.settled or known:
            head = self.journal.captured_revision('signoff', namespace, identity, bound['revision']) if known else None
            if head is None:
                gaps.append({'code': 'signoff_admitted_head_unavailable'})
        else:
            head, item = self._signoff_head(scope, pre, episode, uow, depth, gaps)
            if item is None:
                return head, []
            bound = {'revision': item['status_revision']}
            part.save(part.position, done=False, bound=bound)
        if not part.settled:
            for found in self._notes(scope, pre, part, episode, uow, bound):
                gaps += found
        return head, gaps

    def _signoff_head(self, scope, pre, episode, uow, depth, gaps):
        """Capture the Signoff, its decision and its outcome; the item is None when it is the Overseer's own."""
        namespace, identity = pre['namespace'], pre['record_id']
        self._admit_notes(namespace, identity, 'signoff', uow)
        saved = one(uow, '''SELECT decision_json IS NOT NULL, apply_result_json IS NOT NULL,
            json_extract(decision_json,'$.message_id') FROM signoffs WHERE id=?''', identity)
        refuse(saved is None, 'evidence_unavailable', 'Signoff is unavailable')
        decided, applied, note_id = saved
        response_ref, outcome_ref = (locate(namespace, kind, identity, signoff_id=identity)
                                     for kind in ('signoff_response', 'execution_outcome'))
        if decided:
            self.access.authorize_source(response_ref)
        if note_id:
            self.access.authorize_source(locate(namespace, 'signoff_note', note_id, signoff_id=identity, note_id=note_id))
        if applied:
            self.access.authorize_source(outcome_ref)
        item = self._read('signoffs_get', {'signoff_id': identity}, pre, uow)['signoff']
        producer = item.get('proposer_agent_id') or item.get('proposer_principal_id')
        decision, outcome = item.pop('decision', None), item.pop('apply_result', None)
        relations = [{'kind': name, 'record_id': item[name]} for name in ('supersedes_id', 'superseded_by_id') if item.get(name)]
        for target in item.get('expected_targets', []):
            resource = target.get('resource', {})
            kind = resource.get('resource_type')
            if kind in {'tasks', 'documents', 'action_logs'} and resource.get('resource_id'):
                relations.append({'kind': _RESOURCES[kind], 'record_id': resource['resource_id'],
                                  'project_id': resource.get('project_id')})
        previous = None
        if item.get('supersedes_id'):
            earlier = item['supersedes_id']
            try:
                self.access.authorize_source(locate(namespace, 'signoff', earlier, signoff_id=earlier))
                if depth >= MAX_SIGNOFF_CHAIN:
                    gaps.append({'code': 'signoff_chain_truncated'})
                else:
                    previous, found = self._signoff(scope, namespace, earlier, uow, depth + 1)
                    gaps += found
                    if previous is None:
                        gaps.append({'code': 'signoff_before_unavailable'})
            except DomainError:
                gaps.append({'code': 'signoff_before_forbidden'})
        # A preview that is null ends the scan here, before this Signoff is stored.
        author = (item.get('preview', {}).get('owner_edit') or {}).get('by') or item.get('proposer_principal_id')
        version = {'revision': str(item['status_revision']), 'episode': episode}
        head = self._save(scope, pre, item, **version, actor_id=author, actor_kind=self._principal_kind(author, uow),
                          occurred_at=item.get('created_at'), producer_id=producer, event_id=identity,
                          relations=relations, gaps=gaps, before=previous, after=previous is not None)
        if producer in self.journal.overseer_ids:
            return head, None
        if decision:
            by = decision.get('by')
            self._save(scope, response_ref, decision, **version, actor_id=by, actor_kind=self._principal_kind(by, uow),
                       occurred_at=decision.get('at'), producer_id=by,
                       event_id=decision.get('message_id') or identity + ':decision')
        if outcome is not None:
            self._save(scope, outcome_ref, outcome, **version, occurred_at=item.get('applied_at'), producer_id=producer,
                       event_id=identity + ':outcome')
        return head, item

    @staticmethod
    def _principal_kind(identity, uow):
        row = one(uow, 'SELECT kind FROM principals WHERE id=?', identity) if identity else None
        return row[0] if row else None

    def _linked_task(self, namespace, task_id, uow):
        """(locator, creator, gap code) of a Task that an Action names, followed to the project it was moved to."""
        ref = locate(namespace, 'task', task_id, task_id=task_id)
        readable = self._readable(ref)
        creator = self._creator(namespace['project_id'], task_id, uow) if readable else None
        if creator is None:
            project = moved_location(uow, namespace['project_id'], task_id)
            if project is not None:
                ref = locate(namespace_of(project), 'task', task_id, task_id=task_id)
                if not self._readable(ref):
                    return None, None, 'related_source_forbidden'
                creator = self._creator(project, task_id, uow)
        if creator is None:
            return None, None, 'related_source_unavailable' if readable else 'related_source_forbidden'
        return ref, creator[0], None

    def _action(self, scope, namespace, identity, uow):
        pre = locate(namespace, 'action', identity, action_id=identity)
        self.access.authorize_source(pre)
        self._admit_notes(namespace, identity, 'action', uow)
        item = self._read('actions_get', {'action_id': identity}, pre, uow)['action']
        if (item.get('performed_by') or item.get('recorded_by') or {}).get('id') in self.journal.overseer_ids:
            return []
        episode = episode_id(namespace, 'action', identity)
        history = _Part(self, scope, namespace, 'action', identity, 'action_history')
        if history.settled is None:
            gaps, withheld = self._action_history(scope, pre, history, episode, item['revision'], uow)
        else:
            gaps, last = [], None
            if history.settled['status'] != 'blocked':
                last = self.journal.captured_revision('action_revision', namespace, identity, history.settled['position'])
            withheld = last is None or self.journal.excluded(last)
        thread = _Part(self, scope, namespace, 'action', identity, 'action_thread')
        if withheld or thread.settled:
            return gaps
        unfinished, unresolved = self._notes(scope, pre, thread, episode, uow)
        return gaps + unfinished + unresolved

    def _action_history(self, scope, pre, part, episode, newest, uow):
        """Capture the next revisions; returns (gaps, whether the discussion has to be withheld)."""
        namespace, identity = pre['namespace'], pre['record_id']
        last, maximum = part.position or 0, newest if part.bound is None else min(newest, part.bound['revision'])
        refuse(type(last) is not int or not 0 <= last <= maximum,
               'evidence_unavailable', 'Action history continuation is invalid')
        previous = self.journal.captured_revision('action_revision', namespace, identity, last) if last else None
        refuse(last and previous is None, 'evidence_unavailable', 'Prior Action history observation is unavailable')
        withheld, completed, blocked = previous is not None and self.journal.excluded(previous), last, None
        for number in range(last + 1, min(maximum, last + MAX_HISTORY_REVISIONS) + 1):
            if number > last + 1 and self.expired():
                break
            ref = locate(namespace, 'action_revision', identity, action_id=identity, revision=number)
            value = self._read('actions_get', {'action_id': identity, 'revision': number}, ref, uow)['action']
            # The reader may redact the Task reference: the routing column only shows that one is hidden.
            route = one(uow, "SELECT json_extract(snapshot_json,'$.refs.task') FROM action_revisions "
                             'WHERE action_id=? AND revision=?', identity, number)
            task_id, task, own = (value.get('refs') or {}).get('task'), None, False
            if route is None:
                blocked = 'action_revision_unavailable', 'The Action revision is unavailable', {}
            elif route[0] and task_id != route[0]:
                blocked = 'related_source_forbidden', 'The linked Task is hidden from this reader', {}
            elif task_id:
                task, creator, code = self._linked_task(namespace, task_id, uow)
                own = creator in self.journal.overseer_ids
                if code:
                    blocked = code, ('The linked Task is not readable under current grants'
                                     if code == 'related_source_forbidden' else 'The linked Task is unavailable'), {
                                         'related': {'kind': 'task', 'record_id': task_id}}
            if blocked:
                break
            if own:
                existing = self.journal.captured_revision('action_revision', namespace, identity, number)
                if existing is not None and existing['content_hash'] == content_hash(value):
                    # Captured before its Task was known to be the Overseer's: the saved reference stays as it is.
                    existing.pop('material_ref')
                    previous = self.journal.observe(scope, canonical([namespace, 'action_revision', identity]), existing, value)
                    completed, withheld = number, True
                    continue
            actor = value.get('recorded_by') or {}
            relation = {'kind': 'task', 'record_id': task_id}
            if task and task['namespace'] != namespace:
                relation['project_id'] = task['namespace']['project_id']
            previous = self._save(
                scope, ref, value, revision=str(number), episode=episode, actor_id=actor.get('id'),
                actor_kind=actor.get('kind'), occurred_at=value.get('recorded_at'), producer_id=actor.get('id'),
                event_id=f'{identity}:r{number}', relations=[relation] if task else [], original_refs=[task] if task else [],
                before=previous, after=number > 1, own=own)
            completed = number
            withheld |= self.journal.excluded(previous)
        bound = {'revision': maximum}
        if blocked:
            code, reason, detail = blocked
            part.block(completed, bound, blocked_gap(part.origin, 'history', code, reason, revision=number, **detail))
            return [{'code': code}], True
        part.save(completed, done=completed >= maximum, bound=bound)
        return [{'code': 'action_history_continuation_pending'}] if completed < maximum else [], withheld

    def _document_origin(self, namespace, identity, uow, seen):
        """Like _mirror_status, for a document and everything it was made from; its own locator comes first."""
        key, project = (canonical(namespace), identity), namespace['project_id']
        if key in seen:
            return 'clear', []
        ref = locate(namespace, 'document_revision', identity, document_id=identity)
        if len(seen) >= 100 or not self._readable(ref):
            return 'unknown', []
        seen.add(key)
        row = one(uow, 'SELECT kind,owning_agent_id,source_refs_json FROM documents WHERE id=? AND project_id IS ?',
                  identity, project)
        if row is None or row['kind'] == 'working_memory':
            return 'unknown', []
        first = one(uow, 'SELECT author_id FROM qdv_document_versions WHERE namespace=? AND document_id=? '
                         'ORDER BY version LIMIT 1', space_of(project), identity)
        if row['owning_agent_id'] in self.journal.overseer_ids or first and first[0] in self.journal.overseer_ids:
            return 'excluded', []
        originals = [ref]
        for source in json.loads(row['source_refs_json'] or '[]'):
            if not isinstance(source, dict):
                return 'unknown', []
            kind, source_id = source.get('resource_type'), source.get('resource_id')
            space = namespace_of(source.get('project_id'))
            if kind == 'documents':
                status, related = self._document_origin(space, source_id, uow, seen)
            elif kind in _RESOURCES:
                status, related = self._mirror_status({'refs': [{'type': _RESOURCES[kind], 'id': source_id}]}, uow, space)
            else:
                return 'unknown', []
            if status != 'clear':
                return status, []
            originals.extend(related)
        return 'clear', originals

    def _document(self, scope, namespace, identity, uow):
        self.access.authorize_source(locate(namespace, 'document_revision', identity, document_id=identity))
        part = _Part(self, scope, namespace, 'document', identity, 'document_history')
        if part.settled:
            return []
        project = namespace['project_id']
        row = one(uow, 'SELECT kind FROM documents WHERE id=? AND project_id IS ?', identity, project)
        refuse(row is None, 'evidence_unavailable', 'Registered document is unavailable')
        if row['kind'] == 'working_memory':
            return [{'code': 'private_working_memory_not_eligible'}]
        status, originals = self._document_origin(namespace, identity, uow, set())
        if status != 'clear':
            return [{'code': 'unresolved_provenance'}] if status == 'unknown' else []
        last, bound, space = part.position or 0, part.bound, space_of(project)
        refuse(type(last) is not int or last < 0, 'evidence_unavailable', 'Document history continuation is invalid')
        if bound is None:
            bound = {'version': one(uow, 'SELECT MAX(version) FROM qdv_document_versions WHERE namespace=? AND document_id=?',
                                    space, identity)[0] or 0}
        versions = [row[0] for row in uow.connection.execute(
            'SELECT version FROM qdv_document_versions WHERE namespace=? AND document_id=? AND version>? AND version<=? '
            'ORDER BY version LIMIT ?', (space, identity, last, bound['version'], MAX_HISTORY_REVISIONS + 1))]
        more = len(versions) > MAX_HISTORY_REVISIONS
        previous = self.journal.captured_revision('document_revision', namespace, identity, last) if last else None
        episode, gaps, completed = episode_id(namespace, 'document', identity), [], last
        for number in versions[:MAX_HISTORY_REVISIONS]:
            if completed != last and self.expired():
                more = True
                break
            if number > 1 and previous is None:
                gaps.append({'code': 'document_before_unavailable'})
            ref = locate(namespace, 'document_revision', identity, document_id=identity, version=number)
            value = self._document_revision(ref, uow)
            previous = self._save(
                scope, ref, value, revision=str(number), episode=episode, actor_id=value['actor_id'],
                occurred_at=value['occurred_at'], producer_id=value['actor_id'],
                event_id=f'document:{identity}:v{number}', original_refs=originals[1:],
                before=previous, after=number > 1)
            completed = number
        part.save(completed, done=not more, bound=bound)
        if more:
            gaps.append({'code': 'document_history_continuation_pending'})
        if not completed:
            gaps.append({'code': 'document_history_unavailable'})
        return gaps

    def _document_revision(self, ref, uow):
        self.access.authorize_source(ref)
        locator, namespace = ref.get('locator', {}), ref.get('namespace', {})
        identity, version = locator.get('document_id'), locator.get('version')
        kind, project = namespace.get('kind'), namespace.get('project_id')
        refuse(kind not in {'global', 'project'} or (project is not None if kind == 'global' else not project)
               or not isinstance(version, int) or version < 1 or not isinstance(identity, str),
               'validation_error', 'Invalid document history reference')
        row = one(uow, 'SELECT kind FROM documents WHERE id=? AND project_id IS ?', identity, project)
        refuse(row is None, 'evidence_unavailable', 'Registered document is unavailable')
        refuse(row['kind'] == 'working_memory',
               'evidence_unavailable', 'Working-memory history requires its private reader')
        try:
            saved = HistoryStore(uow.connection).get_document(space_of(project), identity, version=version)
        except NotFound as exc:
            raise DomainError('evidence_unavailable', 'Document history revision is unavailable') from exc
        return {'version': saved.version, 'content': saved.content, 'content_hash': saved.content_sha256,
                'actor_id': saved.author_id, 'occurred_at': saved.created_at, 'reason': saved.reason,
                'restored_from_version': saved.restored_from_version}

    def _archived_transcript(self, ref):
        self.access.authorize_source(ref)
        locator, transcripts = ref.get('locator', {}), self.runtime.native_chat.transcripts
        agent = locator.get('agent_id')
        for capture in transcripts.listing(agent):
            if all(capture[key] == locator.get(key) for key in ('provider', 'conversation_id', 'receipt_id')):
                return transcripts.content(agent, capture)
        raise DomainError('evidence_unavailable', 'Captured transcript receipt is unavailable')

    def _transcript_material(self, agent, provider, conversation, receipt_id, uow):
        from qorqut.native_chat import store
        profile = store.active_profile(uow.connection, agent, self.runtime.paths, any_status=True)
        refuse(profile is None, 'evidence_unavailable', 'Registered transcript agent is unavailable')
        archive = self.runtime.native_chat.indexer.archive(profile)
        try:
            receipt = archive.load_receipt(receipt_id)
        except Exception as exc:
            raise DomainError('evidence_unavailable', 'Transcript receipt is unavailable') from exc
        refuse((receipt.agent_id, receipt.provider, receipt.conversation_id) != (agent, provider, conversation),
               'evidence_unavailable', 'Transcript receipt does not match its registered conversation')
        return archive, receipt

    def _transcript(self, scope, namespace, identity, uow):
        from .transcript import capture_transcript
        agent, provider, conversation = identity
        pre = locate(namespace, 'transcript', canonical(identity), agent_id=agent, provider=provider,
                     conversation_id=conversation)
        self.access.authorize_source(pre)
        part = _Part(self, scope, namespace, 'transcript', identity, 'transcript')
        if agent in self.journal.overseer_ids or part.settled:
            return []
        return capture_transcript(self, scope, pre, part, identity, uow)
