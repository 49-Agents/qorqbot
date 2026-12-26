import json

from qorqut.management.identity import installation_owner
from qorqut.native_chat import store as native_store
from qorqut.overseer.access import EvidenceAccess, _forbidden
from qorqut_operations.contracts import DomainError
from .store import first, query

kinds = ("telegram_owner_input", "telegram_message")
GLOBAL = {"kind": "global", "project_id": None}
PREFIX = "telegram:"
ASSOCIATION = {"association_kind": "host_reconciled_observation", "association_method": "exact_text_and_session_time_window",
               "processing_confirmed": False}


def _observed_input(uow, agent, provider, conversation, transcript, offset, owner):
    rows = query(
        uow, "SELECT i.*, json_type(i.evidence_json,'$.processing_confirmed') AS confirmed FROM native_inputs i "
        "JOIN native_sessions s ON s.id=i.session_id WHERE i.agent_id=? AND s.agent_id=? AND s.provider=? AND s.conversation_id=? "
        "AND (s.transcript_path IS NULL OR s.transcript_path=?) AND json_type(i.evidence_json,'$.native_input_observed')='true' "
        "AND json_extract(i.evidence_json,'$.raw_offset')=? LIMIT 2", agent, agent, provider, conversation, transcript, offset)
    if len(rows) != 1:
        return None
    row = rows[0]
    row["receipt_id"] = json.loads(row["evidence_json"]).get("receipt_id")
    exact = (row["input_type"], row["origin"], row["state"], row["reason"], row["confirmed"]) == (
        "telegram", "owner", "uncertain", "transcript_confirmed", "false")
    return row if exact and row["principal_id"] in (None, owner) and not row["sensitive"] and row["receipt_id"] else None


def _receipt(archive, receipt_id, agent, provider, conversation, archive_id, offset, length):
    """None or any exception means that it does not prove the whole range."""
    receipt = archive.load_receipt(receipt_id)
    proven = ((receipt.agent_id, receipt.provider, receipt.conversation_id, receipt.archive_id) == (agent, provider, conversation, archive_id)
              and receipt.record_boundary >= offset + length and len(archive.read_raw(receipt, offset=offset, limit=length).data) == length)
    return receipt if proven else None


def _readable(row):
    return row is not None and row["direction"] == "inbound" and not row["sensitive"] and not row["body_redacted"]


def _message(uow, message_id):
    return first(uow, "SELECT * FROM telegram_messages WHERE id=?", message_id)


def _owner_input(uow, input_id, owner, agent):
    row = first(uow, "SELECT * FROM telegram_owner_inputs WHERE id=?", input_id)
    exact = row and (row["owner_principal_id"], row["agent_id"]) == (owner, agent) and not row["sensitive"] and row["correlation_id"]
    return row if exact else None


def association(runtime, uow, ctx, session, source, position, length):
    owner, agent = installation_owner(uow), ctx.principal_id
    lineage = agent, source["provider"], source["conversation_id"]
    row = _observed_input(uow, *lineage, session["transcript_path"], position, owner)
    if row is None or not (row["source_key"] or "").startswith(PREFIX):
        return None
    telegram_id = row["source_key"].removeprefix(PREFIX)
    telegram = _owner_input(uow, telegram_id, owner, agent)
    if telegram is None or telegram["purpose"] == "signoff_reply":
        return None
    message = _message(uow, telegram["message_id"])
    if not _readable(message):
        return None
    if message["reply_to_id"] and (_message(uow, message["reply_to_id"]) or {}).get("agent_id") is None:
        return None
    profile = native_store.active_profile(uow.connection, agent, runtime.paths)
    try:
        archive = runtime.native_chat.indexer.archive(profile)
        if _receipt(archive, row["receipt_id"], *lineage, source["archive_id"], position, length) is None:
            return None
    except Exception:
        return None
    EvidenceAccess(runtime, ctx)._read(ctx, "agents_get", {"agent_id": agent}, None, uow)
    return {"native_input_id": row["id"], "source_key": row["source_key"], "session_id": row["session_id"],
            "accepted_at": row["created_at"], "owner_principal_id": owner, "native_principal_id": row["principal_id"],
            "telegram_id": telegram_id, "message_id": message["id"], "correlation_id": telegram["correlation_id"],
            "observed_receipt_id": row["receipt_id"], "position": position, "length": length}


