from copy import deepcopy
import json
import os
from pathlib import Path

from qorqut import file_identity, posix_files, source_snapshot
from qorqut.private_files import read_private_file, require_private_directory
from qorqut_agentic.changes import normalize_attribution
from qorqut_agentic.store import Store
from qorqut_system import private_files

from . import (installation, layout_activation, layout_files, layout_git, layout_intent, layout_preflight, layout_runtime,
               managed_ancestry, managed_binding, managed_feed, managed_files, managed_fold, managed_git, managed_intent,
               managed_journal, managed_plan, managed_runtime_evidence, managed_witness, provisioning, upgrade)
from .installation import MAX_RECORD, open_installation
from .layout_inspection import inspect_git, inspect_runtime
from .layout_intent import MAX_INTENT_BYTES, _conflict, body_of
from .support import canonical, crosses_link, digest, relative
from .upgrade import _unique, history_directory, history_snapshot, read_binding_bytes, retain_prior_binding

# Replaced from outside to interrupt an update at a named stage.
_fault_hook = lambda _stage, **_kwargs: None
_INDEX_STAGING_PHASES = managed_journal._PHASES[:5]  # The live index is still to be replaced.
_packages = managed_ancestry.packages_updated


def _refuse(condition, message):
    if condition:
        raise _conflict(message)


def _before(phase, other):
    return managed_journal._PHASES.index(phase) < managed_journal._PHASES.index(other)


def _read(path):
    return read_private_file(Path(path), max_bytes=MAX_INTENT_BYTES)


def _snapshot(paths, sha):
    return read_private_file(history_snapshot(paths, sha), max_bytes=MAX_RECORD)


def _runner(paths):
    return layout_git._runner(paths.agentic_root, history_directory(paths))


def _commit(intent, journal):
    return journal["git"]["commit"] if journal["git"] else intent["head"]


def _encoded(intent):
    return canonical(intent) + b"\n"


def _publish_intent(path, raw):
    directory = require_private_directory(path.parent)
    if os.path.lexists(path):
        _refuse(_read(path) != raw, "Managed intent differs from retained evidence")
        return
    folder = private_files.open_folder(directory)
    try:
        pending = posix_files.anonymous_file(folder)
        try:
            layout_files.write_all(pending.fd, raw, "short intent write")
            private_files.set_private(pending.fd, mode=0o600)
            private_files.sync_folder(pending.fd)
            posix_files.publish(pending, folder, path.name)
            private_files.sync_folder(folder)
        finally:
            posix_files.discard(pending)
    finally:
        folder.close()


def _require_staging_devices(paths, plan, phase, *, intent_pending=False):
    """macOS publishes through a staging folder, so every destination still ahead must be on its device; no-op on Linux."""
    destinations = []
    if intent_pending:
        history = Path(plan["evidence"]["intent"]).parent
        destinations.append(history if os.path.lexists(history) else history.parent)
    if plan["changes"] and phase in _INDEX_STAGING_PHASES:
        destinations.append(paths.agentic_root / ".git")
    posix_files.require_same_device(*destinations)


def _layout_proof(paths):
    intents, verified = layout_intent.retained_intents(paths), {}
    _refuse(layout_activation.incomplete(paths, intents, _verified=verified, offline_read_only=True),
            "Unfinished layout update requires offline resume")
    return intents, verified


def _proof(paths, plan, intent_raw, journal_path):
    return {"intent": {"path": plan["evidence"]["intent"], "sha256": digest(intent_raw)},
            "journal": {"path": str(journal_path), "sha256": digest(_read(journal_path))}}


def _receipt(result, *, worked=False, recovered=False, replayed=False, **proof):
    return {**result, "worked": worked, "replayed": replayed, "recovered_partial_attempt": recovered, **proof}


def _provision_before(paths, plan):
    actual = provisioning.plan(paths)
    _refuse(actual != plan["provisioning"], "Managed provisioning changed since preparation")
    return {"original": {item["name"]: provisioning.identity(item["path"]) if item["state"] == "ready" else None for item in actual["items"]},
            "created": {}, "pending": None, "result": None}


