import base64
import hashlib
import json

from qorqut_context.integration.filing import envelope
from qorqut_context.integration.filing.admission import versions as source_lineage
from qorqut_context.integration.filing.filing import document_metadata, event_metadata
from qorqut_context.integration.queue.queue import general_arguments
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.documents.serialization import document_bytes, split_document

from .analysis import validate_item
from .intake import snapshot as intake_snapshot
from .legacy import RETIRED_MESSAGE


def _names(text):
    return frozenset(text.split())


ENGINE_TABLES = _names("learning_issues learning_issue_candidates learning_issue_actions learning_issue_links "
                       "learning_engine_packages learning_engine_enrollments learning_engine_state")
ENGINE_KEYS = _names("engine engine_id engine_scope_id issue_id issue_revision package_revision package_hash package_json "
                     "engine_status material_evidence_revision")
EDIT_KEYS = _names("scope bucket tag text")
RUN_KEYS = _names("id cores started finished supersession_mode processed processed_by_source items dedup errors diagnostics "
                  "partial status source_states paused_sources cost_usd max_usd job_id")
DECISION = _names("candidate_id state feedback changes_json decided_by created_at updated_at")
HISTORY = _names("id candidate_id event actor_id before_json after_json created_at")
JOB = _names("id project_id target_namespace kind principal_id initiated_by_principal_id arguments_json definition_ref_json "
             "dedupe_key state")
SCAN = _names("session_id transcript_hash state_json updated_at")
NEW_CANDIDATE, CANDIDATE_JSON = _names("id candidate_json"), _names("candidate_json")

# operation -> table -> action -> the fields it may prepare
_REVIEW = {"learning_candidates": {"update": _names("candidate_json updated_at filing_json")},
           "learning_decisions": {"insert": DECISION, "update": DECISION}, "learning_history": {"insert": HISTORY}}
LEARNING_EFFECTS = {
    **dict.fromkeys(("learnings_review", "learnings_edit", "learnings_decide"), _REVIEW),
    "learnings_keep_both": {
        "learning_candidates": {"insert": NEW_CANDIDATE, "update": CANDIDATE_JSON},
        "learning_decisions": {"update": _names("state feedback changes_json decided_by updated_at")},
        "learning_history": {"insert": HISTORY}},
    "learnings_record_batch": {
        "learning_candidates": {"insert": NEW_CANDIDATE, "update": CANDIDATE_JSON},
        "learning_decisions": {"insert": DECISION}, "learning_scan_state": {"insert": SCAN, "update": SCAN},
        "learning_runs": {"insert": _names("id result_json")}, "learning_history": {"insert": HISTORY}},
    "learnings_extract": {"jobs": {"insert": JOB}}}
# What accepting a learning files into Context: table -> action -> the fields it prepares, all of them required.
FILING_EFFECTS = {
    "documents": {
        "insert": _names("id project_id namespace owning_agent_id kind path content_hash metadata_json source_refs_json "
                         "availability created_at updated_at"),
        "update": _names("kind path content_hash metadata_json source_refs_json updated_at")},
    "context_source_versions": {"insert": _names(
        "id project_id source_kind source_id source_revision operation source_path source_digest retracts_revision created_by")},
    "context_filings": {"insert": _names(
        "id project_id source_version_id request_id job_id program_id program_version definition_digest worker_id "
        "initiated_by input_id")},
    "context_inputs": {"insert": _names("id project_id input_kind operation payload_json submitted_by created_at")},
    "jobs": {"insert": JOB}}
PRIMARY_KEYS = {**dict.fromkeys((*_REVIEW, *FILING_EFFECTS, "learning_runs"), "id"),
                "learning_decisions": "candidate_id", "learning_scan_state": "session_id"}
STORED_NAMES = {"learning_candidates": ("change", "record"), "learning_decisions": ("change", "decision"),
                "learning_runs": ("run", "run")}
INDEX_PATH = "context/INDEX.md"
MAX_DEPTH = 100


def _refusal(message):
    return DomainError("forbidden", f"{RETIRED_MESSAGE} {message}")