def references(source, association):
    locator = {**{key: source[key] for key in ("agent_id", "provider", "conversation_id")}, "input_id": association["native_input_id"],
               **{key: association[key] for key in ("position", "length", "observed_receipt_id", "correlation_id")}}
    return [{"provider": "operations", "kind": kind, "namespace": GLOBAL, "record_id": association[key],
             "locator": {**locator, **({name: association[key]} if name else {})}}
            for kind, key, name in (("native_input", "native_input_id", None), (kinds[0], "telegram_id", "owner_input_id"),
                                    (kinds[1], "message_id", "message_id"))]


def authorize(self, ctx, kind, identity, loc, project, uow):
    """``self`` is the host's evidence access."""
    by_input = kind == "telegram_owner_input"
    if identity != loc.get("owner_input_id" if by_input else "message_id") or not by_input and not _readable(_message(uow, identity)):
        _forbidden()
    rows = query(uow, f"SELECT * FROM telegram_owner_inputs WHERE {'id' if by_input else 'message_id'}=? LIMIT 2", identity)
    owner = installation_owner(uow)
    if len(rows) != 1 or owner is None or rows[0]["owner_principal_id"] != owner or rows[0]["sensitive"]:
        _forbidden()
    agent = rows[0]["agent_id"]
    if by_input and loc.get("agent_id") != agent:
        _forbidden()
    self._agent(ctx, agent, uow)
    if project is not None or first(uow, "SELECT 1 FROM agent_profiles WHERE agent_id=?", agent) is None:
        _forbidden()


def evidence(self, uow, *, agent, provider, conversation, row, entry, owner_id, archive, receipt, namespace, gaps):
    """``self`` is the host's evidence collector."""
    def gap(reason):
        gaps.append({"code": "unresolved_provenance", "reason": reason, "offset": entry.offset})

    def authorized(kind, record_id, where=namespace, **locator):
        reference = self._locator(where, kind, record_id, **locator)
        self.access.authorize_source(reference)
        return reference
    native = _observed_input(uow, agent, provider, conversation, row["transcript_path"], entry.offset, owner_id)
    if native is None:
        return gap("unbound_native_input")
    try:
        observed = _receipt(archive, native["receipt_id"], agent, provider, conversation, receipt.archive_id, entry.offset, entry.length)
    except Exception:
        observed = None
    if observed is None:
        return gap("association_receipt_unavailable")
    input_ref = authorized("native_input", native["id"], agent_id=agent, provider=provider, conversation_id=conversation, input_id=native["id"])
    if not (native["source_key"] or "").startswith(PREFIX):
        return gap("telegram_source_missing")
    telegram_id = native["source_key"].removeprefix(PREFIX)
    telegram_ref = authorized("telegram_owner_input", telegram_id, owner_input_id=telegram_id, agent_id=agent)
    telegram = _owner_input(uow, telegram_id, owner_id, agent)
    if telegram is None:
        return gap("telegram_source_missing")
    message_ref = authorized("telegram_message", telegram["message_id"], message_id=telegram["message_id"])
    message = _message(uow, telegram["message_id"])
    if not _readable(message) or not isinstance(message["body"], str):
        return gap("telegram_message_unavailable")
    sources, text, overseers = [input_ref, telegram_ref, message_ref], message["body"], self.journal.overseer_ids
    if telegram["purpose"] == "signoff_reply":
        signoff_id, note_id = telegram["signoff_id"], telegram["correlation_id"]
        signoff = first(uow, "SELECT * FROM signoffs WHERE id=?", signoff_id)
        if signoff is None:
            return gap("signoff_source_missing")
        if signoff["proposer_agent_id"] in overseers or signoff["proposer_principal_id"] in overseers:
            return None
        project = signoff["review_project_id"]
        try:
            sources.append(authorized("signoff_note", note_id, {"kind": "project", "project_id": project} if project else GLOBAL,
                                      signoff_id=signoff_id, note_id=note_id))
        except DomainError:
            return gap("signoff_source_forbidden")
        note = first(uow, "SELECT body FROM signoff_notes WHERE id=? AND signoff_id=?", note_id, signoff_id)
        if note is None:
            return gap("signoff_source_missing")
        text = note["body"]
    elif message["reply_to_id"]:
        origin = (_message(uow, message["reply_to_id"]) or {}).get("agent_id")
        if origin is None:
            return gap("telegram_reply_origin_unknown")
        if origin in overseers:
            return None
    info = {**ASSOCIATION, "owner_principal_source": "telegram_owner_input", "owner_principal_ref": telegram_ref,
            "native_principal_id": native["principal_id"], "native_input_ref": input_ref, "owner_input_ref": telegram_ref,
            "receipt_ref": {"archive_id": observed.archive_id, "receipt_id": observed.receipt_id,
                            "offset": entry.offset, "length": entry.length}}
    return sources, info, text, owner_id, "human", telegram["correlation_id"]