def _is_root(saved, path):
    return file_identity.matches(saved, provisioning.identity(path), file_identity.parent_volume(path))


def _provision_verify(paths, plan, journal):
    state, provision, items = provisioning.plan(paths), journal["provisioning"], plan["provisioning"]["items"]
    created, present = provision["created"], {item["name"]: item for item in state["items"]}
    _refuse(not set(created) <= {item["name"] for item in items if item["state"] == "missing"}, "Unreviewed private provisioning identity")
    _refuse(not all(map(provisioning.is_identity, created.values())), "Invalid private provisioning identity")
    for item in items:
        name, path, current = item["name"], item["path"], present[item["name"]]
        _refuse(current["path"] != path or current["state"] not in ("ready", "missing"), "Unsafe managed provisioning state")
        ready = current["state"] == "ready"
        if item["state"] == "ready":
            _refuse(not ready, "Preserved private root disappeared")
            _refuse(not _is_root(provision["original"][name], path), "Preserved private root identity changed")
        elif ready:
            _refuse(name not in created, f"Ambiguous managed provisioning interruption for plan {plan['plan_digest']}: {path}")
            _refuse(not _is_root(created[name], path) or created[name]["mode"] != provisioning.MODE,
                    "Created private root identity changed: " + path)
            reviewed = {other["path"] for other in items}
            _refuse(any(str(child) not in reviewed for child in Path(path).iterdir()), "New private provisioning root has unreviewed contents")
        else:
            _refuse(item["state"] != "missing", "Invalid reviewed private provisioning state")
            _refuse(name in created, "Created private root disappeared: " + path)
    return state


def _evidence_changed(paths, intent, journal):
    evidence, sha = intent["plan"]["evidence"], intent["prior_binding_sha256"]
    return (_read(evidence["intent"]) != _encoded(intent) or digest(_snapshot(paths, sha)) != sha
            or managed_journal.read(Path(evidence["journal"])) != journal)


def _parent_identity(parent):
    return layout_files.without_mode(layout_files._identity(private_files.stat_folder(parent)))


def _provision(paths, intent, journal, save):
    """Create the missing roots; ``pending`` is saved before each one and its identity after it."""
    plan, provision = intent["plan"], journal["provisioning"]
    _provision_verify(paths, plan, journal)
    items = plan["provisioning"]["items"]
    for item in items:
        name, path = item["name"], item["path"]
        if item["state"] != "missing" or name in provision["created"]:
            continue
        parent, pending = Path(path).parent, provision["pending"]
        _refuse(not parent.is_absolute() or crosses_link(parent), "Unsafe private provisioning parent")
        expected = {"name": name, "path": path, "parent": _parent_identity(parent)}
        _refuse(pending is not None and not (
            isinstance(pending, dict) and set(pending) == set(expected) and (pending["name"], pending["path"]) == (name, path)
            and file_identity.matches(pending["parent"], expected["parent"], file_identity.parent_volume(parent))),
            "Managed private provisioning parent changed")
        provision["pending"] = expected
        save()
        _fault_hook("before_provision_mkdir", name=name, path=path)
        _refuse(_evidence_changed(paths, intent, journal), "Managed retained evidence changed before provisioning")
        _refuse(crosses_link(parent), "Private provisioning parent became unsafe")
        _refuse(_parent_identity(parent) != expected["parent"], "Private provisioning parent identity changed")
        _provision_verify(paths, plan, journal)
        identity = provisioning._create_root(paths, name)
        _fault_hook("provision_mkdir", name=name, path=path)
        provision["created"][name], provision["pending"] = identity, None
        save()
        _fault_hook("provision_recorded", name=name, path=path)
    state = _provision_verify(paths, plan, journal)
    _refuse(any(item["state"] != "ready" for item in state["items"]), "Managed provisioning is incomplete")
    result = provisioning.receipt(items)
    _refuse(provision["result"] not in (None, result), "Managed provisioning receipt differs")
    provision["result"] = result
    save()


