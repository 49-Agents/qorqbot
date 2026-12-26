from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import string
import threading

from qorqut_system import locks, private_files

from . import controlled, input_modes as modes, personal, questions
from .controlled import GRAPH, SUPERVISED
from .git_store import CONFIG_PATH, CURRENT_CONFIG, FORMAT_VERSION, Git, Snapshot
from .schema import (GRAPH_KINDS, RECORD_KINDS, Conflict, ContextError, change_details, checked_record, digest, encode,
                     ensure, extend_catalog, identifier, metadata as normalize_metadata, object_record, pick, record_path,
                     references, refuse, sha256, source_path, text as require_text)
from .search import SQLiteIndex, changes_between, project

# The last snapshots by (repository, commit): every tool call of a run asks for the same one.
_SNAPSHOTS, _SNAPSHOTS_LOCK, _SNAPSHOTS_KEPT = {}, threading.Lock(), 4

_INITIALIZING = "initializing"
_UNVERIFIABLE = ("operation_unavailable",
                 "Context setup status could not be verified. Preserve the repository and runtime, "
                 "then retry when they can be inspected.")
_ACTIONS = "foundation/actions/"
_OUTPUTS = ("action", "handoff_note", "action_associations", "record_context", "execution", "questions")


def initialization_problem(repository: Path) -> tuple[str, str] | None:
    folder = repository / ".git"
    try:
        for folder in (folder, folder / "qorqut-context"):
            mode = folder.lstat().st_mode
            if stat.S_ISLNK(mode) or folder.is_junction():
                return _UNVERIFIABLE
            if not stat.S_ISDIR(mode):
                return None
        mode = (folder / _INITIALIZING).lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return _UNVERIFIABLE
    return ("initialization_incomplete",
            "Context initialization is incomplete. Preserve the store and its runtime, then restore from a verified "
            "backup, or for a new installation remove both and start again.") if stat.S_ISREG(mode) else _UNVERIFIABLE