def reconcile(uow, row, entry, evidence):
    if not row["source_key"].startswith(PREFIX):
        return
    inputs = uow.repository("telegram_owner_inputs")
    source = inputs.get(row["source_key"].removeprefix(PREFIX))
    if source and source["agent_id"] == row["agent_id"] and source["state"] in ("submitting", "uncertain"):
        inputs.update(source["id"], {"state": "submitted", "error_code": None, "deferral_reason": None, "next_attempt_at": None,
                                     "submitted_at": entry.timestamp, "receipt_json": evidence}, expected_revision=source["revision"])


def record(uow, linked, linked_refs, *, ctx, source, entry, base):
    message = _message(uow, linked["message_id"])
    if not _readable(message) or not isinstance(message["body"], str):
        raise DomainError("evidence_unavailable", "The original owner input is unavailable")
    owner_source = {
        **ASSOCIATION, "agent_id": ctx.principal_id, "source_kind": "telegram", "owner_principal_source": "telegram_owner_input",
        "owner_principal_ref": linked_refs[1], "provider": source["provider"], "conversation_id": source["conversation_id"],
        **{key: linked[key] for key in ("native_input_id", "owner_principal_id", "session_id", "source_key", "accepted_at",
                                        "native_principal_id")},
        "observed_receipt": {"archive_id": source["archive_id"], "receipt_id": linked["observed_receipt_id"],
                             "offset": entry.offset, "length": entry.length}}
    return {**base, **ASSOCIATION, "actor_kind": "human", "source_kind": "telegram_owner", "text": message["body"],
            "owner_source": owner_source, "observed_receipt_id": linked["observed_receipt_id"], "length": entry.length, "gaps": []}


def owner_predicate():
    """SQL over the host's aliases: ``i`` is the native input and ``x`` the installation."""
    return ("(i.input_type='telegram' AND (i.principal_id IS NULL OR i.principal_id=x.owner_principal_id) AND EXISTS (SELECT 1 FROM "
            "telegram_owner_inputs t WHERE i.source_key='telegram:'||t.id AND t.agent_id=i.agent_id AND t.owner_principal_id=x.owner_principal_id))")


def queued(uow, agent_id, since):
    """Whether an owner input is still to be typed to this agent and the worker has looked at it since ``since``: the inbox
    notices wait behind it. Not behind one whose attempt broke (``internal_error``), which may never be typed."""
    return uow.connection.execute(
        "SELECT 1 FROM telegram_owner_inputs WHERE agent_id=? AND state IN ('queued','submitting') "
        "AND COALESCE(deferral_reason,'')!='internal_error' "
        "AND julianday(COALESCE(next_attempt_at,updated_at))>=julianday(?) LIMIT 1", (agent_id, since)).fetchone() is not None
