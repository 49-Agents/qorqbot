from contextlib import contextmanager
import json
import logging

from qorqut.native_chat import store
from qorqut.native_chat.projection import SPEAKER_AGENT, SPEAKER_NOTICE, SPEAKER_USER, Lineage
from qorqut.native_chat.reader import ConversationReader, visible
from qorqut.native_chat.user_input import stored_key
from qorqut_operations.contracts import utc_now
from qorqut_operations.storage.database import labelled

from .archive import PrivateArchive
from .common import locate, namespace_of, one, queue_event, refuse, run_reference, writing
from .provenance import canonical, content_hash
from .retention_access import RetentionEventAccess, input_source, observed_input, task_message

LOG = logging.getLogger(__name__)
LINKED = ('delta', 'application', 'batch')
KNOWN_GAPS = ('forbidden', 'evidence_unavailable', 'overseer_storage_unavailable')


def _targets(binding):
    return [{key: binding[key] for key in ('delta_id', 'delta_revision', 'application_id', 'plan_revision', 'batch_id')}]


class RetentionDrain:
    def __init__(self, runtime):
        self.runtime = runtime
        self.reader = ConversationReader()

    @contextmanager
    def _reading(self, label):
        with labelled(self.runtime.database, label), self.runtime.database.read() as uow:
            yield uow

    def step(self):
        with self._reading('overseer.retention_drain.step') as uow:
            rows = uow.connection.execute("SELECT event_key FROM overseer_retention_events WHERE state='pending' "
                                          'ORDER BY updated_at,event_key LIMIT 4').fetchall()
        for row in rows:
            try:
                self._event(row['event_key'])
            except Exception as error:
                # The logs name neither content nor identity; the event stays pending behind the others.
                LOG.debug('Overseer retention event unavailable')
                code = getattr(error, 'code', None)
                try:
                    self.runtime.require_authority()
                    with writing(self.runtime, 'overseer.retention_retry') as uow:
                        uow.connection.execute(
                            "UPDATE overseer_retention_events SET updated_at=?,gap_code=? WHERE event_key=? AND state='pending'",
                            (utc_now(), code if code in KNOWN_GAPS else 'retention_unavailable', row['event_key']))
                except Exception:
                    LOG.debug('Overseer retention retry deferred')

    def _event(self, key):
        gate = RetentionEventAccess(self.runtime, key)
        with self._reading('overseer.retention_drain.event') as uow:
            event, source, binding, ctx, session = gate._resolve(uow)
        kind, cursor = event['kind'], json.loads(event['cursor_json'] or '{}')
        run_ref = run_reference(ctx.principal_id, session['conversation_id'], binding['run_id'] if binding else None)
        gate.authorize_retention(run_ref, action='read')
        receipt = None
        if kind == 'native_capture':
            records, refs, targets, following, receipt = self._native(gate, source, cursor)
        elif kind == 'task':
            records, refs, targets, following = self._task(gate, binding, cursor)
        else:
            records, refs, targets, following = self._signoff(gate, source, binding, cursor)
        material = None
        if records:
            # Derived from what is stored, so a retry after a crash publishes the same object again.
            operation = 'observation:' + content_hash({'event': key, 'cursor': cursor, 'records': records, 'refs': refs})
            archive = PrivateArchive(self.runtime.paths.overseer_archive, gate.authorize_source, gate.authorize_retention)
            material = archive.capture_retention(run_ref, records, refs, operation)
        self.runtime.require_authority()
        with writing(self.runtime, 'overseer.retention_commit') as uow:
            fresh = gate._resolve(uow, receipt=receipt)[0]
            if fresh['cursor_json'] != event['cursor_json'] or fresh['state'] != 'pending':
                return
            if material is not None:
                uow.connection.execute('''INSERT OR IGNORE INTO overseer_retained_materials
                    (material_key,event_key,material_ref_json,record_json,targets_json,created_at) VALUES (?,?,?,?,?,?)''', (
                    operation, key, canonical(material), canonical({'kind': kind, 'count': len(records)}),
                    canonical(targets), utc_now()))
                for record in records:
                    if record.get('owner_source') is not None:
                        self._owner_input(uow, key, ctx.principal_id, record, canonical(material))
                    for link in self._links(kind, record, binding):
                        uow.connection.execute('''INSERT OR IGNORE INTO overseer_retained_links
                            (material_key,entry_id,target_kind,target_id,occurred_at) VALUES (?,?,?,?,?)''', (operation, *link))
            complete = kind == 'native_capture' and following['before'] is None
            uow.connection.execute('''UPDATE overseer_retention_events
                SET cursor_json=?,material_ref_json=?,state=?,gap_code=NULL,updated_at=? WHERE event_key=?''', (
                canonical(following), canonical(material) if material else event['material_ref_json'],
                'complete' if complete else 'pending', utc_now(), key))
            successor = following.get('superseded_by_id')
            if successor:
                owner = 'binding_id' if kind == 'signoff' else 'request_id'
                child = {owner: source[owner], 'signoff_id': successor, 'parent_event': key}
                queue_event(uow, 'signoff-amendment:' + content_hash(child), kind, child)

    @staticmethod
    def _links(kind, record, binding):
        """(entry id, target kind, target id, time) of what a record presented or belongs to."""
        if kind == 'task':
            message = record['message']
            return [(message['id'], target, binding[target + '_id'], message['created_at'])
                    for target in LINKED if binding[target + '_id'] is not None]
        if record.get('source_kind') == 'native_agent' and isinstance(record.get('timestamp'), str):
            return [(record['entry_id'], ref['type'], ref['id'], record['timestamp'])
                    for ref in record.get('references', []) if ref['type'] in LINKED]
        return []

    @staticmethod
    def _owner_input(uow, key, holder, record, material):
        source, text = record['owner_source'], record['text']
        identity = source['native_input_id']
        # encode() fails for a text that is no string before a row is written that could never be corrected.
        proof = canonical(source), content_hash({'source': source, 'text': text}), content_hash(text.encode())
        old = one(uow, 'SELECT source_json,reference_revision,source_hash FROM overseer_owner_inputs WHERE input_id=?', identity)
        if old is None:
            uow.connection.execute('INSERT INTO overseer_owner_inputs VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)', (
                identity, holder, source['owner_principal_id'], source['session_id'], *proof, material))
            uow.connection.execute('INSERT INTO overseer_telegram_associations VALUES (?, ?, ?)',
                                   (identity, key, record['entry_id']))
        else:
            refuse(tuple(old) != proof, 'operation_conflict', 'The observed owner input changed')

    def _native(self, gate, source, cursor):
        with self._reading('overseer.retention_drain.native') as uow:
            _, _, _, ctx, current = gate._resolve(uow)
            profile = store.active_profile(uow.connection, ctx.principal_id, self.runtime.paths)
        archive = self.runtime.native_chat.indexer.archive(profile)
        receipt = archive.load_receipt(source['receipt_id'])
        gate.authorize_retention(run_reference(ctx.principal_id, current['conversation_id']), action='read')
        lineage = ctx.principal_id, source['provider'], source['conversation_id']
        window = self.reader.window(archive, receipt, *lineage[1:], before=cursor.get('before'), limit=50)
        with self._reading('overseer.retention_drain.native') as uow:
            gate._resolve(uow)
            replies = {reply['raw_offset']: reply for reply in store.replies_at(
                uow.connection, *lineage, [entry.offset for entry in window.entries])}
            sends = store.sent_messages(uow.connection, ctx.principal_id,
                                        [receipt_id for entry in window.entries for receipt_id in entry.receipts])
            stored = {key: stored_key(uow, key) for entry in window.entries for key in entry.references or ()}
        records, targets, refs = [], [], []
        for entry, _ in visible(window.entries, replies, sends):
            if entry.speaker == SPEAKER_NOTICE:
                continue
            base = {'kind': 'native_entry', 'entry_id': entry.public_id(Lineage(*lineage, source['archive_id'])),
                    'provider': source['provider'], 'conversation_id': source['conversation_id'],
                    'receipt_id': source['receipt_id'], 'position': entry.offset, 'timestamp': entry.timestamp}
            if entry.speaker == SPEAKER_AGENT:
                references = [{'type': kind, 'id': identity, 'project_id': project}
                              for kind, identity, project in map(stored.get, entry.references or ())]
                records.append({**base, 'actor_kind': 'agent', 'source_kind': 'native_agent', 'text': entry.text,
                                'references': references, 'gaps': []})
                targets.extend(ref for ref in references if ref['type'] in LINKED)
            elif entry.speaker == SPEAKER_USER:
                def observed(uow):
                    _, _, _, ctx, session = gate._resolve(uow)
                    return observed_input(self.runtime, uow, ctx, session, source, entry.offset, entry.length)
                with self._reading('overseer.retention_drain.native') as uow:
                    linked = observed(uow)
                if linked is None:
                    records.append({**base, 'actor_kind': 'unknown', 'source_kind': 'native_user', 'text': None,
                                    'availability': 'redacted', 'gaps': [{'code': 'sensitivity_provenance_unresolved'}]})
                    continue
                adapter = input_source(self.runtime, linked)
                linked_refs = adapter.references(source, linked)
                for ref in linked_refs:
                    gate.authorize_source(ref)
                with self._reading('overseer.retention_drain.native') as uow:
                    refuse(observed(uow) != linked, 'evidence_unavailable', 'The observed owner input changed')
                    records.append(adapter.record(uow, linked, linked_refs, ctx=ctx, source=source, entry=entry, base=base))
                refs.extend(linked_refs)
        return records, refs, targets, {'before': window.older}, receipt

    def _signoff(self, gate, source, binding, cursor):
        signoff_id, namespace = source['signoff_id'], namespace_of(binding['review_project_id'])
        head = locate(namespace, 'signoff', signoff_id, signoff_id=signoff_id)
        gate.authorize_source(head)
        refs = gate.linked_sources()
        for ref in refs:
            gate.authorize_source(ref)
        sequence = cursor.get('note_sequence', 0)
        with self._reading('overseer.retention_drain.ref') as uow:
            row = self.runtime.signoffs._row(gate._resolve(uow)[3], signoff_id, uow)
            # Bodies are read only once each note is authorized.
            notes = uow.connection.execute('SELECT id FROM signoff_notes WHERE signoff_id=? AND sequence>? '
                                           'ORDER BY sequence LIMIT 50', (signoff_id, sequence)).fetchall()
        version = {key: row[key] for key in ('proposal_revision', 'payload_hash', 'status_revision')}
        records = []
        if cursor.get('version') != version:
            records.append({'kind': 'signoff', 'signoff_id': signoff_id, 'version': version, 'state': row['state'],
                            'presentation': row['preview_json'], 'response': row['decision_json'],
                            'superseded_by_id': row['superseded_by_id']})
            refs.append(head)
        for (note_id,) in notes:
            ref = locate(namespace, 'signoff_note', note_id, signoff_id=signoff_id, note_id=note_id)
            gate.authorize_source(ref)
            with self._reading('overseer.retention_drain.ref') as uow:
                ctx = gate._resolve(uow)[3]
                note = one(uow, '''SELECT id,sequence,body,created_by,created_at,refs_json FROM signoff_notes
                    WHERE id=? AND signoff_id=?''', note_id, signoff_id)
                refuse(note is None, 'evidence_unavailable', 'Linked Signoff note unavailable')
                note = dict(note)
                references = self.runtime.signoffs.notes.references(ctx, json.loads(note.pop('refs_json')), uow, strict=True)
            records.append({'kind': 'signoff_note', 'signoff_id': signoff_id, **note, 'references': references})
            sequence = note['sequence']
            refs.append(ref)
        return records, refs, _targets(binding), {'version': version, 'note_sequence': sequence,
                                                  'superseded_by_id': row['superseded_by_id']}

    def _task(self, gate, binding, cursor):
        namespace, task_id = binding['task_ref']['namespace'], binding['task_ref']['id']
        project = namespace['project_id']
        refs, records = [locate(namespace, 'task', task_id, task_id=task_id)], []
        gate.authorize_source(refs[0])
        after = cursor.get('after', ['', ''])
        with self._reading('overseer.retention_drain.task') as uow:
            gate._resolve(uow)
            rows = uow.connection.execute('''SELECT created_at,id FROM thread_messages
                WHERE project_id IS ? AND item_type='task' AND item_id=? AND (created_at,id)>(?,?)
                ORDER BY created_at,id LIMIT 50''', (project, task_id, *after)).fetchall()
        for row in rows:
            ref = locate(namespace, 'task_message', row['id'], task_id=task_id, message_id=row['id'])
            gate.authorize_source(ref)
            with self._reading('overseer.retention_drain.task') as uow:
                message = task_message(self.runtime, gate._resolve(uow)[3], uow, project, task_id, row['id'])
            records.append({'kind': 'task_message', 'task_id': task_id, 'message': message})
            refs.append(ref)
            after = list(row)
        return records, refs, _targets(binding), {'after': after}
