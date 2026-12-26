from uuid import NAMESPACE_URL, uuid5

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut_operations.contracts import DomainError, InvocationOptions

from .authority import current_manager, current_overseer
from .common import DIRECT_RUN, admit, namespace_of, one, refuse, scoped
from .provenance import BASE_KINDS, canonical

GLOBAL = namespace_of(None)


def _forbidden():
    raise DomainError('forbidden', 'The requested experience source is unavailable')


def _require(condition):
    if not condition:
        _forbidden()


def linked_source_refs(value):
    if isinstance(value, list):
        return [ref for item in value for ref in linked_source_refs(item)]
    if not isinstance(value, dict):
        return []
    if (value.get('provider') in ('operations', 'native_archive') and isinstance(value.get('locator'), dict)
            and isinstance(value.get('record_id'), str)):
        return [value]
    return linked_source_refs(list(value.values()))


def direct_binding(saved):
    """The review binding of a stored direct submission; nothing creates such submissions any more."""
    def derived(part):
        return str(uuid5(NAMESPACE_URL, f'qorqut:direct-instruction:{saved["id"]}:{part}'))
    return {'schema_version': 1, 'id': derived('review'), 'purpose': 'review', 'run_id': DIRECT_RUN + saved['id'],
            'targets': {'delta_id': derived('delta'), 'delta_revision': 1, 'application_id': None, 'plan_revision': None},
            'owner_scope': namespace_of(None), 'request_key': DIRECT_RUN + saved['id'], 'request_ref': None,
            'choice_actions': {choice: choice for choice in ('accept', 'reject', 'revise', 'later')},
            'direct_submission_id': saved['id']}


def is_direct_binding(material, saved):
    return (material.get('kind') == 'direct_instruction_submission'
            and {**saved, 'request_ref': None} == direct_binding(material))


def authorize_instruction(runtime, context, ref):
    from qorqut.management.identity import installation_owner
    with runtime.database.read() as uow:
        ctx = runtime.application.current_context(context, uow)
        owner = installation_owner(uow)
        human = ctx.principal_kind == 'human'
        if human:
            refuse(ctx.principal_id != owner or ctx.source not in ('dashboard', 'worker'),
                   'forbidden', 'The current owner is required')
        else:
            ctx, _ = current_manager(runtime, context, uow)
        row = one(uow, '''SELECT i.*, s.provider, s.conversation_id FROM native_inputs i
            JOIN native_sessions s ON s.id=i.session_id WHERE i.id=?''', ref.get('record_id'))
        refuse(row is None or row['origin'] != 'owner' or row['input_type'] != 'chat' or row['principal_id'] != owner
               or row['sensitive'] or row['state'] != 'submitted',
               'evidence_unavailable', 'A submitted, non-sensitive owner Chat instruction is required')
        refuse(not human and ctx.principal_id not in (
            row['agent_id'], active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)),
            'forbidden', 'The instruction belongs to another agent')
        expected = {
            'provider': 'operations', 'kind': 'owner_instruction', 'revision': row['request_hash'],
            'actor_id': owner, 'actor_kind': 'human', 'namespace': GLOBAL,
            'locator': {'input_id': row['id'], **{key: row[key] for key in (
                'agent_id', 'request_hash', 'provider', 'conversation_id')}}}
        refuse(any(ref.get(key) != value for key, value in expected.items()),
               'forbidden', 'The instruction reference does not match its canonical owner event')


