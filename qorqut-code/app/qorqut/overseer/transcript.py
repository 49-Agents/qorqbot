from dataclasses import replace

from qorqut.native_chat import store
from qorqut.native_chat.projection import (MAX_ENTRY_CHARS, SPEAKER_AGENT, SPEAKER_NOTICE, SPEAKER_USER, Lineage, Projector,
                                           ProjectorState)
from qorqut.native_chat.reader import bound_completion, proven_type
from qorqut_operations.contracts import DomainError

from .common import locate, namespace_of, one
from .journal import episode_id
from .provenance import native_event_id

MAX_ENTRIES = 1000
MAX_RECORDS = 2000
MAX_PAGE_BYTES = 8 * 1024 * 1024
# Sets, here and for the references: a type that is a JSON list or object raises and makes the transcript unavailable.
STARTED, ENDED = {'task_started', 'turn_started'}, {'task_complete', 'turn_complete', 'turn_aborted'}


def _holds_tool_result(value, payload, inner):
    if isinstance(value, dict) and value.get('type') == 'user':
        # Not checked to be a list: content that cannot be iterated makes the whole transcript unavailable.
        content = (value.get('message') or {}).get('content') or []
        if any(isinstance(item, dict) and item.get('type') == 'tool_result' for item in content):
            return True
    return inner == 'item_completed' and isinstance(payload.get('item'), dict) and payload['item'].get('type') == 'McpToolCall'


class _Reader:
    """Captures the entries of one conversation whose speaker is proven.

    blocked: what the agent now says may answer input of unknown origin, so its entries are withheld until a turn ends."""

    def __init__(self, scanner, scope, pre, identity, uow, row, archive, receipt):
        self.scanner, self.scope, self.uow, self.row = scanner, scope, uow, row
        self.namespace, self.identity, self.archive, self.receipt = pre['namespace'], identity, archive, receipt
        self.lineage = Lineage(*identity, receipt.archive_id)
        self.episode = episode_id(self.namespace, 'transcript', identity)
        owner = one(uow, "SELECT owner_principal_id FROM installation WHERE id='service'")
        self.owner_id = owner[0] if owner else None
        self.gaps, self.count, self.blocked = [], 0, False

    def unresolved(self, reason, offset):
        self.gaps.append({'code': 'unresolved_provenance', 'reason': reason, 'offset': offset})

    def read(self, start, projector):
        """Read one page; returns the saved position of the first record left, or None at the end."""
        records_read = 0
        with self.archive.iter_records(self.receipt, offset=start) as records:
            for record in records:
                if record.end > self.receipt.record_boundary:
                    break
                if (self.count >= MAX_ENTRIES or records_read >= MAX_RECORDS
                        or records_read and (self.scanner.expired() or record.end - start > MAX_PAGE_BYTES)):
                    return {'receipt_id': self.receipt.receipt_id, 'offset': record.offset,
                            'state': projector.state.dump(), 'blocked': self.blocked}
                records_read += 1
                if record.length > MAX_PAGE_BYTES:
                    self.unresolved('oversized_record', record.offset)
                    self.blocked = True
                elif record.kind == 'json':
                    self._record(record, projector)
                elif record.kind != 'blank':
                    self.unresolved(record.kind, record.offset)

    def _record(self, record, projector):
        value = record.value
        payload = value.get('payload', {}) if isinstance(value, dict) else {}
        inner = payload.get('type') if isinstance(payload, dict) else None
        if inner in STARTED:
            self.blocked = False
        projected = projector.feed(record)
        if _holds_tool_result(value, payload, inner):
            self.gaps.append({'code': 'tool_result_unresolved', 'offset': record.offset})
        for entry in projected.entries:
            self.count += 1
            self._entry(entry)
        if projected.completion is not None or inner in ENDED:
            self.blocked = False

    def _entry(self, entry):
        agent, provider, conversation = self.identity
        entry_id, offset = entry.public_id(self.lineage), entry.offset
        ref = locate(self.namespace, 'transcript_entry', entry_id, agent_id=agent, provider=provider,
                     conversation_id=conversation, archive_id=self.receipt.archive_id, receipt_id=self.receipt.receipt_id,
                     position=offset, length=entry.length, identity_kind=entry.identity_kind, identity_key=entry.key)
        self.scanner.access.authorize_source(ref)
        if entry.turn_end:
            replies = {reply['raw_offset']: reply for reply in store.replies_at(self.uow.connection, *self.identity, [offset])}
            if bound_completion(entry, replies) is None:
                return self.unresolved('unbound_completion', offset)
        if entry.speaker == SPEAKER_NOTICE:
            if entry.receipts:
                self.gaps.append({'code': 'tool_result_unresolved', 'offset': offset})
                return
            marker = store.conversation_markers(self.uow.connection, *self.identity, [entry.marker],
                                                self.row['transcript_path']).get(entry.marker)
            if entry.marker and proven_type(marker, entry.marker_type) is None:
                self.unresolved('unverified_marker', offset)
            self.blocked = True
            return
        originals, proof, text, actor_id, actor_kind, event_id = [], None, entry.text, agent, 'agent', entry_id
        if entry.speaker == SPEAKER_USER:
            evidence = self._input_evidence(entry)
            if evidence is None:
                self.blocked = True
                return
            originals, proof, text, actor_id, actor_kind, event_id = evidence
        elif entry.speaker != SPEAKER_AGENT or self.blocked:
            return
        if entry.references is not None:
            from qorqut.native_chat.user_input import stored_key
            entry = replace(entry, references=tuple(stored_key(self.uow, key) for key in entry.references))
            presented = self._presented(entry)
            if presented is None:
                return
            originals = [*originals, *presented]
        if entry.identity_kind == 'native_id' and event_id == entry_id:
            event_id = native_event_id(provider, conversation, entry.key)
        if len(text) >= MAX_ENTRY_CHARS:
            self.gaps.append({'code': 'transcript_entry_truncated', 'offset': offset})
            return
        self.scanner._save(
            self.scope, ref, {'speaker': entry.speaker, 'text': text, 'timestamp': entry.timestamp,
                              'references': list(entry.references) if entry.references is not None else None},
            revision=self.receipt.receipt_id, episode=self.episode, actor_id=actor_id, actor_kind=actor_kind,
            occurred_at=entry.timestamp, producer_id=actor_id, event_id=event_id, original_refs=originals,
            provenance=proof, archive=self.archive)

    def _input_evidence(self, entry):
        agent, provider, conversation = self.identity
        types = self.uow.connection.execute(
            '''SELECT i.input_type FROM native_inputs i JOIN native_sessions s ON s.id=i.session_id
            WHERE i.agent_id=? AND s.provider=? AND s.conversation_id=?
            AND json_type(i.evidence_json,'$.native_input_observed')='true'
            AND json_extract(i.evidence_json,'$.raw_offset')=? LIMIT 2''', (*self.identity, entry.offset)).fetchall()
        adapter = self.scanner.runtime.selection.owner_input_sources.get(types[0][0]) if len(types) == 1 else None
        if adapter is None:
            return self.unresolved('owner_source_unavailable', entry.offset)
        return adapter.evidence(
            self.scanner, self.uow, agent=agent, provider=provider, conversation=conversation, row=self.row, entry=entry,
            owner_id=self.owner_id, archive=self.archive, receipt=self.receipt, namespace=self.namespace, gaps=self.gaps)

    def _presented(self, entry):
        """The readable sources an entry presents, or None when one of them withholds the entry."""
        own, found = self.scanner.journal.overseer_ids, []
        for kind, identity, project in entry.references:
            if kind == 'delta' or kind == 'agent' and identity in own:
                return None
            if kind not in {'task', 'action', 'signoff', 'agent', 'document'}:
                return self.unresolved('presentation_reference', entry.offset)
            namespace = namespace_of(project) if project or kind == 'agent' else self.namespace
            found.append(locate(namespace, kind, identity, **{kind + '_id': identity}))
            if not self.scanner._readable(found[-1]):
                return self.unresolved('presentation_reference_forbidden', entry.offset)
            if kind == 'signoff':
                proposers = one(self.uow, 'SELECT proposer_agent_id,proposer_principal_id FROM signoffs WHERE id=?', identity)
                if proposers is None:
                    return self.unresolved('presentation_reference_missing', entry.offset)
                if own.intersection(proposers):
                    return None
        return found