def _need(ok, message):
    if not ok:
        raise _refusal(message)


def _object(value, what):
    value = plain(value)
    _need(isinstance(value, dict), f"{what} is not a JSON object.")
    return value


def _values(change, what):
    try:
        values = plain(change.values)
    except (TypeError, ValueError) as exc:
        raise _refusal(f"{what} is not plain JSON.") from exc
    _need(isinstance(values, dict), f"{what} is not an object.")
    return values


def _text(value, what):
    _need(isinstance(value, str) and value, f"{what} is not a non-empty string.")
    return value


def _identifier(value, what):
    _need(len(_text(value, what)) == 36, f"{what} does not have the Context identifier shape.")
    return value


def _positive(value, what):
    _need(type(value) is int and value >= 1, f"{what} is not a positive integer.")


def _digest(value, what):
    _need(len(_text(value, what)) == 64 and not set(value) - set("0123456789abcdef"), f"{what} is not a SHA-256 digest.")
    return value


def _supported(values, fields, what):
    unsupported = sorted(set(values) - fields)
    _need(not unsupported, f"{what} fields: {', '.join(unsupported)}.")


def _has_engine(value, depth=0):
    if depth > MAX_DEPTH:
        raise DomainError("forbidden", "A prepared learning value is nested too deeply to inspect")
    if isinstance(value, dict):
        return not ENGINE_KEYS.isdisjoint(value) or any(_has_engine(item, depth + 1) for item in value.values())
    return isinstance(value, list) and any(_has_engine(item, depth + 1) for item in value)


def _no_engine(value, what):
    _need(not _has_engine(value), f"{what} carries a procedural engine projection.")


def _is_context(state):
    return state.get("bucket") == "context"


def _effective(candidate, decision):
    changes = plain((decision or {}).get("changes_json"))
    return {**(candidate or {}), **(changes if isinstance(changes, dict) else {})}


def _decision_changes(value):
    changes = _object(value, "A prepared decision change set")
    _supported(changes, EDIT_KEYS, "A prepared decision carries unsupported change")
    _need(changes.get("bucket", "context") == "context", "A prepared decision may not classify a factual record as procedural.")
    _no_engine(changes, "A prepared decision")


def _frozen_markdown(core, evidence, session):
    """The text to check an embedded copy's quotes against; refuses a core whose quotes validate_item would not check."""
    copy, frozen = "An embedded earlier learning snapshot", "in its frozen core."
    header = core.get("header")
    _need(isinstance(header, dict) and header.get("session") == session, f"{copy} names another session than its frozen core.")
    if "evidence_blocks" in core:
        blocks, source = core["evidence_blocks"], core.get("source")
        _need(isinstance(blocks, dict) and blocks and all(
            isinstance(block, dict) and isinstance(block.get("role"), str) and isinstance(block.get("text"), str)
            for block in blocks.values()), f"{copy} has malformed contribution blocks {frozen}")
        _need(isinstance(source, dict) and all(isinstance(source.get(key), str) and source[key] for key in ("kind", "id")),
              f"{copy} has no actual source {frozen}")
        _need(evidence.get("source") == source, f"{copy} carries another source than its frozen core.")
        return core.get("markdown")
    _need("source" not in core and "source_key" not in core and "source" not in evidence,
          f"{copy} has an incomplete structured source {frozen}")
    markdown = core.get("markdown")
    _need(isinstance(markdown, str) and markdown.strip(), f"{copy} has no frozen transcript to check its quotes against.")
    return markdown