def atomic_write(path: Path, content: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    private_files.replace_entry(path.parent, path.name, content, prefix=".write-", chmod=False)
    private_files.sync_folder(path.parent)


@contextmanager
def file_lock(path: Path):
    """Holds an exclusive lock, refused at once when it is taken; a new lock file is owner-only."""
    with open(path, "a+b", opener=lambda name, flags: os.open(name, flags, private_files.FILE_MODE)) as handle:
        with refuse(BlockingIOError, "Another writer/query is using this shared context", Conflict):
            locks.acquire(handle, exclusive=True, wait=False)
        try:
            yield
        finally:
            locks.release(handle)


def check_ownership(path: Path, expected: dict) -> bool:
    """Whether the marker exists; one that is not exactly ``expected`` is a conflict."""
    invalid = f"Invalid context ownership marker: {path}"
    with refuse((OSError, ValueError), invalid, Conflict):
        try:
            actual = json.loads(path.read_bytes())
        except FileNotFoundError:
            if path.is_symlink():
                raise
            return False
    ensure(actual == expected, f"Context ownership does not match this repository/runtime: {path}", Conflict)
    return True


@dataclass(frozen=True)
class Submission:
    event_id: str
    source_id: str
    base_revision: str
    published_commit: str | None = None


def _given(**values):
    return {name: value for name, value in values.items() if value is not None}


def _request_digest(input_mode, operation, input_digest, submitted_by, evidence, **subject):
    return digest({"input_mode": input_mode, "operation": operation, "content": input_digest,
                   "submitted_by": submitted_by, **subject, **evidence})


def _metadata_of(source):
    return {name: value for name, value in source.items() if name not in ("id", "path")}


def _check_developments(input_mode, kind, developments):
    ensure(not developments or kind != "note", "A note cannot record developments")
    ensure(not developments or input_mode != modes.GENERAL, "GENERAL input cannot record developments")


def _check_related(snapshot, event_id, present, related, stage):
    for item in related:
        kind, target = item["kind"], item["id"]
        ensure(target == event_id or target in snapshot.events if kind == "event"
               else target in present[kind] or (kind, target) in snapshot.known_objects,
               f"A question may reference only this event, a published event, or a {stage} or previously published record")


class Context:
    def __init__(self, root, runtime=None, *, index_factory=SQLiteIndex):
        self.root = Path(root).expanduser().resolve()
        self.runtime = (Path(runtime).expanduser() if runtime
                        else self.root.with_name(self.root.name + ".runtime")).resolve()
        ensure(not self.runtime.is_relative_to(self.root) and not self.root.is_relative_to(self.runtime),
               "Repository and runtime directories must be separate")
        self.git = Git(self.root)
        self.index = index_factory(self.runtime / "search.sqlite3")
        self.job_path = self.runtime / "pending.json"

    @classmethod
    def initialize(cls, root, runtime=None, *, basic_entity_types=None, index_factory=SQLiteIndex,
                   personal_context=True):
        context = cls(root, runtime, index_factory=index_factory)
        types = [] if basic_entity_types is None else basic_entity_types
        ensure(isinstance(types, list) and all(isinstance(value, str) and value.strip() for value in types),
               "Initial categories must be nonempty strings")
        ensure(type(personal_context) is bool, "personal_context must be a boolean")
        context.root.mkdir(parents=True, exist_ok=True)
        ensure(not any(context.root.iterdir()), "Initialization requires an empty directory", Conflict)
        with refuse(ContextError, "Could not prepare the empty Git repository for initialization", Conflict):
            context.git.run("init", "-b", "main")
        problem = initialization_problem(context.root)
        ensure(not problem, problem and problem[1], Conflict)
        with context._lock(initializing=True) as coordination:
            # The marker stands until the owner's node is published too, and stays after any interruption.
            private_files.create_entry(coordination, _INITIALIZING, b"")
            private_files.sync_folder(coordination)
            commit = context.git.commit({
                CONFIG_PATH: encode(CURRENT_CONFIG),
                "graph/catalogs/nodes.json": encode({"basic_entity_type": list(dict.fromkeys(types))}),
                "graph/catalogs/edges.json": encode({})}, context.runtime, None, "Initialize context vocabulary")
            context.git.publish(commit, None)
            context.git.checkout(None, commit)
            context._ensure_index(context.snapshot())
        if personal_context:
            personal.initialize(context)
        private_files.remove_entry(coordination, _INITIALIZING)
        private_files.sync_folder(coordination)
        return context

    def _coordination(self):
        folder = self.git.common_directory() / "qorqut-context"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    @contextmanager
    def _lock(self, *, initializing=False):
        """Holds the writer locks of the repository and then the runtime, which it binds to each other."""
        coordination = self._coordination()
        with file_lock(coordination / "writer.lock"):
            ensure(not initializing or not (
                self.git.run("show-ref", check=False).strip() or self.git.run("ls-files", "--stage").strip()
                or any(path.name != ".git" for path in self.root.iterdir())),
                   "Initialization found existing context or unrelated files; they were preserved", Conflict)
            markers = [(coordination / "runtime.json", {"runtime_root": str(self.runtime)}),
                       (self.runtime / "context.json", {"context_root": str(self.root)})]
            bound = check_ownership(*markers[0])
            self.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
            with file_lock(self.runtime / "writer.lock"):
                owned = check_ownership(*markers[1])
                for present, (path, marker) in ((owned, markers[1]), (bound, markers[0])):
                    if not present:
                        atomic_write(path, encode(marker))
                yield coordination

    def snapshot(self, revision=None) -> Snapshot:
        commit = self.git.resolve(revision)
        key = str(self.root), commit
        with _SNAPSHOTS_LOCK:
            found = _SNAPSHOTS.get(key)
        if found is None:
            found = Snapshot(self.git, commit)
            with _SNAPSHOTS_LOCK:
                _SNAPSHOTS[key] = found
                while len(_SNAPSHOTS) > _SNAPSHOTS_KEPT:
                    del _SNAPSHOTS[next(iter(_SNAPSHOTS))]
        return found

    def _job(self):
        if not self.job_path.exists():
            return None
        job = json.loads(self.job_path.read_bytes())
        self._require_current_format(job)
        controlled.binding(job)
        return job

    def pending(self):
        with self._lock():
            return self._job()

    def _save(self, job):
        atomic_write(self.job_path, encode(job))

    def _save_draft(self, job, **changes):
        job.update(changes, phase="draft", error=None)
        self._save(job)

    def _event_directory(self, event_id):
        return self.runtime / "events" / identifier(event_id)

    def _input(self, event_id, input_digest, error=ContextError):
        if input_digest is None:
            return None
        content = (self._event_directory(event_id) / "input.bin").read_bytes()
        ensure(sha256(content) == input_digest, "The durable source input changed after submission", error)
        return content

    def _random_id(self):
        return "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(5))

    def _allocate(self, used):
        for _ in range(1024):
            candidate = identifier(self._random_id())
            if candidate not in used:
                return candidate
        raise Conflict("Could not allocate an unused five-character ID")

    @staticmethod
    def _require_current_format(job):
        version = job.get("format_version") if isinstance(job, dict) else None
        older = "; complete this unfinished format 2 job with the older engine before switching" if version == 2 else ""
        ensure(version == FORMAT_VERSION, f"Unsupported pending event format version {version!r}; "
               f"this engine supports format {FORMAT_VERSION} only{older}", Conflict)

    @staticmethod
    def _validate_source(content, limit):
        ensure(type(limit) is int and limit > 0, "source_bytes must be a positive integer")
        if content is not None:
            ensure(isinstance(content, bytes) and len(content) <= limit,
                   "Source input must be bytes within the configured byte limit")
            with refuse(UnicodeDecodeError, "Source input must be model-readable UTF-8"):
                content.decode()

    def _record_context(self, value, source_bytes):
        self._validate_source(None, source_bytes)
        return modes.record_context(value, source_bytes)

    def begin(self, operation, path, *, content=None, metadata=None, submitted_by, event_id=None,
              source_bytes=modes.SOURCE_BYTES, record_context=None, expected_revision=None) -> Submission:
        """Stage one GENERAL source change; a new event requires ``expected_revision``, when given, to be the head."""
        ensure(operation in ("add", "edit", "remove"), "Source operation must be add, edit, or remove")
        if record_context is not None:
            record_context = self._record_context(record_context, source_bytes)
        if expected_revision is not None:
            modes.full_commit(expected_revision, "expected_revision")
        source_path(path)
        for prefix, use in ((_ACTIONS, "accepted action evidence"), (GRAPH.PREFIX, "controlled graph edits"),
                            (SUPERVISED.PREFIX, "supervised edits")):
            ensure(not path.startswith(prefix), f"{prefix} is reserved for {use}")
        require_text(submitted_by, "submitted_by")
        ensure(content is None if operation == "remove" else isinstance(content, bytes),
               "Add/edit requires bytes; removal must not supply content")
        if event_id is not None:
            identifier(event_id)
        return self._admit_general(operation, path, content, metadata, submitted_by, event_id, source_bytes,
                                   record_context, expected_revision)

    def begin_edit(self, plan, *, submitted_by, event_id, source_bytes=modes.SOURCE_BYTES,
                   record_context=None) -> Submission:
        path = GRAPH.source_path(event_id)
        require_text(submitted_by, "submitted_by")
        record_context = self._record_context(record_context, source_bytes)
        plan = GRAPH.normalize(plan)
        return self._admit_general("add", path, GRAPH.canonical(plan), GRAPH.metadata(event_id), submitted_by,
                                   event_id, source_bytes, record_context, plan=plan)

    def begin_supervised(self, plan, *, content, submitted_by, event_id, source_bytes=modes.SOURCE_BYTES,
                         record_context=None) -> Submission:
        plan, record_context = self._supervised(plan, content, submitted_by, event_id, source_bytes, record_context)
        return self._admit_general("add", SUPERVISED.source_path(event_id), content, SUPERVISED.metadata(event_id),
                                   submitted_by, event_id, source_bytes, record_context, plan=plan)

    def _supervised(self, plan, content, submitted_by, event_id, source_bytes, record_context):
        identifier(event_id)
        require_text(submitted_by, "submitted_by")
        self._validate_source(None, source_bytes)
        SUPERVISED.document(content, source_bytes)
        record_context = modes.record_context(record_context, source_bytes)
        plan = SUPERVISED.normalize(plan, source_bytes)
        ensure(len(SUPERVISED.canonical(plan)) <= source_bytes,
               "The supervised edit plan exceeds the configured byte limit")
        return plan, record_context

    def preview_supervised(self, plan, *, content, submitted_by, event_id, source_bytes=modes.SOURCE_BYTES,
                           record_context=None) -> dict:
        """Describe what ``begin_supervised`` and publication would do, or raise their error; writes nothing."""
        plan, record_context = self._supervised(plan, content, submitted_by, event_id, source_bytes, record_context)
        snapshot, pending = self.snapshot(), self._job()
        path, marker = SUPERVISED.source_path(event_id), SUPERVISED.marker(plan, content)
        request_digest = _request_digest(
            modes.GENERAL, "add", sha256(content), submitted_by, _given(record_context=record_context, execution=marker),
            path=path, metadata=SUPERVISED.metadata(event_id))
        summary = {"revision": snapshot.revision, "plan": plan, "document_digest": marker["document_digest"],
                   "event_id": event_id, "base_revision": snapshot.revision, "source_path": path,
                   "plan_digest": marker["plan_digest"], "document_bytes": len(content),
                   "submission_digest": request_digest}
        earlier = self._earlier(snapshot, pending, event_id, request_digest)
        if earlier and earlier.published_commit:
            return {**summary, "status": "published", "published_commit": earlier.published_commit}
        if earlier:
            return {**summary, "status": "pending"}
        self._require_head(snapshot, plan["expected_revision"])
        self._require_new(snapshot, event_id, path)
        changes = {(change["kind"], change["id"]): change["operation"]
                   for change in self._check_edit(snapshot, plan, event_id, None, source_bytes)}
        operations, counts = [], {kind: {"add": 0, "edit": 0, "remove": 0} for kind in RECORD_KINDS}
        for operation in plan["operations"]:
            key = kind, target = controlled.kind(operation["op"]), controlled.object_id(operation)
            counts[kind][changes[key]] += 1
            operations.append({
                "op": operation["op"], "kind": kind, "id": target, "operation": changes[key],
                "before": deepcopy(snapshot.records(kind).get(target)), "after": operation.get("record"),
                "explanation": operation["explanation"], "citations": operation["citations"],
                "support_before": list(snapshot.support.get(key, [])),
                "support_after": operation.get("support_after", [])})
        return {**summary, "status": "ready", "rationale": plan["rationale"], "operations": operations,
                "result_counts": counts,
                "cites_supporting_document": any("self" in item["citations"] for item in operations)}

    @staticmethod
    def _earlier(snapshot, pending, event_id, request_digest):
        """The published or pending submission that this request repeats, if any; any other use of either conflicts."""
        event = snapshot.events.get(event_id)
        if event:
            ensure(event["submission_digest"] == request_digest,
                   "A published event ID cannot be reused with different input", Conflict)
            return Submission(event_id, event["source"]["id"], event["base_revision"], snapshot.event_commits[event_id])
        if pending:
            ensure(pending["id"] == event_id and pending["submission_digest"] == request_digest,
                   "Complete, retry, or discard the pending event before submitting another", Conflict)
            return Submission(event_id, pending["source"]["id"], pending["base_revision"])
        return None

    @staticmethod
    def _require_head(snapshot, revision):
        ensure(snapshot.revision == revision,
               "Stale expected revision: the published head is not the expected commit", Conflict)

    @staticmethod
    def _require_new(snapshot, event_id, path=None):
        ensure(event_id not in snapshot.used_ids, "This ID has already been published", Conflict)
        ensure(path not in snapshot.files, "This foundation path already exists", Conflict)

    def _admit_general(self, operation, path, content, metadata, submitted_by, event_id, source_bytes, record_context,
                       expected_revision=None, plan=None):
        with self._lock():
            snapshot, pending = self.snapshot(), self._job()
            previous = next((event for event in snapshot.sources.values()
                             if event["source"]["path"] == path and event["operation"] != "remove"), None)
            known = [item for item in (snapshot.events.get(event_id),
                                       pending if pending and pending["id"] == event_id else None, previous) if item]
            ensure(all(item.get("input_mode") == modes.GENERAL for item in known),
                   "A source input mode cannot change", Conflict)
            if metadata is None and known:
                metadata = _metadata_of(known[0]["source"])
            metadata = normalize_metadata(metadata)
            marker = plan and controlled.FORMATS[plan["format"]].marker(plan, content)
            evidence = _given(record_context=record_context, expected_revision=expected_revision, execution=marker)
            request_digest = _request_digest(modes.GENERAL, operation, sha256(content),
                                             submitted_by, evidence, path=path, metadata=metadata)
            earlier = self._earlier(snapshot, pending, event_id, request_digest)
            if earlier:
                return earlier
            if plan or expected_revision is not None:
                self._require_head(snapshot, plan["expected_revision"] if plan else expected_revision)
            self._validate_source(content, source_bytes)
            if operation != "add":
                self._validate_source(snapshot.files.get(path), source_bytes)
            self._require_new(snapshot, event_id, path if operation == "add" else None)
            ensure(operation == "add" or previous, "Edit/removal requires an existing managed source")
            return self._stage_submission(snapshot, previous, event_id, content, path, metadata, plan,
                                          input_mode=modes.GENERAL, submission_digest=request_digest,
                                          operation=operation, submitted_by=submitted_by, source_bytes=source_bytes,
                                          **evidence)

    def _stage_submission(self, snapshot, previous, event_id, content, path, metadata, plan=None, **bound):
        """Save a new submission as the pending job; ``path`` None is the managed path of an accepted action."""
        if bound["operation"] == "edit":
            ensure(snapshot.files[previous["source"]["path"]] != content,
                   "Metadata-only or identical-byte edits are deferred")
        self.git.require_clean()
        event_id = event_id or self._allocate(snapshot.used_ids)
        reserved = {event_id, *(controlled.object_ids(plan) if plan else ())}
        source_id = previous["source"]["id"] if previous else self._allocate(snapshot.used_ids | reserved)
        if plan:
            self._check_edit(snapshot, plan, event_id, source_id, bound["source_bytes"])
        durable = self._event_directory(event_id) / "input.bin"
        if content is not None:
            atomic_write(durable, content)
        self._save({
            "format_version": FORMAT_VERSION, "id": event_id, "base_revision": snapshot.revision,
            "source": {"id": source_id, "path": path or f"{_ACTIONS}{source_id}.txt", **metadata},
            "previous_source_event": previous and {"event_id": previous["id"],
                                                   "commit": snapshot.event_commits[previous["id"]]},
            "input_digest": sha256(content),
            "input_path": None if content is None else str(durable), "draft_location": str(self.job_path),
            "phase": "draft", "error": None, "reserved_ids": [event_id, source_id], "draft": {}, **bound})
        return Submission(event_id, source_id, snapshot.revision)

    def begin_action(self, operation, action_ref, *, text=None, revision_ref=None, related_objects=None, tags=None,
                     submitted_by, event_id=None, expected_previous_commit=None, source_bytes=modes.SOURCE_BYTES,
                     record_context=None, private_context=None) -> Submission:
        """Stage one accepted Action revision; ``private_context`` reaches the model only and is never published."""
        ensure(operation in ("add", "edit", "remove"), "Action operation must be add, edit, or remove")
        modes.opaque_ref(action_ref, "action_ref")
        if revision_ref is not None:
            modes.opaque_ref(revision_ref, "revision_ref")
        tags = modes.tag_snapshots([] if tags is None else tags)
        require_text(submitted_by, "submitted_by")
        related_objects = modes.pointers([] if related_objects is None else related_objects)
        record_context = self._record_context(record_context, source_bytes)
        private_context = modes.private_context(private_context, source_bytes)
        if event_id is not None:
            identifier(event_id)
        if expected_previous_commit is not None:
            ensure(expected_previous_commit != "self", "Expected previous commit must be a full published commit")
            references([expected_previous_commit])
            ensure(operation != "add", "Expected previous commit applies only to edit/remove")
        if operation == "remove":
            ensure(text is None and not related_objects, "Action removal supplies no text or pointers")
            content = None
        else:
            content = modes.action_document(action_ref, revision_ref, text, related_objects, tags, source_bytes,
                                            record_context)
        action = {"action_ref": action_ref, "revision_ref": revision_ref, "pointers": related_objects, "tags": tags,
                  "expected_previous_commit": expected_previous_commit}
        evidence = _given(record_context=record_context, private_context=private_context)
        request_digest = _request_digest(modes.ACTION, operation, sha256(content),
                                         submitted_by, evidence, action=action)
        with self._lock():
            snapshot = self.snapshot()
            earlier = self._earlier(snapshot, self._job(), event_id, request_digest)
            if earlier:
                return earlier
            previous = snapshot.actions.get(action_ref)
            ensure(operation != "add" or not previous,
                   "This action_ref already has a source identity, including after withdrawal", Conflict)
            ensure(operation == "add" or previous and previous["operation"] != "remove",
                   "Action edit/removal requires a current accepted action", Conflict)
            ensure(expected_previous_commit in (None, previous and snapshot.event_commits[previous["id"]]),
                   "Stale previous action-ingestion commit", Conflict)
            self._require_new(snapshot, event_id)
            if previous:
                self._validate_source(snapshot.files[previous["source"]["path"]], source_bytes)
            return self._stage_submission(
                snapshot, previous, event_id, content, None,
                {"kind": "accepted_action", "title": action_ref, "origin": "controlled_caller"},
                input_mode=modes.ACTION, submission_digest=request_digest, operation=operation,
                submitted_by=submitted_by, source_bytes=source_bytes, action=action, **evidence)

    def _editable_job(self, event_id):
        identifier(event_id)
        job = self._job()
        ensure(job and job["id"] == event_id, "No matching pending event", Conflict)
        snapshot = self.snapshot()
        ensure(event_id not in snapshot.events, "This event is already published; recover it instead of editing", Conflict)
        ensure(snapshot.revision == job["base_revision"],
               "Publication base changed; retain or explicitly discard the draft", Conflict)
        return job

    def stage_handoff_note(self, event_id, text):
        with self._lock():
            job = self._editable_job(event_id)
            note = modes.handoff_note(text, job["source_bytes"])
            self._save_draft(job, handoff_note=note)
            return {"event_id": event_id, "disposition": note["disposition"], "bytes": len(text.encode()),
                    "published": False}

    def stage_action_associations(self, event_id, date, summary, associations):
        with self._lock():
            job = self._editable_job(event_id)
            ensure(job["input_mode"] == modes.ACTION, "Action associations require OPERATIONAL_ACTION input")
            output = modes.action_associations(date, summary, associations)
            self._validate_associations(self.snapshot(job["base_revision"]), job, output)
            self._save_draft(job, action_associations=output)
            return {"event_id": event_id, "associations": len(associations), "published": False}

    @staticmethod
    def _validate_associations(snapshot, job, output):
        if job["operation"] == "remove":
            previous = snapshot.actions[job["action"]["action_ref"]]["action_associations"]
            ensure(not output["associations"] and output["date"] == previous["date"],
                   "Withdrawal requires empty associations and the previous action date")
        for item in output["associations"]:
            staged = job["draft"].get(f"{item['kind']}:{item['id']}")
            ensure((item["kind"], item["id"]) in snapshot.known_objects or staged and staged["record"] is not None,
                   "Association target must exist in published history or this draft")

    def required_reassessment(self, draft):
        if draft["operation"] == "add":
            return []
        snapshot = self.snapshot(draft["base_revision"])
        resting = snapshot.supported_by(draft["source"]["id"])
        if draft["input_mode"] == modes.ACTION:
            for event in snapshot.action_events(draft["action"]["action_ref"]):
                resting += event["action_associations"]["associations"]
        return [{"kind": kind, "id": key} for kind, key in sorted({(item["kind"], item["id"]) for item in resting})]

    def _stage(self, event_id, kind, object_id, record, details):
        """Stage a complete record, or with ``record`` None a removal; returns the object's ID."""
        with self._lock():
            job = self._editable_job(event_id)
            _check_developments(job["input_mode"], kind, details["developments"])
            snapshot, draft, reserved = self.snapshot(job["base_revision"]), job["draft"], job["reserved_ids"]
            if record is not None:
                record = dict(record)
                if "id" not in record:
                    record["id"] = self._allocate({*snapshot.used_ids, *reserved})
                object_id = record["id"]
                record = checked_record(kind, record, job["source_bytes"])
            published, key = snapshot.records(kind).get(object_id), f"{kind}:{object_id}"
            nodes = {**snapshot.nodes, **{item["id"]: item["record"] for item in draft.values() if item["kind"] == "node"}}
            personal.validate_change(snapshot, kind, object_id, published, record, nodes,
                                     controlled_edit=controlled.binding(job))
            if record is None:
                ensure(published or key in draft, f"No draft/current {kind} with this ID")
            else:
                ensure(published or key in draft or object_id not in snapshot.used_ids and object_id not in reserved,
                       "Object ID is already reserved or has been published before", Conflict)
                if object_id not in reserved:
                    reserved.append(object_id)
            if published or record:
                draft[key] = {"kind": kind, "id": object_id, "record": record, **details}
            else:
                del draft[key]
            self._save_draft(job)
            return object_id

    def _put(self, event_id, kind, record, *, explanation, citations, support_after, developments=None):
        return self._stage(event_id, kind, None, record, change_details(
            explanation, citations, support_after, [] if developments is None else developments))

    def _remove(self, event_id, kind, object_id, *, explanation, citations, developments=None):
        identifier(object_id)
        self._stage(event_id, kind, object_id, None, change_details(
            explanation, citations, [], [] if developments is None else developments))

    def put_node(self, event_id, record, **details):
        return self._put(event_id, "node", record, **details)

    def put_edge(self, event_id, record, **details):
        return self._put(event_id, "edge", record, **details)

    def put_note(self, event_id, record, *, explanation, citations, support_after):
        return self._put(event_id, "note", record, explanation=explanation, citations=citations,
                         support_after=support_after)

    def remove_node(self, event_id, object_id, **details):
        return self._remove(event_id, "node", object_id, **details)

    def remove_edge(self, event_id, object_id, **details):
        return self._remove(event_id, "edge", object_id, **details)

    def remove_note(self, event_id, object_id, *, explanation, citations):
        return self._remove(event_id, "note", object_id, explanation=explanation, citations=citations)

    def private_context(self, event_id):
        with self._lock():
            return self._editable_job(event_id).get("private_context")

    def _bound_plan(self, job):
        if not controlled.binding(job):
            return None
        with refuse(OSError, "The durable graph-edit/supervised-edit source input is unavailable"):
            content = self._input(job["id"], job["input_digest"])
        return controlled.bound_plan(job, content)

    def pending_edit(self, event_id):
        with self._lock():
            return self._bound_plan(self._editable_job(event_id))

    def _check_edit(self, snapshot, plan, event_id, source_id, source_bytes):
        for operation in plan["operations"]:
            kind, target = controlled.kind(operation["op"]), controlled.object_id(operation)
            current = target in snapshot.records(kind)
            ensure(current or "record" in operation, f"{operation['op']} requires a current {kind}: {target}")
            ensure(current or target not in snapshot.used_ids and target not in (event_id, source_id),
                   "Object ID is already reserved or has been published before", Conflict)
        job = {"input_mode": modes.GENERAL, "operation": "add", "source": {"id": source_id},
               "source_bytes": source_bytes, "draft": controlled.draft(plan)}
        changes = self._graph_files(snapshot, job, controlled_edit=True)[1]
        self._require_effective(plan, changes)
        return changes

    @staticmethod
    def _require_effective(plan, changes):
        ensure(len(changes) == len(plan["operations"]),
               f"Every {controlled.FORMATS[plan['format']].NOUN} operation must change the context")

    def _graph_files(self, snapshot, job, *, controlled_edit=False):
        """``(files, changes, objects)``: the graph files that publishing the draft writes, and the final records."""
        objects = {kind: dict(snapshot.records(kind)) for kind in RECORD_KINDS}
        support, catalogs = dict(snapshot.support), deepcopy(snapshot.catalogs)
        files, changes = {}, []
        for staged in job["draft"].values():
            entry = dict(staged)
            record, kind, object_id = entry.pop("record"), entry["kind"], entry["id"]
            _check_developments(job["input_mode"], kind, entry["developments"])
            key, old, path = (kind, object_id), objects[kind].get(object_id), record_path(kind, object_id)
            rewritten = encode(old) != encode(record)  # Python holds True and 1 equal.
            if not rewritten and not entry["developments"] and support.get(key, []) == entry["support_after"]:
                continue
            changes.append({**entry, "operation": "remove" if record is None else "add" if old is None else "edit"})
            if record is None:
                del objects[kind][object_id]
                support.pop(key, None)
                files[path] = None
                continue
            record = objects[kind][object_id] = checked_record(kind, record, job.get("source_bytes"))
            support[key] = entry["support_after"]
            if rewritten:
                files[path] = encode(record)
            if kind != "note":
                extend_catalog(catalogs[kind], record)
        # Checked on the whole draft: a relationship may be staged before the node it leads to.
        for change in changes:
            kind, object_id = change["kind"], change["id"]
            personal.validate_change(snapshot, kind, object_id, snapshot.records(kind).get(object_id),
                                     objects[kind].get(object_id), objects["node"], controlled_edit=controlled_edit)
        self._check_records(snapshot, objects, job.get("source_bytes"))
        self._check_support(snapshot, job, changes, objects, support)
        files.update({f"graph/catalogs/{kind}s.json": encode(catalogs[kind])
                      for kind in GRAPH_KINDS if catalogs[kind] != snapshot.catalogs[kind]})
        return files, changes, objects

    @staticmethod
    def _check_records(snapshot, objects, source_bytes):
        nodes = objects["node"]
        for node in nodes.values():
            object_record("node", node)
        for edge in objects["edge"].values():
            object_record("edge", edge)
            ensure(edge["from_id"] in nodes and edge["to_id"] in nodes,
                   "Every edge endpoint must exist; explicitly handle incident edges")
        for note in objects["note"].values():
            checked_record("note", note, source_bytes)
            ensure(all(link["id"] in objects[link["kind"]] or (link["kind"], link["id"]) in snapshot.known_objects
                       for link in note["objects"]),
                   "A note may link only to final-draft or previously published nodes/edges")

    @staticmethod
    def _check_support(snapshot, job, changes, objects, support):
        own = job["source"]["id"]
        sources = {key for key, event in snapshot.sources.items() if event["operation"] != "remove"} | {own}
        if job["operation"] == "remove":
            sources.remove(own)

        def source_of(ref):
            ensure(ref == "self" or ref in snapshot.by_commit,
                   "Evidence must cite published source events in this shared context")
            return own if ref == "self" else snapshot.by_commit[ref]["source"]["id"]

        for change in changes:
            for item in (change, *change["developments"]):
                for ref in item["citations"]:
                    source_of(ref)
        for kind, records in objects.items():
            subject = "notes" if kind == "note" else "graph objects"
            for object_id in records:
                refs = support.get((kind, object_id))
                ensure(refs, f"Current {subject} require supporting source events")
                ensure(all(source_of(ref) in sources for ref in refs),
                       "Reassess graph support before deleting its source")

    def _validate_mode_output(self, snapshot, job, content):
        mode, source = job["input_mode"], job["source"]
        ensure(mode in (modes.GENERAL, modes.ACTION), "Unknown input mode")
        if mode == modes.GENERAL:
            ensure("action" not in job and "action_associations" not in job, "GENERAL input rejects action output")
            ensure(not source["path"].startswith(_ACTIONS), "GENERAL input cannot write managed action evidence")
            outputs, subject = {}, {"path": source["path"], "metadata": _metadata_of(source)}
        else:
            subject = {"action": job["action"]}
            outputs = {**subject, **self._action_output(snapshot, job, content)}
        note = job.get("handoff_note")
        ensure(isinstance(note, dict) and set(note) == {"disposition", "text"},
               "Publication requires an explicit handoff note disposition")
        ensure(note == modes.handoff_note(note["text"], job["source_bytes"]), "Invalid handoff note disposition")
        evidence = pick(job, "record_context", "private_context", "expected_revision", "execution")
        ensure(job["submission_digest"] == _request_digest(mode, job["operation"], job["input_digest"],
                                                           job["submitted_by"], evidence, **subject),
               "The bound submission changed after ingestion", Conflict)
        return {**outputs, "handoff_note": note}

    def _action_output(self, snapshot, job, content):
        action, source = job["action"], job["source"]
        modes.tag_snapshots(action["tags"])
        ensure(source["path"] == f"{_ACTIONS}{source['id']}.txt", "Invalid managed action source path")
        ensure(content is None or content == modes.action_document(
            action["action_ref"], action["revision_ref"], json.loads(content)["text"], action["pointers"],
            action["tags"], job["source_bytes"], job.get("record_context")),
               "Action evidence does not match the bound input", Conflict)
        output = job.get("action_associations")
        ensure(isinstance(output, dict) and set(output) == {"date", "summary", "associations"},
               "Action publication requires an explicit association draft")
        ensure(output == modes.action_associations(output["date"], output["summary"], [
            {name: value for name, value in item.items() if name != "citations"} for item in output["associations"]]),
               "Invalid action association draft")
        self._validate_associations(snapshot, job, output)
        previous = snapshot.actions.get(action["action_ref"])
        before, after = ({(item["kind"], item["id"]) for item in found["associations"]} for found in (
            previous["action_associations"] if previous else {"associations": []}, output))
        transition = {"before": before, "after": after, "added": after - before, "removed": before - after}
        return {"action_associations": output, "association_transition": {
            name: [{"kind": kind, "id": key} for kind, key in sorted(pairs)] for name, pairs in transition.items()}}

    def _prepare_publication(self, snapshot, job):
        plan = self._bound_plan(job)
        files, changes, objects = self._graph_files(snapshot, job, controlled_edit=plan is not None)
        if plan is not None:
            ensure(encode([job["draft"], job.get("handoff_note")]) == encode([controlled.draft(plan), controlled.HANDOFF])
                   and not job.get("questions"), f"The draft is not exactly the bound "
                   f"{controlled.FORMATS[plan['format']].NOUN}; retry the event to stage it", Conflict)
            self._require_effective(plan, changes)
        content = self._input(job["id"], job["input_digest"])
        self._validate_source(content, job["source_bytes"])
        outputs = self._validate_mode_output(snapshot, job, content)
        self._validate_questions(snapshot, job, objects)
        files[job["source"]["path"]] = content
        if snapshot.format_version != FORMAT_VERSION:
            files[CONFIG_PATH] = encode({**CURRENT_CONFIG, **(
                {"personal_context_node": snapshot.personal_context_node} if snapshot.personal_context_node else {})})
        files[f"graph/events/{job['id']}.json"] = encode({
            **pick(job, "format_version", "id", "base_revision", "submission_digest", "operation", "submitted_by",
                   "source", "input_mode", "input_digest", "previous_source_event", "record_context", "execution"),
            **outputs,
            "changes": sorted(changes, key=lambda change: (change["kind"], change["id"]))})
        return files

    def _validate_questions(self, snapshot, job, present):
        if "questions" not in job:
            return
        ensure(not controlled.binding(job), "A deterministic edit cannot carry question output")
        staged = questions.entries(job["questions"], job["source_bytes"])
        ensure(encode(staged) == encode(job["questions"]), "Invalid staged question output")
        for entry in staged:
            _check_related(snapshot, job["id"], present, entry["related"], "final-draft")

    def emit_question(self, event_id, text, related=None):
        entry = questions.question(text, related)
        with self._lock():
            job = self._editable_job(event_id)
            ensure(not controlled.binding(job), "A deterministic edit cannot emit questions")
            snapshot = self.snapshot(job["base_revision"])
            present = {kind: set(snapshot.records(kind)) for kind in RECORD_KINDS}
            for staged in job["draft"].values():
                present[staged["kind"]].discard(staged["id"])
                if staged["record"] is not None:
                    present[staged["kind"]].add(staged["id"])
            _check_related(snapshot, event_id, present, entry["related"], "draft")
            current = job.get("questions", [])
            duplicate = encode(entry) in map(encode, current)
            if not duplicate:
                current = [*current, entry]
                questions.entries(current, job["source_bytes"])
                self._save_draft(job, questions=current)
            return {"event_id": event_id, "staged": True, "duplicate": duplicate, "count": len(current)}

    def reset_questions(self, event_id):
        with self._lock():
            job = self._editable_job(event_id)
            if job.get("questions"):
                self._save_draft(job, questions=[])
            return {"event_id": event_id, "count": 0}

    def _outbox_path(self, event_id):
        return self.runtime / "questions" / f"{identifier(event_id)}.json"

    def _publish_questions(self, job, commit):
        staged = questions.entries(job.get("questions", []), job.get("source_bytes"))
        if staged:
            atomic_write(self._outbox_path(job["id"]), encode({
                "format_version": FORMAT_VERSION, "event_id": job["id"], "published_commit": commit,
                "questions": staged}))

    def _finished_commit(self, event_id):
        commit, job = self.snapshot().event_commits.get(event_id), self._job()
        ensure(commit, "This event is not published; it has no deliverable question output", Conflict)
        ensure(job is None or job["id"] != event_id,
               "The published event is still completing; recover it before reading its question output", Conflict)
        return commit

    def _outbox(self, event_id, commit):
        path = self._outbox_path(event_id)
        ensure(not path.is_symlink(), "The question outbox entry is not a regular file")
        with refuse((OSError, ValueError), "The question outbox entry is unreadable; it was retained"):
            try:
                value = json.loads(path.read_bytes())
            except FileNotFoundError:
                return None
        owner = {"format_version": FORMAT_VERSION, "event_id": event_id, "published_commit": commit}
        ensure(isinstance(value, dict) and {**value, "questions": None} == {**owner, "questions": None}
               and "questions" in value,
               "The question outbox entry does not belong to this published event; it was retained")
        return questions.entries(value["questions"])

    def question_output(self, event_id):
        identifier(event_id)
        with self._lock():
            commit = self._finished_commit(event_id)
            return {"event_id": event_id, "published_commit": commit,
                    "questions": self._outbox(event_id, commit) or []}

    def acknowledge_question_output(self, event_id, published_commit):
        identifier(event_id)
        modes.full_commit(published_commit, "published_commit")
        with self._lock():
            commit = self._finished_commit(event_id)
            ensure(commit == published_commit, "The acknowledged commit is not this event's published commit", Conflict)
            removed = self._outbox(event_id, commit) is not None
            if removed:
                self._outbox_path(event_id).unlink()
                private_files.sync_folder(self.runtime / "questions")
            return {"event_id": event_id, "published_commit": commit, "acknowledged": True, "removed": removed}

    def _ensure_index(self, snapshot, before=None):
        revision = self.index.revision()
        if revision == snapshot.revision:
            return
        if before is not None and revision == before.revision:
            self.index.apply(changes_between(before, snapshot))
        else:
            self.index.rebuild(snapshot.revision, project(snapshot))

    def _checkpoint(self, phase):
        """Does nothing; a crash test replaces it to stop at ``phase``."""

    def _cleanup(self, job):
        directory = self._event_directory(job["id"])
        if directory.exists():
            shutil.rmtree(directory)
        self.job_path.unlink(missing_ok=True)
        private_files.sync_folder(self.runtime)

    def _finish(self, job, commit):
        """Complete an event that is already published; every step can be repeated after an interruption."""
        ensure(self.git.head() == commit,
               "Published head moved during completion; preserve the pending record for reconciliation", Conflict)
        job.update(phase="published", published_commit=commit, error=None)
        self._save(job)
        self._publish_questions(job, commit)
        self._checkpoint("after_questions")
        self.git.checkout(job["base_revision"], commit)
        self._checkpoint("after_checkout")
        self._ensure_index(self.snapshot(commit), self.snapshot(job["base_revision"]))
        self._checkpoint("after_index")
        self._cleanup(job)
        return commit

    @staticmethod
    def _draft_digest(job):
        bound = ("format_version", "id", "base_revision", "submission_digest", "operation", "submitted_by", "source",
                 "input_digest", "source_bytes", "input_mode", "previous_source_event", "draft")
        return digest(pick(job, *bound, *_OUTPUTS))

    def inspect_draft(self, event_id, *, validate=False):
        """The pending draft with the digest that binds it; ``validate`` also runs every check of publication."""
        with self._lock():
            job = self._editable_job(event_id)
            if validate:
                self._prepare_publication(self.snapshot(job["base_revision"]), job)
            shown = ("base_revision", "operation", "source", "submission_digest", "input_digest", "draft", "input_mode",
                     "previous_source_event")
            return {"event_id": event_id, **pick(job, *shown, *_OUTPUTS), "digest": self._draft_digest(job), "validated": validate}

    @contextmanager
    def _recording_failure(self, job):
        try:
            yield
        except Exception as error:
            job["error"] = str(error)
            self._save(job)
            raise

    def publish(self, event_id, *, expected_draft_digest=None):
        identifier(event_id)
        with self._lock():
            job, snapshot = self._job(), self.snapshot()
            commit = snapshot.event_commits.get(event_id)
            if job is None or job["id"] != event_id:
                ensure(commit, "No matching pending event", Conflict)
                self._ensure_index(snapshot)
                return commit
            with self._recording_failure(job):
                if commit:
                    return self._finish(job, commit)
                ensure(snapshot.revision == job["base_revision"], "Publication base changed; the draft is retained",
                       Conflict)
                self.git.require_clean()
                files = self._prepare_publication(snapshot, job)
                ensure(expected_draft_digest in (None, self._draft_digest(job)),
                       "The draft changed after propagation completed; publication refused", Conflict)
                job.update(phase="ready", error=None)
                self._save(job)
                commit = self.git.commit(files, self.runtime, snapshot.revision,
                                         f"Context event {event_id}: {job['operation']}")
                plan = self._bound_plan(job)
                if plan is not None:
                    controlled.check_commit(plan, lambda paths: self.git.read(commit, paths))
                self._checkpoint("before_publication")
                self.git.publish(commit, snapshot.revision)
                self._checkpoint("after_publication")
                return self._finish(job, commit)

    def recover(self):
        with self._lock():
            job, snapshot = self._job(), self.snapshot()
            if job is None:
                self._ensure_index(snapshot)
                return {"status": "idle", "revision": snapshot.revision}
            commit = snapshot.event_commits.get(job["id"])
            if commit:
                with self._recording_failure(job):
                    return {"status": "completed", "commit": self._finish(job, commit), "event_id": job["id"]}
            if job["phase"] == "discarding":
                self._cleanup(job)
                return {"status": "discarded", "event_id": job["id"]}
            job.update(phase="interrupted",
                       error=job["error"] or "Unpublished event retained for explicit retry/discard")
            self._save(job)
            return {"status": "needs_retry", "event_id": job["id"], "error": job["error"]}

    def discard(self, event_id):
        identifier(event_id)
        with self._lock():
            job = self._job()
            ensure(job and job["id"] == event_id, "No matching pending event", Conflict)
            ensure(event_id not in self.snapshot().events, "A published event must be recovered, not discarded", Conflict)
            job.update(phase="discarding", error=None)
            self._save(job)
            self._cleanup(job)

    def actions_history(self, *, tag_id=None, global_only=False, audit=False, offset=0, limit=20, revision=None):
        return self.snapshot(revision).actions_history(tag_id=tag_id, global_only=global_only, audit=audit,
                                                       offset=offset, limit=limit)

    def search(self, query="", *, revision=None, kind=None, attributes=None, limit=20):
        return self.search_matched(query, revision=revision, kind=kind, attributes=attributes, limit=limit)[0]

    def search_matched(self, query="", *, revision=None, kind=None, attributes=None, limit=20):
        """The hits, and how the query matched: ``all`` words of some record, ``any`` of them, or ``browse``."""
        with self._lock():
            snapshot = self.snapshot(revision)
            self._ensure_index(snapshot)
            hits, match = self.index.matched(snapshot.revision, query, kind=kind, attributes=attributes, limit=limit)
            return [replace(hit, input_mode=snapshot.sources[hit.id]["input_mode"]) if hit.kind == "source" else hit
                    for hit in hits], match