class EvidenceAccess:
    def __init__(self, runtime, context):
        self.runtime, self.context = runtime, context

    def _current(self, uow):
        return current_overseer(self.runtime, self.context, uow, capability='read_agent_experience')[0]

    @staticmethod
    def _namespace(ctx, namespace):
        _require(isinstance(namespace, dict) and set(namespace) == {'kind', 'project_id'})
        project = namespace['project_id']
        _require(namespace == GLOBAL and 'read_global_context' in ctx.global_capabilities
                 or namespace['kind'] == 'project' and isinstance(project, str) and project in ctx.allowed_project_ids)
        return project

    def resolve_selection(self, selection):
        with self.runtime.database.read() as uow:
            ctx = self._current(uow)
            if selection['mode'] == 'all_authorized':
                namespaces = [namespace_of(None)] if 'read_global_context' in ctx.global_capabilities else []
                namespaces += [{'kind': 'project', 'project_id': project} for project in sorted(ctx.allowed_project_ids)]
            else:
                namespaces = list(selection.get('namespaces', []))
            for namespace in namespaces:
                self._namespace(ctx, namespace)
            for agent_id in selection.get('agent_ids', []):
                self._agent(ctx, agent_id, uow)
                _require(one(uow, 'SELECT 1 FROM agent_profiles WHERE agent_id=?', agent_id) and GLOBAL in namespaces)
            for task_id in selection.get('task_ids', []):
                rows = uow.connection.execute('SELECT project_id FROM tasks WHERE id=? LIMIT 101', (task_id,)).fetchall()
                projects = [row[0] for row in rows if namespace_of(row[0]) in namespaces]
                _require(len(projects) == 1)
                self._read(ctx, 'tasks_get', {'task_id': task_id}, projects[0], uow)
            return {**selection, 'namespaces': namespaces}

    def _read(self, ctx, operation, args, project, uow):
        ctx = scoped(ctx, project)
        descriptor = self.runtime.registry.get(operation)
        if project is None and 'scope' in descriptor.input_schema.get('properties', {}):
            args = {**args, 'scope': 'global'}
        args = self.runtime.application.registry.bind_arguments(operation, args)
        admit(self.runtime, ctx, uow, operation, project)
        descriptor.read(ctx, args, InvocationOptions(), uow)

    def _agent(self, ctx, agent_id, uow):
        _require(isinstance(agent_id, str) and agent_id)
        self._read(ctx, 'agents_get', {'agent_id': agent_id}, None, uow)

    def authorize_source(self, ref):
        _require(isinstance(ref, dict) and isinstance(ref.get('locator'), dict))
        kind, identity, loc = ref.get('kind'), ref.get('record_id'), ref['locator']
        if kind == 'owner_instruction':
            return authorize_instruction(self.runtime, self.context, ref)
        _require(isinstance(identity, str) and identity
                 and ref.get('provider') == ('native_archive' if kind == 'transcript' else 'operations'))
        base = BASE_KINDS.get(kind) if isinstance(kind, str) else None
        with self.runtime.database.read() as uow:
            ctx = self._current(uow)
            project = self._namespace(ctx, ref.get('namespace'))
            if base in ('task', 'action', 'signoff'):
                self._item(ctx, kind, base, identity, loc, project, uow)
            elif base == 'document':
                _require(identity == loc.get('document_id'))
                doc = self.runtime.domains.documents.store.get(scoped(ctx, project), identity, uow)
                _require(doc['project_id'] == project and doc['kind'] != 'working_memory')
            elif kind == 'agent':
                _require(project is None and identity == loc.get('agent_id'))
                self._agent(ctx, identity, uow)
            elif kind in ('transcript', 'transcript_entry', 'native_input'):
                self._conversation(ctx, kind, identity, loc, project, uow)
            else:
                adapter = next((value for value in self.runtime.selection.owner_input_sources.values()
                                if kind in value.kinds), None)
                _require(adapter is not None)
                adapter.authorize(self, ctx, kind, identity, loc, project, uow)

    def admitted(self, record):
        for link in record['sources']:
            self.authorize_source(link['ref'])
        return record

    def proposals(self, delta):
        """The proposals of this delta revision, once every source behind them is authorized."""
        saved = self.runtime.agentic_layer.overseer.proposals
        return [self.admitted(saved.get(proposal_id)) for proposal_id in delta['revision']['proposal_ids']]

    def _item(self, ctx, kind, base, identity, loc, project, uow):
        field = base + '_id'
        item = loc.get(field)
        args = {field: item}
        if kind in ('task_message', 'action_message', 'signoff_note'):
            _require(item)
            # A query raises for a locator id SQLite cannot bind, so the order of queries and checks is behavior.
            stored = item
            if base == 'action':
                action = one(uow, 'SELECT id FROM action_logs WHERE id=? AND project_id IS ?', item, project)
                stored = action and action[0]
            _require(identity == loc.get('note_id' if base == 'signoff' else 'message_id') and stored is not None)
            if base == 'signoff':
                operation = 'signoffs_notes_list'
                part = one(uow, 'SELECT 1 FROM signoff_notes WHERE id=? AND signoff_id=?', identity, item)
            else:
                operation = base + 's_thread_get'
                part = one(uow, 'SELECT 1 FROM thread_messages WHERE project_id IS ? AND item_type=? AND item_id=? AND id=?',
                           project, base, stored, identity)
            _require(part)
            self._read(ctx, operation, args, project, uow)
        else:
            _require(item and identity == item)
        if kind == 'action_revision':
            _require(type(loc.get('revision')) is int and loc['revision'] >= 1)
            args = {**args, 'revision': loc['revision']}
        self._read(ctx, base + 's_get', args, project, uow)

    def _conversation(self, ctx, kind, identity, loc, project, uow):
        lineage = agent, engine, conversation = loc.get('agent_id'), loc.get('provider'), loc.get('conversation_id')
        _require(all(isinstance(part, str) and part for part in lineage))
        self._agent(ctx, agent, uow)
        _require(project is None and one(uow, 'SELECT 1 FROM agent_profiles WHERE agent_id=?', agent) and one(
            uow, 'SELECT 1 FROM native_captures WHERE agent_id=? AND provider=? AND conversation_id=?', *lineage))
        if kind == 'native_input':
            _require(identity == loc.get('input_id') and one(
                uow, '''SELECT 1 FROM native_inputs i JOIN native_sessions s ON s.id=i.session_id
                WHERE i.id=? AND i.agent_id=? AND s.provider=? AND s.conversation_id=?''', identity, *lineage))
        elif kind == 'transcript':
            _require(identity == canonical(list(lineage)))
            if loc.get('receipt_id'):
                self._receipt(uow, kind, lineage, loc['receipt_id'])
        else:
            from qorqut.native_chat.projection import Lineage
            _require({'archive_id', 'receipt_id', 'identity_kind', 'identity_key', 'position', 'length'} <= set(loc)
                     and type(loc['position']) is int and type(loc['length']) is int
                     and loc['position'] >= 0 and loc['length'] > 0
                     and identity == Lineage(agent, engine, conversation, loc['archive_id']).entry_id(
                         loc['identity_kind'], loc['identity_key']))
            receipt = self._receipt(uow, kind, lineage, loc['receipt_id'])
            _require(receipt.archive_id == loc['archive_id']
                     and loc['position'] + loc['length'] <= receipt.record_boundary)

    def _receipt(self, uow, kind, lineage, receipt_id):
        from qorqut.native_chat import store
        profile = store.active_profile(uow.connection, lineage[0], self.runtime.paths)
        _require(profile is not None and self.runtime.native_chat is not None)
        try:
            archive = self.runtime.native_chat.indexer.archive(profile)
        except Exception:
            if kind == 'transcript':
                _forbidden()
            raise  # for an entry, the retention drain stores the gap of this very error
        try:
            receipt = archive.load_receipt(receipt_id)
        except Exception:
            _forbidden()
        _require((receipt.agent_id, receipt.provider, receipt.conversation_id) == lineage)
        return receipt

    def authorize_retention(self, run_ref, *, action):
        return self.runtime.overseer_retention.authorize_retention(self.context, run_ref, action=action)


class OwnerEvidenceAccess(EvidenceAccess):
    def _current(self, uow):
        from qorqut.management.identity import installation_owner
        ctx = self.runtime.application.current_context(self.context, uow)
        _require(ctx.principal_kind == 'human' and ctx.principal_id == installation_owner(uow)
                 and ctx.source in ('dashboard', 'worker'))
        return ctx
