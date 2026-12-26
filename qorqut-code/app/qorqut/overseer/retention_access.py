from dataclasses import replace
import json
import time

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut.native_chat import store
from qorqut.transport.auth import AuthenticatedPrincipal, current_agent_credential
from qorqut_agentic.overseer.views import Views
from qorqut_operations.contracts import DomainError, InvocationOptions, Principal
from qorqut_operations.discussion import threads

from .access import GLOBAL, EvidenceAccess, authorize_instruction, is_direct_binding, linked_source_refs
from .common import DIRECT_RUN, MANAGE, admit, namespace_of, one, refuse
from .continuation import owns_run
from .provenance import canonical


def observed_input(runtime, *args):
    """What the one input source that knows this range says about it; None when none or several do."""
    found = []
    for name, adapter in runtime.selection.owner_input_sources.items():
        value = adapter.association(runtime, *args)
        if value is not None:
            found.append({**value, 'input_type': name})
    return found[0] if len(found) == 1 else None


def input_source(runtime, linked):
    adapter = runtime.selection.owner_input_sources.get(linked.get('input_type'))
    refuse(adapter is None, 'evidence_unavailable', 'The source extension is unavailable')
    return adapter


def was_conversation(uow, agent_id, conversation_id):
    return one(uow, 'SELECT 1 FROM native_sessions WHERE agent_id=? AND conversation_id=? LIMIT 1',
               agent_id, conversation_id) is not None


def task_message(runtime, ctx, uow, project, task_id, message_id):
    row = one(uow, "SELECT * FROM thread_messages WHERE project_id IS ? AND item_type='task' AND item_id=? AND id=?",
              project, task_id, message_id)
    refuse(row is None, 'evidence_unavailable', 'The linked Task message is unavailable')
    # Looked up on its module at the call, so that a replacement there takes effect.
    view = threads.message_view(dict(row), uow, runtime.domains.tasks.message_refs(ctx, uow))
    refuse(any(ref.get('unavailable') for ref in view['refs']), 'forbidden', 'A linked Task reference is unavailable')
    return view


class _LinkedAccess(EvidenceAccess):
    """Reads as the worker context that the gate resolves again on every use."""

    def __init__(self, gate, ctx):
        super().__init__(gate.runtime, ctx)
        self.gate = gate

    def _current(self, uow):
        return self.gate._resolve(uow)[3]