def capture_transcript(scanner, scope, pre, part, identity, uow):
    row = one(uow, 'SELECT receipt_id,updated_at,complete,error_code,transcript_path FROM native_captures '
                   'WHERE agent_id=? AND provider=? AND conversation_id=?', *identity)
    if row is None or not row['receipt_id']:
        return [{'code': 'transcript_unavailable'}]
    pre['locator']['receipt_id'] = (part.bound or {}).get('receipt_id') or row['receipt_id']
    scanner.access.authorize_source(pre)
    archive, receipt = scanner._transcript_material(*identity, pre['locator']['receipt_id'], uow)
    reader, saved, start, state = _Reader(scanner, scope, pre, identity, uow, row, archive, receipt), part.position, 0, None
    if saved:
        try:
            earlier, start = archive.load_receipt(saved['receipt_id']), saved['offset']
            if ((earlier.agent_id, earlier.provider, earlier.conversation_id, earlier.archive_id)
                    != (*identity, receipt.archive_id) or type(start) is not int
                    or not 0 <= start <= min(earlier.record_boundary, receipt.record_boundary)):
                raise ValueError('invalid transcript continuation')
            if start:
                archive.read_raw(earlier, offset=0, limit=1)
            reader.blocked, state = bool(saved['blocked']), saved['state']
        except Exception as exc:
            raise DomainError('evidence_unavailable', 'Transcript continuation is unavailable') from exc
    projector = Projector(*identity[1:], state=ProjectorState.load(state) if state else None)
    try:
        following = reader.read(start, projector)
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError('evidence_unavailable', 'Transcript projection is unavailable') from exc
    part.save(following, done=following is None, bound={'receipt_id': receipt.receipt_id})
    gaps = reader.gaps
    if following:
        gaps.append({'code': 'transcript_continuation_pending', 'offset': following['offset']})
    if not row['complete']:
        gaps.append({'code': 'transcript_capture_incomplete'})
    if row['error_code']:
        gaps.append({'code': 'transcript_capture_error'})
    return gaps
