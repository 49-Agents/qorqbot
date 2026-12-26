"""Confirms uncertain connector and Todo reminder inputs from exact archived entries; submits nothing."""

import json

from . import store
from .contracts import STATE_UNCERTAIN, TYPE_NUDGE, aware_time
from .projection import Projector, ProjectorState, SPEAKER_NOTICE, SPEAKER_USER, marker_text
from .reader import whole_records


def _expected(row):
    if row["input_type"] == TYPE_NUDGE:
        speaker, text = SPEAKER_NOTICE, marker_text(row["marker"], TYPE_NUDGE, row["body"])
    else:
        speaker, text = SPEAKER_USER, row["body"]
    return speaker, text, aware_time(row["created_at"]), aware_time(row["ended_at"])


def _holds(entry, row, speaker, text, created, ended) -> bool:
    when = aware_time(entry.timestamp)
    return bool((entry.speaker, entry.text) == (speaker, text) and when and created and created <= when
                and (not row["ended_at"] or ended and when <= ended))


class DeliveryReconciler:
    def __init__(self, runtime):
        self.runtime = runtime
        self.offsets = {}  # (archive id, input id) -> (scanned up to, whether the projector was bound there)

    def step(self, archive, session, receipt):
        sources = self.runtime.selection.owner_input_sources
        with self.runtime.database.read() as uow:
            pending = store.rows(uow.connection.execute(
                "SELECT i.*, s.ended_at FROM native_inputs i JOIN native_sessions s ON s.id=i.session_id "
                "WHERE i.agent_id=? AND s.provider=? AND s.conversation_id=? AND s.transcript_path=? "
                f"AND (i.input_type IN ({','.join('?' * len(sources)) or 'NULL'}) OR "
                "(i.input_type='inbox_nudge' AND i.origin='system' AND i.marker IS NOT NULL "
                "AND i.source_key='attention:'||json_extract(i.metadata_json,'$.attention_reminder'))) "
                "AND i.state='uncertain' AND i.sensitive=0 AND i.body IS NOT NULL ORDER BY i.sequence",
                (session["agent_id"], session["provider"], session["conversation_id"], session["transcript_path"], *sources)))
            if not pending:
                return
            # An entry is the evidence of one input: of two with the same text, only one was recorded.
            used = {row[0] for row in uow.connection.execute(
                "SELECT json_extract(i.evidence_json,'$.raw_offset') FROM native_inputs i JOIN native_sessions s ON s.id=i.session_id "
                "WHERE i.agent_id=? AND s.provider=? AND s.conversation_id=? AND s.transcript_path=? "
                "AND i.state='uncertain' AND i.reason='transcript_confirmed'",
                (session["agent_id"], session["provider"], session["conversation_id"], session["transcript_path"]))}
        scanned = {row["id"]: self.offsets.get((receipt.archive_id, row["id"]), (0, False)) for row in pending}
        start = consumed = min(offset for offset, _ in scanned.values())
        if start >= receipt.record_boundary:
            return
        # Behind a Codex ``session_meta`` the scan is bound only when that was established at this very offset.
        projector = Projector(session["provider"], session["conversation_id"], ProjectorState(bound=(start, True) in scanned.values()))
        expected = [(row, _expected(row)) for row in pending]
        confirmed, matched = [], set()
        for record in whole_records(archive, receipt, receipt.record_boundary, most=20_000, offset=start):
            entry, consumed = projector.feed(record).entry, record.end
            if entry and not entry.partial and entry.offset not in used:
                for row, wanted in expected:
                    if row["id"] not in matched and _holds(entry, row, *wanted):
                        confirmed.append((row, entry))
                        matched.add(row["id"])
                        break
        if confirmed:
            with store.writes(self.runtime, "native_chat.delivery_reconcile") as uow:
                for row, entry in confirmed:
                    evidence = {**json.loads(row["evidence_json"]), "receipt_id": receipt.receipt_id, "raw_offset": entry.offset,
                                "native_input_observed": True, "native_input_observed_at": entry.timestamp,
                                "processing_confirmed": False}
                    if store.settle_input(uow.connection, row["id"], STATE_UNCERTAIN, "transcript_confirmed", evidence,
                                          (STATE_UNCERTAIN,)):
                        uow.connection.execute("UPDATE native_inputs SET body=NULL WHERE id=?", (row["id"],))
                        adapter = sources.get(row["input_type"])
                        if adapter is not None:
                            adapter.reconcile(uow, row, entry, evidence)
        # Only after the settlement, so a crash checks the same records again.
        for identity, (offset, _) in scanned.items():
            if identity in matched:
                self.offsets.pop((receipt.archive_id, identity), None)
            elif consumed >= offset:
                self.offsets[receipt.archive_id, identity] = consumed, projector.bound