class RetentionEventAccess:
    def __init__(self, runtime, event_key):
        self.runtime, self.event_key = runtime, event_key

    def resolve_selection(self, selection):
        raise DomainError('forbidden', 'Retention events cannot enumerate experience')

    def linked_sources(self):
        with self.runtime.database.read() as uow:
            event, _, binding, _, _ = self._resolve(uow)
        if event['kind'] != 'signoff':
            return []
        overseer = self.runtime.agentic_layer.overseer
        saved = overseer.inputs.get(binding['binding_id'])
        targets = saved['targets']
        refuse(any(targets.get(key) != binding[key] for key in (
            'delta_id', 'delta_revision', 'application_id', 'plan_revision')),
            'evidence_unavailable', 'The saved input target changed')
        refs = linked_source_refs(saved)
        if targets['delta_id'] is not None:
            delta = overseer.deltas.get(targets['delta_id'], revision=targets['delta_revision'])
            for proposal_id in delta['revision']['proposal_ids']:
                refs.extend(source['ref'] for source in overseer.proposals.get(proposal_id)['sources'])
        return list({canonical(ref): ref for ref in refs if isinstance(ref, dict)
                     and ref.get('provider') in ('operations', 'native_archive')}.values())

    def _resolve(self, uow, receipt=None):
        """(event row, source, binding, context, session) as stored now; the receipt file is read only without receipt."""
        event = one(uow, 'SELECT * FROM overseer_retention_events WHERE event_key=?', self.event_key)
        refuse(event is None, 'forbidden', 'Retention event is unavailable')
        source = json.loads(event['source_json'])
        holder = active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)
        session = store.latest_session(uow.connection, holder) if holder else None
        profile = one(uow, 'SELECT workspace FROM agent_profiles WHERE agent_id=?', holder) if holder else None
        refuse(session is None or profile is None, 'forbidden', 'The current Overseer conversation is unavailable')
        registrations = uow.connection.execute(
            'SELECT * FROM machine_registrations WHERE principal_id=? AND workspace=? LIMIT 2',
            (holder, profile['workspace'])).fetchall()
        refuse(len(registrations) != 1, 'forbidden', 'The current Overseer registration is unavailable')
        registration = registrations[0]
        current_agent_credential(uow.connection, AuthenticatedPrincipal(
            Principal(holder, 'agent'), registration['credential_id'], registration['id']), now=time.time())
        kind = event['kind']
        if kind == 'native_capture':
            self._check_capture(uow, source, holder, session, receipt)
            binding = project = None
        elif kind in ('signoff', 'workflow_signoff'):
            binding = self._signoff_binding(uow, kind, source, holder, session)
            project = binding['review_project_id']
        elif kind == 'task':
            binding = self._task_binding(uow, source, holder)
            project = binding['task_ref']['namespace']['project_id']
        else:
            raise DomainError('forbidden', 'Unsupported retention event')
        ctx = self.runtime.policy.context_for(holder, project_id=project, review_project_id=None, uow=uow, source='worker')
        ctx = replace(ctx, session_registration_id=registration['id'])
        refuse(MANAGE not in ctx.global_capabilities or project and project not in ctx.allowed_project_ids,
               'forbidden', 'Current Overseer retention authority is unavailable')
        return event, source, binding, ctx, session

    def _check_capture(self, uow, source, holder, session, receipt):
        lineage = holder, session['provider'], session['conversation_id']
        refuse((source.get('agent_id'), source.get('provider'), source.get('conversation_id')) != lineage,
               'forbidden', 'The retained capture is outside the continuing conversation')
        refuse(one(uow, 'SELECT 1 FROM native_captures WHERE agent_id=? AND provider=? AND conversation_id=?', *lineage)
               is None, 'evidence_unavailable', 'The registered capture is unavailable')
        profile = store.active_profile(uow.connection, holder, self.runtime.paths)
        if receipt is None:
            try:
                receipt = self.runtime.native_chat.indexer.archive(profile).load_receipt(source['receipt_id'])
            except Exception as error:
                raise DomainError('evidence_unavailable', 'The committed capture receipt is unavailable') from error
        refuse((receipt.agent_id, receipt.provider, receipt.conversation_id, receipt.archive_id) != (
            *lineage, source.get('archive_id')), 'forbidden', 'The capture receipt names another lineage')

    def _signoff_binding(self, uow, kind, source, holder, session):
        if kind == 'signoff':
            owner = 'binding_id'
            binding = one(uow, 'SELECT * FROM overseer_signoffs WHERE binding_id=?', source.get(owner))
            refuse(binding is None, 'forbidden', 'The Signoff is not linked to this event')
        else:
            owner = 'request_id'
            request = one(uow, 'SELECT * FROM overseer_workflow_requests WHERE id=?', source.get(owner))
            refuse(request is None or request['agent_id'] != holder
                   or request['conversation_id'] != session['conversation_id'],
                   'forbidden', 'The workflow Signoff is outside this conversation')
            binding = {**dict.fromkeys(('review_project_id', 'run_id', 'delta_id', 'delta_revision', 'application_id',
                                        'plan_revision', 'batch_id')), 'binding_id': request['id'],
                       **{key: request[key] for key in ('signoff_id', 'proposal_revision', 'payload_hash')}}
        project = binding['review_project_id']
        signoff = one(uow, 'SELECT proposal_revision,payload_hash,review_project_id FROM signoffs WHERE id=?',
                      binding['signoff_id'])
        refuse(signoff is None or tuple(signoff) != (binding['proposal_revision'], binding['payload_hash'], project),
               'forbidden', 'The linked Signoff version changed')
        target, parent_key = source.get('signoff_id'), source.get('parent_event')
        if target != binding['signoff_id']:
            # An amendment is admitted only through its predecessor's committed event and both Signoff links.
            parent = one(uow, 'SELECT source_json,cursor_json FROM overseer_retention_events WHERE event_key=? AND kind=?',
                         parent_key, kind)
            prior = json.loads(parent['source_json']) if parent else {}
            cursor = json.loads(parent['cursor_json'] or '{}') if parent else {}
            linked = one(uow, '''SELECT 1 FROM signoffs a JOIN signoffs b ON b.id=a.superseded_by_id AND b.supersedes_id=a.id
                WHERE a.id=? AND b.id=? AND a.review_project_id IS ? AND b.review_project_id IS ?''',
                         prior.get('signoff_id'), target, project, project)
            refuse(prior.get(owner) != binding['binding_id'] or cursor.get('superseded_by_id') != target or linked is None,
                   'forbidden', 'The Signoff is not a linked amendment')
        else:
            refuse(parent_key is not None, 'forbidden', 'The root Signoff has no predecessor event')
        run_id = binding['run_id']
        if run_id and run_id.startswith(DIRECT_RUN):
            overseer = self.runtime.agentic_layer.overseer
            saved = overseer.inputs.get(binding['binding_id'])
            material = overseer.materials.get(saved.get('direct_submission_id'))
            refuse(not is_direct_binding(material, saved) or run_id != saved['run_id'],
                   'forbidden', 'The direct instruction review binding changed')
        elif run_id is not None:
            refuse(not owns_run(uow, Views(self.runtime.agentic_layer).get_admitted_run(run_id), holder),
                   'forbidden', 'The Signoff run belongs to another Overseer or owner')
        return binding

    def _task_binding(self, uow, source, holder):
        saved = one(uow, 'SELECT * FROM overseer_development_tasks WHERE request_key=?', source.get('request_key'))
        refuse(saved is None, 'forbidden', 'The Task is not linked to an Overseer requirement')
        task_ref = json.loads(saved['task_ref_json'])
        refuse((task_ref.get('provider'), task_ref.get('kind'), task_ref.get('id')) != (
            'operations', 'task', saved['task_id']) or not isinstance(task_ref.get('namespace'), dict),
            'evidence_unavailable', 'The saved Task association is inconsistent')
        confirmed = one(uow, 'SELECT 1 FROM overseer_development_task_links WHERE request_key=?', saved['request_key'])
        layer = self.runtime.agentic_layer
        app = layer.overseer.applications.get(saved['application_id'], plan_revision=saved['plan_revision'])
        refuse(confirmed is None or app.get('id') != saved['application_id'] or not app.get('run_id'),
               'evidence_unavailable', 'The Task has not been linked to the application')
        plan = app.get('plan')
        refuse(not isinstance(plan, dict) or type(plan.get('delta_revision')) is not int or sum(
            item.get('id') == saved['requirement_id'] for item in plan.get('external_requirements', [])) != 1,
            'evidence_unavailable', 'The linked Task plan is unavailable')
        refuse(not owns_run(uow, Views(layer).get_admitted_run(app['run_id']), holder, kind='application'),
               'forbidden', 'The Task application belongs to another Overseer or owner')
        return {'run_id': app['run_id'], 'task_ref': task_ref, 'application_id': app['id'],
                'plan_revision': saved['plan_revision'], 'delta_id': app['delta_id'],
                'delta_revision': plan['delta_revision'], 'batch_id': None}

    def authorize_retention(self, run_ref, *, action):
        refuse(action not in ('capture', 'read'), 'forbidden', 'Unsupported retention action')
        if action == 'capture':
            self.runtime.require_authority()
        with self.runtime.database.read() as uow:
            _, _, binding, ctx, session = self._resolve(uow)
            run_id, conversation = binding['run_id'] if binding else None, run_ref.get('conversation_id')
            historical = (action == 'read' and run_id and not run_id.startswith(DIRECT_RUN)
                          and was_conversation(uow, ctx.principal_id, conversation))
            refuse(run_ref.get('provider') != 'qorqut_overseer' or run_ref.get('agent_id') != ctx.principal_id
                   or not historical and conversation != session['conversation_id']
                   or run_ref.get('namespace') != GLOBAL or run_ref.get('run_id') != run_id,
                   'forbidden', 'The retained run does not match the canonical event')

    def authorize_source(self, ref):
        refuse(not isinstance(ref, dict) or not isinstance(ref.get('locator'), dict),
               'forbidden', 'Invalid linked retention source')
        kind, loc, record_id = ref.get('kind'), ref['locator'], ref.get('record_id')
        operations = ref.get('provider') == 'operations'
        with self.runtime.database.read() as uow:
            event, source, binding, ctx, session = self._resolve(uow)
            if event['kind'] == 'native_capture':
                position, length = loc.get('position'), loc.get('length')
                refuse(type(position) is not int or type(length) is not int or position < 0 or length <= 0,
                       'forbidden', 'The observed source range is invalid')
                profile = store.active_profile(uow.connection, ctx.principal_id, self.runtime.paths)
                receipt = self.runtime.native_chat.indexer.archive(profile).load_receipt(source['receipt_id'])
                refuse(position + length > receipt.record_boundary,
                       'forbidden', 'The observed range is outside this event')
                linked = observed_input(self.runtime, uow, ctx, session, source, position, length)
                refuse(linked is None or ref not in input_source(self.runtime, linked).references(source, linked),
                       'forbidden', 'The source is not linked to this capture event')
                return
            if event['kind'] == 'task':
                task = binding['task_ref']
                refuse(not operations or ref.get('namespace') != task['namespace'] or loc.get('task_id') != task['id']
                       or kind not in ('task', 'task_message')
                       or record_id != (task['id'] if kind == 'task' else loc.get('message_id')),
                       'forbidden', 'The source is not linked to this Task event')
                _LinkedAccess(self, ctx).authorize_source(ref)
                if kind == 'task_message':
                    task_message(self.runtime, ctx, uow, task['namespace']['project_id'], task['id'], record_id)
                return
            signoff_id = source['signoff_id']
            own = kind in ('signoff', 'signoff_note') and loc.get('signoff_id') == signoff_id
            if event['kind'] == 'signoff' and not own:
                refuse(ref not in self.linked_sources(), 'forbidden', 'The source is not linked to this input')
                if kind == 'owner_instruction':
                    # The gate has checked this Overseer's credential itself; its context names a worker, not a tool call.
                    authorize_instruction(self.runtime, replace(ctx, source='mcp'), ref)
                else:
                    _LinkedAccess(self, ctx).authorize_source(ref)
                return
            project = binding['review_project_id']
            refuse(not operations or ref.get('namespace') != namespace_of(project) or not own,
                   'forbidden', 'The source is not linked to this Signoff event')
            note = None
            if kind == 'signoff_note':
                # Compared before the query, which raises for an id that SQLite cannot bind.
                note = record_id == loc.get('note_id') and one(
                    uow, 'SELECT refs_json FROM signoff_notes WHERE id=? AND signoff_id=?', record_id, signoff_id)
                refuse(not note, 'forbidden', 'The note is not linked to this Signoff')
            else:
                refuse(record_id != signoff_id, 'forbidden', 'The Signoff identity does not match')
            name = 'signoffs_notes_list' if note else 'signoffs_get'
            admit(self.runtime, ctx, uow, name, project)
            args = self.runtime.registry.bind_arguments(name, {
                'signoff_id': signoff_id, **({} if project else {'scope': 'global'}), **({'limit': 1} if note else {})})
            self.runtime.registry.get(name).read(ctx, args, InvocationOptions(), uow)
            if note:
                self.runtime.signoffs.notes.references(ctx, json.loads(note['refs_json']), uow, strict=True)