class _Plan:
    """A plan's prepared effects over the stored rows of the caller's scope, the only scope a record effect may name."""

    def __init__(self, ctx, plan, uow, source_bytes):
        self.ctx, self.plan, self.uow, self.source_bytes = ctx, plan, uow, source_bytes
        self.project, self.operation = ctx.project_id, plan.operation_name
        self.prepared = {table: {} for table in PRIMARY_KEYS}  # table -> identity -> (change, values)
        self.filing = {table: {} for table in FILING_EFFECTS}  # the same for the composed Context filing
        self.candidates, self.runs = {}, {}  # identity -> the prepared JSON
        self.files, self.rows, self.embedded = [], {}, {}
        self.order = {}  # (table, identity) -> its position among the record effects
        allowed = LEARNING_EFFECTS.get(self.operation)
        _need(allowed, "A saved change names an operation outside the factual learning contract.")
        self.type_effects(allowed, allowed is _REVIEW)
        _need(not any(self.filing.values()) or type(source_bytes) is int and source_bytes >= 1,
              "A prepared Context filing requires the actual positive configured Context source limit.")

    def type_effects(self, allowed, files):
        named = set()
        for change in self.plan.changes:
            resource, action = change.resource, change.action
            table, identity = resource.resource_type, resource.resource_id
            if change.kind == "file":
                _need(files, "This learning operation has no prepared file effect.")
                key = table, resource.project_id, identity
                _need(key not in named, "A saved learning change prepares the same file twice.")
                named.add(key)
                self.files.append(change)
                continue
            _need(change.kind == "record", "A retained learning change may only carry record or document effects.")
            _need(resource.project_id == self.project, "A prepared learning effect targets another scope.")
            effect = f"A prepared {table} effect"
            values = _values(change, effect)
            _need(table not in ENGINE_TABLES, "A saved learning change targets a removed procedural engine record.")
            _need(table in PRIMARY_KEYS, "A saved learning change targets a table outside the supported learning contract.")
            _need((table, identity) not in self.order, "A saved learning change prepares the same stored record twice.")
            self.order[table, identity] = len(self.order)
            key = PRIMARY_KEYS[table]
            if action == "insert":
                _need(values.get(key) is not None, f"A prepared {table} insert omits its primary key.")
                _need(values[key] == identity, f"A prepared {table} insert names another stored record.")
            else:
                _need(action == "update", f"This learning operation never prepares the action {action} on {table}.")
                _need(key not in values, f"A prepared {table} update may not mutate its primary key.")
                _need("project_id" not in values, f"A prepared {table} update may not mutate its stored scope.")
            _need(values.get("project_id", self.project) == self.project, f"{effect} names another scope.")
            own = table in allowed
            _need(own or files and table in FILING_EFFECTS, "A saved learning change targets a record this operation never writes.")
            fields = (allowed if own else FILING_EFFECTS)[table].get(action)
            _need(fields is not None, f"This learning operation never prepares a {action} on {table}.")
            _supported(values, fields, f"{effect} carries unsupported")
            (self.prepared if own else self.filing)[table][identity] = change, values
            if own:
                self.check_learning(table, identity, values)

    def check_learning(self, table, identity, values):
        if table == "learning_candidates":
            candidate = self.candidates[identity] = _object(values.get("candidate_json"), "A prepared candidate")
            _need(not _has_engine(candidate), "A retained learning change may not write a procedural engine projection.")
        elif table == "learning_decisions":
            _decision_changes(values.get("changes_json", {}))
        elif table == "learning_runs":
            run = self.runs[identity] = _object(values.get("result_json"), "A prepared learning run")
            _need(run.get("id") == identity, "A prepared learning run names another identity.")
            _need(isinstance(run.get("cores"), dict), "A prepared learning run has no extraction cores.")
            _supported(run, RUN_KEYS, "A prepared learning run carries unsupported")
            _no_engine(run, "A prepared learning run")
        elif table == "learning_scan_state":
            _no_engine(_object(values.get("state_json"), "A prepared scan state"), "A prepared scan state")

    def stored(self, table, identity):
        """The stored row or None, once it is consistent with the action prepared for it."""
        if (table, identity) not in self.rows:
            row = self.uow.repository(table, project_id=self.project).get(identity)
            if identity in self.prepared[table]:
                action, (what, noun) = self.prepared[table][identity][0].action, STORED_NAMES[table]
                _need(action != "insert" or row is None, f"A prepared learning {what} inserts an existing {noun}.")
                _need(action != "update" or row is not None, f"A prepared learning {what} updates an unknown {noun}.")
            self.rows[table, identity] = row
        return self.rows[table, identity]

    def candidate(self, identity):
        if identity in self.candidates:
            return self.candidates[identity]
        row = self.stored("learning_candidates", identity)
        return plain(row["candidate_json"]) if row else None

    def decision(self, identity):
        if identity not in self.prepared["learning_decisions"]:
            return self.stored("learning_decisions", identity)
        change, values = self.prepared["learning_decisions"][identity]
        return {**(self.stored("learning_decisions", identity) or {}), **values} if change.action == "update" else values

    def state(self, identity):
        """The candidate as it reads after the plan, None when there is none."""
        candidate = self.candidate(identity)
        return None if candidate is None else _effective(candidate, self.decision(identity))

    def validate(self):
        written = sorted({*self.candidates, *self.prepared["learning_decisions"]})
        accepted = [identity for identity in written if (self.decision(identity) or {}).get("state") == "accepted"
                    and _is_context(self.state(identity) or {})]
        if self.files or any(self.filing.values()):
            _need(accepted, "A prepared file or filing effect requires an accepted factual Context decision in the same plan.")
            _need(len(accepted) == 1, "A prepared Context filing must correspond to exactly one accepted factual learning record.")
            self.check_filing(accepted[0])
        for identity in written:
            row, before = self.stored("learning_candidates", identity), None
            if row:
                before = _effective(row["candidate_json"], self.stored("learning_decisions", identity))
            after = self.state(identity)
            if before is not None:
                _need(not _has_engine(row["candidate_json"]), "A retained learning change targets an engine-linked record.")
                _need(_is_context(before),
                      "A retained learning change may not modify a historical procedural or unclassified record.")
                self.check_links(before)
            _need(after is not None, "A prepared learning effect has no resolvable candidate.")
            _need(_is_context(after), "A retained learning change may only write a factual Context candidate.")
            self.check_links(after)
            _decision_changes((self.decision(identity) or {}).get("changes_json") or {})
        for _, values in self.prepared["learning_history"].values():
            self.check_history(values)
        for jobs, kind in ((self.prepared, "learnings.extract"), (self.filing, "context.file")):
            for _, values in jobs["jobs"].values():
                self.check_job(values, kind)

    def check_history(self, values):
        entry = "A prepared learning history record"
        _need(HISTORY <= set(values), f"{entry} is incomplete.")
        _need(values["event"] == self.operation, f"{entry} names another event.")
        _need(values["actor_id"] == self.ctx.principal_id, f"{entry} attributes another actor.")
        identity = values["candidate_id"]
        _need(isinstance(identity, str) and identity, f"{entry} has no target candidate.")
        after = self.state(identity)
        _need(after is not None, f"{entry} targets an unknown learning record.")
        _need(_is_context(after), f"{entry} targets a historical procedural record.")
        _need(not _has_engine(after), f"{entry} targets an engine-linked record.")
        change, _ = self.prepared["learning_candidates"].get(identity, (None, None))
        for side in ("before_json", "after_json"):
            snapshot = _object(values[side], "A prepared history snapshot")
            _no_engine(snapshot, "A prepared history snapshot")
            if side == "before_json" and change and change.action == "insert" and not any(
                    value is not None for value in snapshot.values()):
                continue  # nothing existed before this insert restored an embedded earlier item
            if "bucket" in snapshot:
                _need(_is_context(snapshot), "A retained learning change may not record procedural history.")
            else:
                _need(self.operation in ("learnings_keep_both", "learnings_record_batch"),
                      "A prepared history snapshot omits the factual bucket of a full learning item.")
            self.check_links(snapshot)

    def check_job(self, values, kind):
        _need(JOB <= set(values), "A prepared learning job is incomplete.")
        _need(values["project_id"] == self.project, "A prepared learning job targets another scope.")
        _need(values["kind"] == kind, "A prepared learning job queues an unsupported program.")
        definition = _object(values["definition_ref_json"], "A prepared job definition")
        _need(definition.get("id") == kind, "A prepared learning job definition names another program.")
        _object(values["arguments_json"], "A prepared job argument set")
        _no_engine(values, "A prepared learning job")

    # Relations

    def check_links(self, state, seen=None, depth=0):
        """Refuses a relation of ``state``, however deep, that does not lead to factual learnings only."""
        seen = set() if seen is None else seen
        _need(depth <= MAX_DEPTH, "A prepared learning relation is nested too deeply to inspect.")
        links = []  # (reference, whether it may be a complete embedded copy)

        def replacement(holder):
            supersession = holder.get("supersession")
            if isinstance(supersession, dict) and supersession.get("replacement_id") is not None:
                links.append((supersession["replacement_id"], False))

        for relation in state.get("reconciliations") or []:
            _need(isinstance(relation, dict) and "earlier" in relation, "A prepared learning relation is malformed.")
            links.append((relation["earlier"], True))
            replacement(relation)
        links += [(state[key], False) for key in ("reconciled_into", "superseded_by") if state.get(key) is not None]
        replacement(state)
        for link, may_embed in links:
            target = link.get("id") if isinstance(link, dict) else link
            _need(isinstance(target, str) and target, "A prepared learning relation names an unresolved candidate.")
            if isinstance(link, dict):
                _need(link.get("bucket") in (None, "context") and not _has_engine(link),
                      "A prepared learning relation embeds a procedural or engine-linked candidate.")
                # Stored or prepared state is authoritative; only a copy without any is proved from itself.
                alone = may_embed and self.candidate(target) is None and self.decision(target) is None
                if alone:
                    self.check_embedded(state, link)
                self.check_links(link, seen, depth + 1)
                if alone:
                    continue
            self.check_target(target, seen, depth + 1)

    def check_target(self, identity, seen, depth):
        _need(depth <= MAX_DEPTH, "A prepared learning relation is nested too deeply to inspect.")
        if identity in seen:
            return
        seen.add(identity)
        after = self.state(identity)
        _need(after is not None, "A prepared learning relation names an unknown learning record.")
        _need(not _has_engine(self.candidate(identity)), "A prepared learning relation names an engine-linked record.")
        _need(_is_context(after), "A prepared learning relation names a historical procedural record.")
        self.check_links(after, seen, depth + 1)

    def check_embedded(self, owner, link):
        """Proves a complete ``earlier`` copy against the frozen extraction core of its own run."""
        name = "An embedded earlier learning"
        identity, copy = _identifier(link.get("id"), f"{name} identity"), _object(link, f"{name} snapshot")
        text = json.dumps(copy, sort_keys=True, separators=(",", ":"))
        known = self.embedded.get(identity)
        if known is None:
            _need(_is_context(copy), f"{name} snapshot must explicitly be a complete factual Context item.")
            _no_engine(copy, f"{name} snapshot")
        else:
            _need(known == text, "A prepared learning plan embeds conflicting copies of one earlier learning record.")
        _need(copy.get("scope") == owner.get("scope"), f"{name} snapshot belongs to another scope than its relation.")
        if known is not None:
            return
        run_id, evidence = _text(copy.get("run"), f"{name} run"), copy.get("evidence")
        _need(isinstance(evidence, dict), f"{name} snapshot has no evidence.")
        _need(evidence.get("run", run_id) == run_id, f"{name} snapshot names two different runs.")
        session = _text(evidence.get("session"), f"{name} session")
        row, run = self.stored("learning_runs", run_id), self.runs.get(run_id)
        if run is None:
            _need(row is not None, f"{name} snapshot names a run that is neither stored nor prepared.")
            run = _object(row["result_json"], "A stored learning run")
        cores = run.get("cores")
        core = cores.get(session) if isinstance(cores, dict) else None
        _need(isinstance(core, dict), f"{name} snapshot has no frozen extraction core in its run.")
        markdown = _frozen_markdown(core, evidence, session)
        try:
            validate_item(copy, markdown, source_core=core)
        except ValueError as exc:
            raise _refusal(f"{name} snapshot is not supported by its frozen evidence: {exc}") from exc
        self.embedded[identity] = text

    # The composed Context filing: one provenance chain bound to the one accepted learning

    def document(self, identity):
        """The document row as it reads after the plan."""
        change, values = self.filing["documents"][identity]
        stored = self.uow.repository("documents", project_id=self.project).get(identity)
        if change.action == "insert":
            _need(stored is None, "A prepared Context document insert would replace an existing document.")
            return values
        _need(stored is not None, "A prepared Context document update names an unknown document.")
        _need(stored.get("kind") == values.get("kind"), "A prepared Context document update changes its immutable kind.")
        _need((values.get("kind"), values.get("path")) == ("context_index", INDEX_PATH),
              "A prepared Context document update is not the generated index.")
        return {**stored, **values}

    def check_filing(self, identity):
        project, actor = self.project, self.ctx.principal_id
        initiator = self.ctx.initiated_by_principal_id if self.ctx.principal_kind == "system" else actor
        documents = self.filing["documents"]
        chain = [self.filing[table] for table in ("jobs", "context_source_versions", "context_filings", "context_inputs")]
        _need(all(len(effects) == 1 for effects in chain),
              "A prepared Context intake does not carry exactly one version, filing, input and job.")
        (job_id, job), (version_id, version), (filing_id, filing), (input_id, entry) = (
            (key, values) for effects in chain for key, (_, values) in effects.items())

        change, values = self.prepared["learning_candidates"].get(identity, (None, {}))
        if "filing_json" in values:
            accepted = _object(values["filing_json"], "A prepared candidate filing")
        else:
            row = self.stored("learning_candidates", identity) or {}
            accepted = _object(row.get("filing_json") or {}, "A stored candidate filing")
        upload_id, snapshot = accepted.get("upload_id"), accepted.get("snapshot_hash")
        _need(all(isinstance(value, str) and value for value in (upload_id, accepted.get("job_id"), snapshot)),
              "An accepted factual record carries no complete Context filing identity.")
        change, values = documents.get(upload_id, (None, {}))
        _need(change and change.action == "insert" and values.get("kind") == "context_upload",
              "An accepted factual record has no prepared Context upload document.")
        indexes = [key for key, (_, values) in documents.items() if key != upload_id and values.get("kind") == "context_index"]
        _need(len(indexes) <= 1 and all(documents[key][1].get("path") == INDEX_PATH for key in indexes),
              "A prepared Context index document is unsupported.")
        _need(len(documents) == 1 + len(indexes), "A prepared Context intake carries an unsupported extra document.")
        for table, effects in self.filing.items():
            for change, values in effects.values():
                missing = sorted(FILING_EFFECTS[table][change.action] - set(values))
                _need(not missing, f"A prepared {table} effect omits required fields: {', '.join(missing)}.")

        states = {key: self.document(key) for key in (upload_id, *indexes)}
        upload = states[upload_id]
        metadata, refs = _object(upload["metadata_json"], "A prepared upload metadata"), upload["source_refs_json"]
        _need(refs == [{"resource_type": "learning_candidates", "resource_id": identity, "project_id": project}],
              "A prepared Context upload does not reference exactly its accepted factual record.")
        name = "A prepared Context document"
        for state in states.values():
            _text(state.get("path"), f"{name} path")
            _digest(state.get("content_hash"), f"{name} content hash")
            _object(state.get("metadata_json"), f"{name} metadata")
            _need(isinstance(state.get("source_refs_json"), list), f"{name} has no source reference list.")
            _need(state.get("project_id") == project and state.get("namespace") == (project or "global"),
                  f"{name} has another scope or namespace.")
            _need(state.get("owning_agent_id") is None, f"{name} has an unsupported owning agent.")
            _need(state.get("availability") in ("ready", "applying"), f"{name} is not in a live file state.")
            _text(state.get("created_at"), f"{name} creation time")
            _text(state.get("updated_at"), f"{name} update time")
        _need(metadata.get("by") == actor, "A prepared Context upload was authored by another principal.")
        _need((metadata.get("format"), metadata.get("source")) == ("learning-v1", "accepted-learning"),
              "A prepared Context upload has unsupported source metadata.")
        _need(_digest(snapshot, "The accepted learning snapshot")
              == _digest(metadata.get("source_snapshot_hash"), "The prepared upload snapshot"),
              "A prepared Context upload is not the accepted factual snapshot.")
        _need(upload["path"].startswith("context/_inbox/") and upload["path"].endswith(".md"),
              "A prepared Context upload has an unsupported path.")
        for index in map(states.get, indexes):
            _need(index["source_refs_json"] == [], "A prepared Context index carries an unsupported reference.")
            _need(index["metadata_json"].get("generated") is True and index["metadata_json"].get("tree") == "context",
                  "A prepared Context index document is unsupported.")

        decision = self.decision(identity) or {}
        body, digest = intake_snapshot({**self.state(identity), "id": identity, "project_id": project, "decision": {
            "state": decision.get("state"), "note": decision.get("feedback")}})
        _need(snapshot == digest, "An accepted factual record carries a different learning snapshot than its effective state.")
        source_metadata = document_metadata(upload["kind"], metadata, refs)
        source_digest = envelope.fingerprint(envelope.source_document(body, source_metadata))
        source_path = f"foundation/documents/{upload_id}.txt"

        def matches(values, **expected):
            return all(values.get(key) == value for key, value in expected.items())

        name = "A prepared Context source version"
        _identifier(version_id, "A prepared Context version identity")
        _identifier(version["source_id"], "A prepared Context source id")
        _need(matches(version, source_id=upload_id, source_kind="document", operation="add", retracts_revision=None),
              f"{name} does not admit the accepted upload.")
        _positive(version["source_revision"], "A prepared Context source revision")
        _need(version["source_revision"] == 1, f"{name} is not the first revision of its new source.")
        _need(_text(version["created_by"], "A prepared Context source creator") == actor, f"{name} attributes another creator.")
        _need(matches(version, source_path=source_path, source_digest=source_digest),
              f"{name} does not record its exact accepted source digest.")
        _need(not source_lineage(self.uow, "document", upload_id),
              "A prepared Context source already has stored lineage; this is not a new upload.")

        name = "A prepared Context filing"
        _identifier(filing_id, f"{name} identity")
        _need(len(_text(filing["request_id"], f"{name} request")) <= 200,
              f"{name} request is longer than its stored contract permits.")
        for field in ("job_id", "source_version_id", "input_id"):
            _identifier(filing[field], f"{name} {field}")
        _need(matches(filing, job_id=job_id, source_version_id=version_id, input_id=input_id),
              f"{name} is not bound to its prepared version, input and job.")
        _need(matches(filing, program_id="context.file", worker_id=job["principal_id"], initiated_by=initiator),
              f"{name} is not bound to its registered program and attributed caller.")
        definition = _object(job["definition_ref_json"], "A prepared job definition")
        _identifier(job_id, "A prepared Context job identity")
        _positive(filing["program_version"], "A prepared Context program version")
        _positive(definition.get("version"), "A prepared job program version")
        _digest(filing["definition_digest"], "A prepared filing definition digest")
        _need(matches(definition, digest=filing["definition_digest"], version=filing["program_version"]),
              f"{name} does not match its prepared program definition.")

        name = "A prepared Context job"
        _text(job["principal_id"], "A prepared job worker")
        _text(job["dedupe_key"], "A prepared job dedupe key")
        _object(job["arguments_json"], "A prepared job argument set")
        _need(job["target_namespace"] == (f"project:{project}" if project else "global"), f"{name} targets another scope.")
        _need(matches(job, kind="context.file", state="queued", initiated_by_principal_id=initiator),
              f"{name} is not the attributed queued filing job.")
        _need(job["arguments_json"] == {"filing_id": filing_id}, f"{name} is not bound to the exact filing it was prepared for.")

        name = "A prepared Context input"
        _identifier(input_id, f"{name} identity")
        _text(entry["submitted_by"], f"{name} submitter")
        _need(matches(entry, input_kind="general", operation="add", submitted_by=actor),
              f"{name} is not the attributed accepted general source addition.")
        _text(entry["created_at"], f"{name} creation time")
        payload, event = _object(entry["payload_json"], f"{name} payload"), event_metadata(metadata, upload_id)
        _need(set(payload) == {"operation", "path", "content", "metadata", "submitted_by"},
              f"{name} payload has an unsupported shape.")
        _need(matches(payload, operation="add", path=source_path, submitted_by=actor),
              f"{name} payload is not the attributed accepted source addition.")
        content = payload["content"]
        _need(isinstance(content, str), f"{name} payload has no source document.")
        parsed = envelope.parse(content)
        _need(matches(parsed, body=body, metadata=source_metadata) and envelope.fingerprint(content) == source_digest,
              f"{name} payload is not the exact accepted learning source.")
        _need(payload["metadata"] == event, f"{name} payload does not carry the accepted document event metadata.")
        try:
            envelope.check_size(content, self.source_bytes)
            general_arguments("add", source_path, content, event, self.source_bytes, controlled=True)
        except DomainError as exc:
            raise _refusal("The prepared Context source is not admissible.") from exc

        positions = [self.order[key] for key in (
            ("documents", upload_id), ("jobs", job_id), ("context_source_versions", version_id),
            ("context_filings", filing_id), ("context_inputs", input_id))]
        _need(positions == sorted(positions), "A prepared Context intake has an unsupported record order.")
        _need(all(self.order["documents", key] > positions[-1] for key in indexes),
              "A prepared Context index is ordered before its accepted source.")
        self.check_files(states, upload_id, body)

    def check_files(self, states, upload_id, upload_body):
        """Every prepared document has one file effect, which writes exactly the bytes its row records."""
        name, written = "A prepared Context file", set()
        for change in self.files:
            _need((change.action, change.resource.resource_type) == ("write", "managed_document_files"),
                  "A prepared Context effect may only write a managed document file.")
            try:
                reference = json.loads(change.resource.resource_id)
            except (TypeError, ValueError) as exc:
                raise _refusal(f"{name} has no document reference.") from exc
            _need(isinstance(reference, dict) and set(reference) == {"document_id", "path"}
                  and reference["document_id"] in states, f"{name} does not belong to a prepared document.")
            identity = reference["document_id"]
            state = states[identity]
            _need(change.resource.project_id == self.project, f"{name} targets another scope.")
            _need(reference["path"] == state["path"], f"{name} writes another path than its document.")
            _need(identity not in written, "A prepared Context document has more than one file effect.")
            written.add(identity)
            values = _values(change, name)
            _need(set(values) == {"content_b64", "before_hash", "after_hash"}, f"{name} has an unsupported value shape.")
            _need(isinstance(values["content_b64"], str), f"{name} has no exact content.")
            try:
                data = base64.b64decode(values["content_b64"], validate=True)
            except (ValueError, TypeError) as exc:
                raise _refusal(f"{name} content is not valid base64.") from exc
            _need(values["after_hash"] == state["content_hash"] == hashlib.sha256(data).hexdigest(),
                  f"{name} content does not match its document row.")
            _need(self.filing["documents"][identity][0].action != "insert" or values["before_hash"] is None,
                  f"{name} insert carries an unexpected previous hash.")
            try:
                frontmatter, body = split_document(data)
            except (DomainError, UnicodeError, ValueError) as exc:
                raise _refusal("A prepared Context document is not readable.") from exc
            metadata = state["metadata_json"]
            _need(plain(frontmatter) == metadata, f"{name} frontmatter does not match its document metadata.")
            _need(identity != upload_id or body == upload_body,
                  "A prepared Context upload file does not contain the exact accepted learning snapshot.")
            frontmatter, rebuilt = split_document(document_bytes(metadata, body))
            _need(plain(frontmatter) == metadata and rebuilt == body,
                  "A prepared Context document file is not its exact registered serialization.")
        _need(written == set(states), "A prepared Context document has no file effect.")


def validate_factual_plan(ctx, plan, uow, *, source_bytes=None):
    """Raises DomainError unless every prepared effect is a provable factual learning write; reads only.

    ``source_bytes`` is the configured Context source limit, required once the plan carries a Context filing. Authority,
    versions, receipts and approval stay the caller's to check."""
    _Plan(ctx, plan, uow, source_bytes).validate()
