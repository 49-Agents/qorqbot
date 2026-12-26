import json

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut.management.identity import installation_owner
from qorqut.native_chat import store
from qorqut_agentic.overseer import views
from qorqut_operations.contracts import DomainError

# Names used through these modules and views are looked up at the call, so that a replacement there takes effect.
from . import authority, continuation, retention_access
from .access import GLOBAL, direct_binding, is_direct_binding
from .archive import PrivateArchive
from .common import DIRECT_RUN, one, queue_event, refuse, run_reference, writing
from .provenance import canonical, content_hash
from .retention_drain import RetentionDrain


def _no_source(ref):
    raise DomainError('forbidden', 'Source access required')


class Retention:
    def __init__(self, runtime):
        self.runtime = runtime
        self.drain = RetentionDrain(runtime)

    def capture_owner_input(self, uow, session, request, row):
        """Runs in the transaction that admits the input, so an unavailable archive refuses the input itself."""
        if request.input_type != 'chat' or request.origin != 'owner':
            return
        holder = active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)
        if request.agent_id != holder:
            return
        current = store.latest_session(uow.connection, holder)
        refuse(request.principal_id != installation_owner(uow) or current is None or current['id'] != session['id']
               or current['ended_at'] is not None or request.expected_binding != session['id']
               or (row['agent_id'], row['principal_id'], row['session_id']) != (
                   holder, request.principal_id, session['id']),
               'forbidden', 'The current owner and continuing Overseer session are required')
        source = {'native_input_id': row['id'], 'owner_principal_id': row['principal_id'], 'agent_id': holder,
                  'provider': session['provider'], 'conversation_id': session['conversation_id'],
                  'session_id': session['id'], 'source_kind': request.input_type, 'source_key': row['source_key'],
                  'accepted_at': row['created_at']}
        saved = (None, None, None)
        if not request.sensitive:
            run_ref = run_reference(holder, session['conversation_id'])

            def allow(ref, *, action):
                refuse(ref != run_ref or action != 'capture',
                       'forbidden', 'The admitted owner event does not authorize this retention')
            try:
                material = PrivateArchive(self.runtime.paths.overseer_archive, _no_source, allow).capture_retention(
                    run_ref, [{'kind': 'owner_input', 'source': source, 'text': request.text}], [],
                    'owner-input:' + row['id'])
            except (OSError, ValueError, DomainError) as error:
                raise DomainError('overseer_storage_unavailable', 'Private Overseer storage is unavailable; '
                                  'run the offline provisioner') from error
            saved = (content_hash({'source': source, 'text': request.text}), content_hash(request.text),
                     canonical(material))
        uow.connection.execute('INSERT INTO overseer_owner_inputs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', (
            row['id'], holder, row['principal_id'], session['id'], canonical(source), int(bool(request.sensitive)), *saved))

    def authorize_retention(self, context, run_ref, *, action):
        refuse(action not in ('read', 'capture'), 'forbidden', 'Unknown retention action')
        with self.runtime.database.read() as uow:
            ctx = self.runtime.application.current_context(context, uow)
            holder = active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)
            session = store.latest_session(uow.connection, holder) if holder else None
            if ctx.principal_kind == 'agent':
                ctx, _ = authority.current_overseer(self.runtime, ctx, uow)
                refuse(ctx.principal_id != holder, 'forbidden', 'The current Overseer is required')
            else:
                refuse(ctx.principal_kind != 'human' or ctx.principal_id != installation_owner(uow)
                       or ctx.source not in ('dashboard', 'worker') or action != 'read',
                       'forbidden', 'Current conversation authority is required')
            run_id, conversation = run_ref.get('run_id'), run_ref.get('conversation_id')
            direct = isinstance(run_id, str) and run_id.startswith(DIRECT_RUN)
            historical = False
            if isinstance(run_id, str) and not direct:
                if ctx.principal_kind == 'agent':
                    _, session = continuation.require_run(self.runtime, ctx, uow, run_id)
                else:
                    admission = views.Views(self.runtime.agentic_layer).get_admitted_run(run_id)
                    refuse(not continuation.owns_run(uow, admission, holder),
                           'forbidden', 'The saved run belongs to another Overseer or owner')
                historical = action == 'read' and retention_access.was_conversation(uow, holder, conversation)
            refuse(session is None or run_ref.get('provider') != 'qorqut_overseer' or run_ref.get('agent_id') != holder
                   or not historical and conversation != session['conversation_id'] or run_ref.get('namespace') != GLOBAL,
                   'forbidden', 'The saved continuing conversation is unavailable')
            if direct:
                overseer = self.runtime.agentic_layer.overseer
                material = overseer.materials.get(run_id.split(':', 1)[1])
                bound = overseer.inputs.get(direct_binding(material)['id'])
                refuse(not is_direct_binding(material, bound) or one(
                    uow, 'SELECT 1 FROM overseer_signoffs WHERE binding_id=? AND run_id=?', bound['id'], run_id) is None,
                    'forbidden', 'The saved direct-instruction review is unavailable')

    def owner_request(self, context, identity):
        with self.runtime.database.read() as uow:
            ctx, _ = authority.current_overseer(self.runtime, context, uow)
            session = store.latest_session(uow.connection, ctx.principal_id)
            row = one(uow, '''SELECT o.*, i.state, i.reason, i.sensitive AS native_sensitive,
                i.agent_id AS native_agent, i.principal_id AS native_owner, i.session_id AS native_session,
                i.source_key AS native_source_key, i.created_at AS native_created_at, i.input_type, i.origin,
                s.provider, s.conversation_id FROM overseer_owner_inputs o
                JOIN native_inputs i ON i.id=o.input_id JOIN native_sessions s ON s.id=i.session_id
                WHERE o.input_id=?''', identity)
            observed = one(uow, 'SELECT event_key,entry_id FROM overseer_telegram_associations WHERE input_id=?', identity)
            refuse(row is None or session is None or row['agent_id'] != ctx.principal_id
                   or row['native_agent'] != row['agent_id']
                   or row['native_owner'] != row['principal_id'] and not (observed and row['native_owner'] is None)
                   or row['native_session'] != row['session_id'] or row['principal_id'] != installation_owner(uow)
                   or row['native_sensitive'] != row['sensitive'] or row['origin'] != 'owner'
                   or row['input_type'] != 'chat' and (
                       not observed or (row['state'], row['reason']) != ('uncertain', 'transcript_confirmed'))
                   or (row['provider'], row['conversation_id']) != (session['provider'], session['conversation_id']),
                   'not_found', 'The canonical owner request is unavailable')
            source = json.loads(row['source_json'])
            expected = {'native_input_id': identity, 'owner_principal_id': row['principal_id'],
                        'source_kind': row['input_type'], 'source_key': row['native_source_key'],
                        'accepted_at': row['native_created_at'],
                        **{key: row[key] for key in ('agent_id', 'provider', 'conversation_id', 'session_id')}}
            refuse(any(source.get(key) != value for key, value in expected.items()),
                   'evidence_unavailable', 'The owner request binding is inconsistent')
            refuse(observed and source.get('native_principal_id') != row['native_owner'],
                   'evidence_unavailable', 'The observed owner source is inconsistent')
        sent = row['state'] == 'submitted'
        delivery = {'state': row['state'], 'transport_reported_sent': sent, 'processing_confirmed': False,
                    'native_entry_ref': {'provider': 'qorqut', 'kind': 'native_entry', 'id': observed['entry_id']}
                    if observed else None}
        if row['sensitive']:
            return {'reference': None, 'source_text': None, 'source_hash': None, 'source': source, 'sensitive': True,
                    'material_ref': None, 'delivery': delivery, 'eligible': False,
                    'gaps': [{'code': 'sensitive_input_redacted'}]}
        material, revision = json.loads(row['material_ref_json']), row['reference_revision']
        try:
            if observed:
                gate = retention_access.RetentionEventAccess(self.runtime, observed['event_key'])
                gates = gate.authorize_source, gate.authorize_retention
            else:
                gates = _no_source, lambda ref, action: self.authorize_retention(context, ref, action=action)
            archive = PrivateArchive(self.runtime.paths.overseer_archive, *gates)
        except (OSError, ValueError, DomainError) as error:
            raise DomainError('overseer_storage_unavailable', 'Private Overseer storage requires offline provisioning') from error
        records = archive.get_retention(material)['records']
        if observed:
            records = [record for record in records if record.get('entry_id') == observed['entry_id']
                       and record.get('owner_source') == source]
        refuse(len(records) != 1 or not observed and records[0].get('source') != source
               or not isinstance(records[0].get('text'), str),
               'evidence_unavailable', 'The retained owner request is inconsistent')
        text = records[0]['text']
        refuse(content_hash(text) != row['source_hash'] or content_hash({'source': source, 'text': text}) != revision,
               'evidence_unavailable', 'The retained owner request failed integrity verification')
        eligible = sent or observed is not None
        return {'reference': {'provider': 'qorqut', 'kind': 'owner_message', 'id': identity, 'revision': revision},
                'source_text': text, 'source_hash': row['source_hash'], 'source': source, 'sensitive': False,
                'material_ref': material, 'delivery': delivery, 'eligible': eligible,
                'gaps': [] if eligible else [{'code': 'input_not_submitted'}]}

    def queue_capture(self, profile, session, receipt):
        try:
            if json.loads(profile['profile_json']).get('role', {}).get('id') != LEARNING_APPLIER_ROLE:
                return
        except (KeyError, TypeError, ValueError):
            return
        with writing(self.runtime, 'overseer.observe_capture') as uow:
            holder = active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)
            if profile['agent_id'] != holder:
                return
            latest = store.latest_session(uow.connection, holder)
            conversation = session['provider'], session['conversation_id']
            current = store.get_capture(uow.connection, holder, *conversation)
            if (latest is None or (latest['provider'], latest['conversation_id']) != conversation or current is None
                    or current['receipt_id'] != receipt.receipt_id
                    or (receipt.agent_id, receipt.provider, receipt.conversation_id) != (holder, *conversation)):
                return
            source = {'agent_id': holder, 'provider': conversation[0], 'conversation_id': conversation[1],
                      'archive_id': receipt.archive_id, 'receipt_id': receipt.receipt_id}
            queue_event(uow, 'capture:' + content_hash(source), 'native_capture', source, escaped=True)