def _check_git(paths, intent, journal, *, allow_index_lock=False):
    """The commit of HEAD, after a proof that HEAD, index and worktree fit the journal's phase."""
    rootfd = layout_files._open_root(paths.agentic_root)
    try:
        gitdir, head_identity = layout_files._head_identity(rootfd)
        _refuse(not file_identity.matches(journal["gitdir"], gitdir, private_files.stat_folder(rootfd).st_dev)
                or head_identity != journal["head_identity"], "Managed Git directory or symbolic HEAD changed")
    finally:
        rootfd.close()
    git, plan, phase, publication = _runner(paths), intent["plan"], journal["phase"], journal["index_publication"]
    layout_git._reject_filters(git)

    def run(arguments, *, allow_missing=False):
        result = layout_git._probe(git, arguments)
        _refuse(result.returncode not in ((0, 1) if allow_missing else (0,)) or len(result.stdout) > MAX_INTENT_BYTES,
                "Managed Git preflight failed")
        return result.stdout

    _refuse(layout_preflight.check(paths.agentic_root, run), "Managed Git preflight found unsupported state")
    owned = layout_git._owned(publication["replacement"]) if allow_index_lock and publication is not None else None
    layout_git._check_operation_locks(paths.agentic_root, plan["git"]["branch"], owned_index=owned)
    _refuse(layout_git._run(git, ["symbolic-ref", "-q", "--no-recurse", "HEAD"]).decode().strip() != plan["git"]["branch"],
            "Managed selected branch changed")
    head, commit = layout_git._text(git, "rev-parse", "--verify", "HEAD"), _commit(intent, journal)
    _refuse(head not in (intent["head"], commit), "Managed Git HEAD changed")
    folder = paths.agentic_root / ".git"
    _refuse(not allow_index_lock and os.path.lexists(folder / "index.lock"), "Unexpected Git index lock")
    gitfd = private_files.open_folder(folder)
    try:
        held, _, index = layout_git._read_index_at(gitfd, "index")
        os.close(held)
    finally:
        gitfd.close()
    original = body_of(intent["index"])
    final = body_of(journal["git"]["final_index"]) if journal["git"] else original
    _refuse(index not in (original, final), "Managed Git index changed")
    _refuse(_before(phase, "git_prepared") and head != intent["head"], "Managed Git ref changed before its stage")
    _refuse(_before(phase, "index_publishing") and index != original, "Managed original index is required at this stage")
    _refuse(not _before(phase, "ref_published") and head != commit, "Managed published ref changed")
    _refuse(not _before(phase, "git_published") and index != final, "Managed published index changed")
    allowed = {change["path"] for change in plan["changes"]}
    status = layout_git._run(git, ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"])
    _refuse(any(len(row) < 4 or row[3:].decode("utf-8") not in allowed for row in status.split(b"\0") if row),
            "Unrelated Git work changed during managed update")
    return head


def _check_runtime(paths, intent, commit=None):
    """The recorded event once the feed has this ``commit``; without one the database must still be as captured."""
    changes, fixed = intent["plan"]["changes"], intent["fixed"]
    with layout_runtime._offline_reader(Store(paths.agentic_runtime)) as conn:
        conn.execute("BEGIN")
        if commit and changes:
            return managed_feed.verify_effects(conn, intent, commit)
        actual = managed_runtime_evidence.snapshot(conn, [change["path"] for change in changes], fixed["change_id"] if fixed else None)
        _refuse(actual != intent["runtime_before"], "Managed runtime changed during application")


def _check_provision_record(provision, items):
    _refuse(not isinstance(provision, dict) or set(provision) != {"original", "created", "pending", "result"}
            or not isinstance(provision["original"], dict) or not isinstance(provision["created"], dict)
            or set(provision["original"]) != {item["name"] for item in items}, "Invalid managed provisioning evidence")
    for item in items:
        identity = provision["original"][item["name"]]
        if item["state"] == "missing":
            _refuse(identity is not None, "Unexpected original provisioning identity")
        else:
            _refuse(not provisioning.is_identity(identity), "Invalid original provisioning identity")


def _check_phase(intent, journal):
    """Exactly the evidence that the journal's phase implies is there."""
    phase, provision, git, publication = (journal[key] for key in ("phase", "provisioning", "git", "index_publication"))
    started, complete = phase != "prepared", phase == "complete"
    _refuse(started and provision["result"] is None, "Missing managed provisioning result")
    _refuse(started and provision["pending"] is not None, "Unfinished managed provisioning effect")
    if provision["result"] is not None:
        expected = provisioning.receipt(intent["plan"]["provisioning"]["items"])
        _refuse(provision["result"] != expected or set(provision["created"]) != set(expected["created"]),
                "Managed provisioning result differs from reviewed effects")
    if _before(phase, "git_prepared"):
        _refuse(git is not None, "Unexpected managed Git proof")
    elif _before(phase, "git_published"):
        _refuse(git is None, "Missing managed Git proof")
    elif not complete:
        _refuse(bool(intent["plan"]["changes"]) != (git is not None), "Managed Git proof does not match reviewed changes")
    _refuse(_before(phase, "feed_published") and (journal["feed"] is not None or journal["candidate_sha256"] is not None),
            "Unexpected managed later-stage evidence")
    if _before(phase, "index_publishing"):
        _refuse(publication is not None, "Unexpected managed index evidence")
    elif not complete:
        _refuse((git is None) != (publication is None), "Managed index evidence differs from Git effects")


def _common(paths, intent, journal, prior_raw):
    """Prove everything but Git and the database: retained evidence, journal, instance, binding, private roots and files."""
    plan, phase, sha = intent["plan"], journal["phase"], intent["prior_binding_sha256"]
    _refuse(digest(prior_raw) != sha or _evidence_changed(paths, intent, journal), "Managed retained evidence changed during application")
    _refuse((journal["plan_digest"], journal["intent_sha256"], journal["prior_binding_sha256"], journal["attribution"])
            != (plan["plan_digest"], intent["receipt_sha256"], sha, intent["attribution"]), "Managed journal does not match intent")
    _refuse(not set(journal["created_dirs"]) <= managed_files.required_dirs(intent) - journal["initial_dirs"].keys(),
            "Managed journal lists unreviewed directories")
    for path, identity in layout_files.folders_of(journal).items():
        _refuse(relative(path).split("/", 1)[0] not in layout_files._AREAS or not layout_files.is_identity(identity, mode=0o777),
                "Invalid managed directory evidence")
    _check_provision_record(journal["provisioning"], plan["provisioning"]["items"])
    prior = journal["prior_binding"]
    _refuse(not isinstance(prior, dict) or set(prior) != {"snapshot", "sha256", "created"} or type(prior["created"]) is not bool
            or (prior["sha256"], prior["snapshot"]) != (sha, str(history_snapshot(paths, sha))), "Invalid retained prior binding evidence")
    _check_phase(intent, journal)
    candidate = None
    if journal["candidate_sha256"] is not None:
        _, candidate, candidate_sha = managed_binding.derive(prior_raw, intent, _commit(intent, journal))
        _refuse(journal["candidate_sha256"] != candidate_sha, "Managed candidate evidence differs")
    _refuse(not all(managed_ancestry.is_folder(plan["identity"][name], path) for name, path in managed_ancestry._folders(paths)),
            "Managed instance identity changed")
    current = read_binding_bytes(paths)
    if current != prior_raw:
        _refuse(phase not in ("feed_published", "binding_published"), "Active binding changed before managed publication")
        _refuse(current != candidate, "Active binding differs from managed attempt")
    _provision_verify(paths, plan, journal)
    files = managed_files.verify(paths, intent, journal)
    _refuse(phase != "prepared" and files != managed_files.target(intent), "Published managed files changed")


def _initial_after_intent(paths, intent, prior_raw):
    plan = intent["plan"]
    _refuse(read_binding_bytes(paths) != prior_raw, "Original managed binding changed")
    files, metadata = managed_intent._scan(paths)
    _refuse(managed_intent._capture_authored(files, metadata) != intent["authored"]
            or inspect_git(paths.agentic_root, entire_worktree=True) != plan["git"], "Initial managed files or Git changed")
    state = inspect_runtime(paths.agentic_runtime, paths.agentic_root, plan["binding"]["instance_id"])
    managed_plan._state_evidence(paths, state, files)
    _refuse(state != plan["state"], "Initial managed runtime changed")
    return _provision_before(paths, plan)


def _check_source_if_present(intent):
    """The retained intent replaces an export that was removed, but one that is still there must be unchanged."""
    root, changed = intent["plan"]["export"]["root"], "Managed source export changed after capture"
    if not os.path.lexists(root):
        return
    try:
        manifest, sha = source_snapshot.validate_export(root)
    except (ValueError, OSError) as exc:
        raise _conflict(changed) from exc
    raw = managed_intent._decode(intent["export_manifest"])
    _refuse(sha != digest(raw) or manifest != json.loads(raw, object_pairs_hook=_unique), changed)
    try:
        managed_witness.recheck(root, manifest, intent["source_witnesses"])
    except ValueError as exc:
        raise _conflict("Managed source observations changed after capture") from exc


def _new_journal(paths, intent, prior_binding, provisioned):
    rootfd = layout_files._open_root(paths.agentic_root)
    try:
        root, folders = layout_files._identity(private_files.stat_folder(rootfd)), layout_files._directories(rootfd)
        gitdir, head = layout_files._head_identity(rootfd)
    finally:
        rootfd.close()
    return {"schema_version": 1, "phase": "prepared", "plan_digest": intent["plan"]["plan_digest"], "intent_sha256": intent["receipt_sha256"],
            "attribution": intent["attribution"], "prior_binding_sha256": intent["prior_binding_sha256"], "prior_binding": prior_binding,
            "root": root, "gitdir": gitdir, "head_identity": head, "initial_dirs": folders, "created_dirs": {}, "provisioning": provisioned,
            **dict.fromkeys(("git", "index_publication", "feed", "candidate_sha256", "result", "receipt_sha256"))}


def _start_journal(paths, intent, prior_binding, provisioned):
    journal = _new_journal(paths, intent, prior_binding, provisioned)
    managed_journal.write(Path(intent["plan"]["evidence"]["journal"]), journal)
    return journal


def _is_complete(pair):
    return "journal" in pair and managed_journal.read(pair["journal"])["phase"] == "complete"


def _check_completed(paths, sha):
    """Refuse a complete update that is not behind the installed binding."""
    with installation._validated_installed_binding(paths, timeout=10, offline_read_only=True) as record:
        fold = managed_fold.load(paths)
        for _ in range(128):
            metadata = record.get("managed_upgrade")
            # Folded updates have no evidence to replay, and the snapshots below the fold's tip may be deleted.
            if metadata is None or fold and metadata["plan_digest"] == fold["nodes"][-1]["plan_digest"]:
                break
            if metadata["plan_digest"] == sha:
                return
            raw = _snapshot(paths, metadata["prior_binding_sha256"])
            _refuse(digest(raw) != metadata["prior_binding_sha256"], "Managed prior binding changed")
            record = json.loads(raw, object_pairs_hook=_unique)
        raise _conflict("Managed completion does not belong to binding ancestry")


def _replay(paths, plan, attribution, pair):
    _check_completed(paths, plan["plan_digest"])
    journal = managed_journal.read(pair["journal"])
    _refuse(journal["attribution"] != attribution, "Managed replay attribution changed")
    prior_raw, intent_raw = _snapshot(paths, journal["prior_binding_sha256"]), _read(pair["intent"])
    _refuse(managed_intent._read_retained(paths, intent_raw, prior_raw)["plan"] != plan, "Managed replay plan changed")
    return _receipt(journal["result"], replayed=True, proof=_proof(paths, plan, intent_raw, pair["journal"]))


def _begin(paths, plan, attribution):
    """``(intent, prior binding bytes, journal)`` after the first writes; None for a plan that changes nothing."""
    managed_fold.fold(paths)
    intent = managed_intent.capture(paths, plan, attribution=attribution)
    if intent is None:
        return None
    _require_staging_devices(paths, plan, "prepared", intent_pending=True)
    prior_raw = read_binding_bytes(paths)
    before = _provision_before(paths, plan)
    retained = retain_prior_binding(paths, prior_raw, intent["prior_binding_sha256"])
    _publish_intent(Path(plan["evidence"]["intent"]), _encoded(intent))
    _fault_hook("intent_published")
    return intent, prior_raw, _start_journal(paths, intent, retained, before)


def _resume(paths, plan, attribution, pair):
    """``_begin`` for an interrupted update: from its retained evidence, which is proven again."""
    sha = plan["binding"]["record_sha256"]
    intent_raw, prior_raw = _read(pair["intent"]), _snapshot(paths, sha)
    intent = managed_intent._read_retained(paths, intent_raw, prior_raw)
    _refuse((intent["plan"], intent["attribution"]) != (plan, attribution), "Managed resume plan or attribution changed")
    _check_source_if_present(intent)
    intents, verified = _layout_proof(paths)
    managed_ancestry._verify_prior_for_resume(paths, json.loads(prior_raw, object_pairs_hook=_unique), prior_raw, plan["plan_digest"],
                                              layout_intents=intents, layout_verified=verified)
    journal = managed_journal.read(pair["journal"]) if "journal" in pair else None
    _require_staging_devices(paths, plan, journal["phase"] if journal else "prepared")
    if journal is None:
        before = _initial_after_intent(paths, intent, prior_raw)
        journal = _start_journal(paths, intent, {"snapshot": str(history_snapshot(paths, sha)), "sha256": sha, "created": False}, before)
    return intent, prior_raw, journal


class _Update:
    """The durable steps, each of which starts from the journal's phase and ends by recording the next one."""

    def __init__(self, paths, intent, prior_raw, journal):
        self.paths, self.intent, self.prior_raw, self.journal = paths, intent, prior_raw, journal
        self.plan, self.path = intent["plan"], Path(intent["plan"]["evidence"]["journal"])
        self.saved = deepcopy(journal)

    def save(self):
        _refuse(managed_journal.read(self.path) != self.saved, "Managed journal changed during application")
        managed_journal.write(self.path, self.journal)
        self.saved = deepcopy(self.journal)

    def record(self, phase):
        self.journal["phase"] = phase
        self.save()

    def check(self):
        _common(self.paths, self.intent, self.journal, self.prior_raw)

    def check_git(self, **options):
        return _check_git(self.paths, self.intent, self.journal, **options)

    def verify_git(self):
        return managed_git.verify(self.paths, self.intent, self.journal["git"], history_directory(self.paths))

    def run(self):
        steps = {"prepared": self.publish_files, "files_published": self.prepare_git, "git_prepared": self.publish_ref,
                 "ref_published": self.publish_index, "index_publishing": self.publish_index, "git_published": self.publish_feed,
                 "feed_published": self.publish_binding, "binding_published": self.publish_binding}
        self.check()
        if self.journal["git"] is not None:
            self.verify_git()
        self.check_git(allow_index_lock=self.journal["phase"] == "index_publishing")
        while (phase := self.journal["phase"]) != "complete":
            if phase != "prepared":
                self.check()
            steps[phase]()

    def publish_files(self):
        def hook(stage, **details):
            _fault_hook(stage, **details)
            if stage == "before_file":
                self.check()

        _check_runtime(self.paths, self.intent)
        _provision(self.paths, self.intent, self.journal, self.save)
        managed_files.publish(self.paths, self.intent, self.journal, self.save, hook)
        self.record("files_published")

    def prepare_git(self):
        _check_runtime(self.paths, self.intent)
        self.check_git()
        if self.plan["changes"]:
            self.journal["git"] = managed_git.prepare(self.paths, self.intent, history_directory(self.paths))
        self.record("git_prepared" if self.plan["changes"] else "git_published")

    def publish_ref(self):
        _check_runtime(self.paths, self.intent)
        head, before, commit = self.check_git(), self.intent["head"], self.journal["git"]["commit"]
        if head == before:
            layout_git._run(_runner(self.paths), ["update-ref", self.plan["git"]["branch"], commit, before])
            _fault_hook("ref_published")
        else:
            _refuse(head != commit, "Unexpected managed Git ref")
        self.record("ref_published")

    def publish_index(self):
        def check(lock, *, expected):
            _refuse(managed_journal.read(self.path) != self.journal, "Managed journal changed during Git index publication")
            self.check()
            _refuse(self.check_git(allow_index_lock=lock is not None) != self.journal["git"]["commit"],
                    "Managed ref changed during index publication")
            _check_runtime(self.paths, self.intent)

        _check_runtime(self.paths, self.intent)
        final = self.verify_git()
        gitfd = private_files.open_folder(self.paths.agentic_root / ".git")
        try:
            # Writes the journal itself, up to the phase git_published.
            layout_git._index_effect(gitfd, self.path, self.journal, body_of(self.intent["index"]), final, check)
            self.saved = deepcopy(self.journal)
        finally:
            gitfd.close()

    def publish_feed(self):
        commit = _commit(self.intent, self.journal)
        _refuse(self.check_git() != commit, "Managed Git ref is not final")
        if self.plan["changes"]:
            self.journal["feed"] = managed_feed.apply(self.paths, self.intent, commit)
            _fault_hook("feed_published")
        else:
            _check_runtime(self.paths, self.intent)
        self.record("feed_published")

    def publish_binding(self):
        paths, prior_raw, commit = self.paths, self.prior_raw, _commit(self.intent, self.journal)
        _refuse(self.check_git() != commit, "Managed Git ref changed before binding")
        _refuse(_check_runtime(paths, self.intent, commit) != self.journal["feed"], "Managed feed journal differs")
        _, raw, sha = managed_binding.derive(prior_raw, self.intent, commit)
        current = read_binding_bytes(paths)
        _refuse(current not in (prior_raw, raw), "Managed binding changed before publication")
        self.journal["candidate_sha256"] = sha
        self.save()

        def replace(folder, temporary, name):
            _refuse(read_binding_bytes(paths) != prior_raw, "Managed binding changed during publication")
            upgrade._replace(folder / temporary, folder / name)

        if current == prior_raw:
            layout_intent.place(require_private_directory(paths.instance_root / "config"), upgrade.RECORD, raw, replace)
            _fault_hook("binding_published")
        self.record("binding_published")
        prior = json.loads(prior_raw, object_pairs_hook=_unique)
        self.journal["result"] = managed_ancestry.result(prior, self.plan, self.journal, commit, sha)
        self.record("complete")


def apply(paths, plan, *, attribution, acknowledge_grants=False):
    """The instance must be stopped and stay the caller's alone: the store lock only holds off cooperating writers."""
    posix_files.require_anonymous_publication()
    managed_plan.validate_plan(paths, plan)
    wanted = managed_intent._retained_plan(plan)
    attributed = normalize_attribution(attribution, trust="host_installer")
    _refuse(type(acknowledge_grants) is not bool or acknowledge_grants != wanted["acknowledge_grants"],
            "Managed grant acknowledgement changed")
    sha = wanted["plan_digest"]
    with Store(paths.agentic_runtime).lock(exclusive=True, timeout=10):
        posix_files.prepare_publication(Path(paths.agentic_runtime) / "publish-staging")
        evidence = managed_journal.discover(paths)
        pair = evidence.get(sha)
        if pair and _is_complete(pair):
            return _replay(paths, wanted, attributed, pair)
        _refuse(any(key != sha and not _is_complete(other) for key, other in evidence.items()), "Another managed operation is incomplete")
        started = _resume(paths, wanted, attributed, pair) if pair else _begin(paths, wanted, attribution)
        if started is None:
            return _receipt({
                "schema_version": 2, "kind": "agentic_managed_update_v2", "plan_digest": sha, "no_change": True,
                "upgrade_commit": wanted["git"]["head"], "sha256": wanted["binding"]["record_sha256"], "packages_updated": [],
                "provisioning": provisioning.receipt([]), "prior_binding": None, "change_id": None, "sequence": None})
        update = _Update(paths, *started)
        update.run()
        open_installation(paths, tuple(wanted["selected_extensions"]))
        return _receipt(update.journal["result"], worked=True, recovered=pair is not None,
                        proof=_proof(paths, wanted, _encoded(update.intent), update.path))
