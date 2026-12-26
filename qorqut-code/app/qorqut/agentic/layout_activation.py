import json
import os
from pathlib import Path
import re

from qorqut import posix_files
from qorqut.private_files import fsync_directory, read_private_file, require_private_directory
from qorqut_agentic.changes import normalize_attribution
from qorqut_agentic.errors import UnsafePathError
from qorqut_agentic.files import split_path
from qorqut_agentic.store import Store
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from . import installation, layout_binding, layout_files, layout_git, layout_intent, layout_runtime
from .layout_intent import _conflict, _safe_ancestors, complete_plan, history_names, place
from .support import canonical, decoded, digest, relative
from .upgrade import MAX_RECORD, RECORD, _unique, history_directory, history_snapshot, read_binding_bytes

_NAME = re.compile(r"activation-layout-([0-9a-f]{64})\.json\Z")
_LIMIT = layout_runtime._LIMIT
_PROBE_PATHS = 100000


def _read(path):
    return layout_runtime.read_step(path, ("binding_prepared", "complete"), "Invalid layout activation journal")


def _journal_name(plan_digest):
    return f"activation-layout-{plan_digest}.json"


def _evidence(paths, intent, *, offline_read_only=False):
    """``(inputs, result, candidate binding)`` that the retained receipts give for the intent's activation journal."""
    plan, attribution = intent["plan"], intent["attribution"]
    _, path, found, relocation, git, candidate, sha, _ = layout_runtime._evidence(
        paths, plan, attribution, binding=False, current=False, retained=True)
    runtime, store = layout_runtime._read(path), Store(paths.agentic_runtime)
    with store.lock(exclusive=False, timeout=10):
        receipt = layout_runtime._read_verified_receipt(store, plan, attribution, found, relocation, git, sha, runtime,
                                                        offline_read_only=offline_read_only)
    if found != intent:
        raise _conflict("Activation intent changed")
    inputs = {"plan_digest": plan["plan_digest"], "original_binding_sha256": intent["prior_binding_sha256"],
              "candidate_binding_sha256": sha, "attribution": attribution}
    for key, row in (("intent_sha256", intent), ("relocation_sha256", relocation), ("git_receipt_sha256", git),
                     ("runtime_journal_sha256", runtime), ("database_receipt_sha256", receipt)):
        inputs[key] = row["receipt_sha256"]
    return inputs, {"commit": git["commit"], "binding_sha256": sha, "change_id": receipt["change_id"], "sequence": receipt["sequence"],
                    "activation": True}, candidate


def _verify(paths, intent, journal, *, offline_read_only=False):
    inputs, result, candidate = _evidence(paths, intent, offline_read_only=offline_read_only)
    if journal["inputs"] != inputs or journal["result"] not in (None, result):
        raise _conflict("Layout activation evidence changed")
    return result, candidate


def incomplete(paths, intents, *, _verified=None, offline_read_only=False):
    """The intents without a complete activation; ``_verified`` receives ``{plan digest: (journal, (result, candidate))}``."""
    directory, pending = history_directory(paths), {item["plan"]["plan_digest"]: item for item in intents}
    known = dict(pending)
    for name in history_names(directory) if os.path.lexists(directory) else ():
        if not name.startswith("activation-layout"):
            continue
        match = _NAME.fullmatch(name)
        if not match or match[1] not in known:
            raise _conflict("Unknown layout activation journal")
        journal = _read(directory / name)
        verified = _verify(paths, known[match[1]], journal, offline_read_only=offline_read_only)
        if _verified is not None:
            _verified[match[1]] = journal, verified
        if journal["phase"] == "complete":
            del pending[match[1]]
    return [item for item in intents if item["plan"]["plan_digest"] in pending]


def validate_completed(paths, record, *, _intents=None, _verified=None, offline_read_only=False):
    return _validate_completed_record(paths, record, read_binding_bytes(paths), _intents=_intents, _verified=_verified,
                                      offline_read_only=offline_read_only)


def _validate_completed_record(paths, record, raw, *, _intents=None, _verified=None, offline_read_only=False):
    """The candidate that the evidence gives for a current or historical binding with a layout upgrade; None without one."""
    try:
        if json.loads(raw, object_pairs_hook=_unique) != record:
            raise ValueError("binding bytes differ")
    except (TypeError, ValueError) as exc:
        raise _conflict("Invalid completed layout binding bytes") from exc
    metadata = record.get("layout_upgrade")
    intents = layout_intent.retained_intents(paths) if _intents is None else _intents
    if metadata is None:
        if intents:
            raise _conflict("Installed binding lacks completed layout identity")
        return None
    if len(intents) != 1:
        raise _conflict("Unexpected retained layout intent")
    sha = metadata.get("plan_digest") if isinstance(metadata, dict) else None
    if intents[0]["plan"]["plan_digest"] != sha:
        raise _conflict("Matching completed layout intent required")
    if _verified and sha in _verified:
        journal, (result, candidate) = _verified[sha]
    else:
        journal = _read(history_directory(paths) / _journal_name(sha))
        result, candidate = _verify(paths, intents[0], journal, offline_read_only=offline_read_only)
    if journal["phase"] != "complete" or record != candidate or digest(raw) != result["binding_sha256"]:
        raise _conflict("Completed layout activation does not match binding")
    return candidate


def _object(info):
    return info.st_dev, info.st_ino


def _refuses(error, action, *arguments):
    try:
        action(*arguments)
    except error:
        return True
    return False


def _probe_effects(folder):
    """An unnamed file gets a name, a link never replaces, and a rename replaces with the very same file."""
    pending = posix_files.anonymous_file(folder, read=True)
    try:
        layout_files.write_all(pending.fd, b"probe")
        private_files.sync_folder(pending.fd)
        posix_files.publish(pending, folder, "one")
    finally:
        posix_files.discard(pending)
    private_files.link_entry(folder, "one", "two")
    if not _refuses(FileExistsError, private_files.link_entry, folder, "one", "two"):
        raise _conflict("Exclusive publication is unavailable")
    private_files.remove_entry(folder, "two")
    target = private_files.create_file(folder, "two", mode=0o600)
    try:
        layout_files.write_all(target, b"distinct target")
        private_files.sync_folder(target)
    finally:
        os.close(target)
    source = _object(private_files.stat_entry(folder, "one"))
    if source == _object(private_files.stat_entry(folder, "two")):
        raise _conflict("Replacement probe operands are not distinct")
    private_files.rename_entry(folder, "one", "two")
    private_files.sync_folder(folder)
    if not _refuses(FileNotFoundError, private_files.stat_entry, folder, "one"):
        raise _conflict("Replacement probe did not remove its source")
    replaced = private_files.open_read(folder, "two")
    try:
        if _object(os.fstat(replaced)) != source or os.read(replaced, 32) != b"probe":
            raise _conflict("Replacement probe destination differs from its source")
    finally:
        os.close(replaced)


def _probe(parent):
    directory = Path(private_files.make_temporary_folder(folder=parent, prefix=".layout-probe-"))
    private_files.set_private(directory, mode=0o700)
    folder = private_files.open_folder(directory)
    try:
        try:
            _probe_effects(folder)
        finally:
            for name in ("one", "two"):
                private_files.remove_entry(folder, name, missing_ok=True)
    finally:
        folder.close()
        private_files.remove_folder(directory.parent, directory.name)
        fsync_directory(parent)
    if os.path.lexists(directory):
        raise _conflict("Layout filesystem probe was not cleaned")


def _probe_paths(paths, plan):
    """Every source and target path of the plan, checked before the first probe writes anything."""
    moves, files, root = plan.get("path_map"), plan.get("files"), Path(paths.agentic_root)
    if not isinstance(moves, dict) or not isinstance(files, dict):
        raise _conflict("Invalid authored probe path collection")
    excess = _conflict("Authored probe paths exceed inspection bound")
    if len(moves) > _PROBE_PATHS or len(files) > _PROBE_PATHS:
        raise excess
    _safe_ancestors(root)
    if not all(isinstance(destinations, list) for destinations in moves.values()):
        raise _conflict("Invalid authored probe destinations")
    if sum(map(len, moves.values())) > _PROBE_PATHS:
        raise excess
    resolved, result = root.resolve(strict=True), []
    for name in (*moves, *(path for destinations in moves.values() for path in destinations), *files):
        try:
            parts = split_path(relative(name))
            path = root.joinpath(*parts)
            if not 2 <= len(parts) <= 64 or parts[0] not in layout_files._AREAS:
                raise ValueError("unsupported authored path")
            _safe_ancestors(path)
            if not path.resolve().is_relative_to(resolved):
                raise ValueError("authored path escapes root")
        except (ValueError, TypeError, OSError, UnsafePathError) as exc:
            raise _conflict("Unsafe authored probe path") from exc
        result.append(name)
    return result


def _probe_filesystems(paths, plan):
    """Try the publication primitives in every existing folder in which the application will publish."""
    names, root = _probe_paths(paths, plan), Path(paths.agentic_root)
    folders, targets = {root, root / ".git", Path(paths.instance_root) / "config"}, {(root / name).parent for name in names}
    rootfd = layout_files._open_root(root)
    try:
        head = decoded(layout_files._head_identity(rootfd)[1])
    finally:
        rootfd.close()
    if head.startswith(b"ref: refs/heads/") and head.endswith(b"\n"):
        ref = os.fsdecode(head[5:-1])
        if {"", ".", ".."}.intersection(ref.split("/")):
            raise _conflict("Unsafe Git reference destination")
        targets.add((root / ".git" / ref).parent)
    if history_directory(paths).exists():
        folders.add(history_directory(paths))
    folders.update(next(folder for folder in (target, *target.parents) if folder.exists()) for target in targets)
    try:
        for folder in sorted(folders):
            _safe_ancestors(folder)
        for folder in sorted(folders):
            _probe(folder)
    except OSError as exc:
        raise _conflict(f"Filesystem cannot support offline layout publication: {exc}") from exc


def _prior_bytes(paths, intent):
    return read_private_file(history_snapshot(paths, intent["prior_binding_sha256"]), max_bytes=MAX_RECORD)


def _project(paths, plan, intent):
    layout_binding.project(_prior_bytes(paths, intent), plan, intent)


def _begin(paths, plan, attribution, matches):
    """The retained intent after the probes, captured now when there is none."""
    if matches:
        _project(paths, plan, matches[0])
        _probe_filesystems(paths, plan)
        return matches[0]
    from .upgrade import prepare_upgrade

    try:
        current = prepare_upgrade(paths, plan["export"]["root"], plan["selected_extensions"])
    except (KeyError, TypeError) as exc:
        raise DomainError("invalid_plan", "The offline layout plan is malformed") from exc
    if current != plan:
        raise _conflict("The instance changed since layout preparation")
    _probe_filesystems(paths, plan)
    layout_intent.begin(paths, plan, attribution=attribution)
    intent = next(item for item in layout_intent.retained_intents(paths) if item["plan"] == plan)
    _project(paths, plan, intent)
    return intent


def _open_candidate(paths, candidate):
    installation._open_record(paths, candidate, tuple(candidate["selected_extensions"]))


def _publish_stages(paths, plan, attribution, directory):
    """Continue with the first stage whose successor has no journal yet."""
    def missing(kind):
        return not os.path.lexists(directory / f"{kind}-{plan['plan_digest']}.json")

    if missing("git-layout"):
        layout_files.relocate(paths, plan, attribution=attribution)
    if missing("runtime-layout"):
        layout_git.publish(paths, plan, attribution=attribution)


def _activate(paths, plan, attribution, intent, path):
    """Publish the migrated binding after every other stage and complete the activation journal."""
    def verify_published():
        layout_runtime.verify_published(paths, plan, attribution=attribution)

    old = _prior_bytes(paths, intent)
    if os.path.lexists(path):
        journal = _read(path)
        result, candidate = _verify(paths, intent, journal)
        if journal["phase"] != "binding_prepared":
            raise _conflict("Unexpected activation phase")
        raw = canonical(candidate) + b"\n"
    else:
        layout_runtime.apply(paths, plan, attribution=attribution)
        verify_published()
        candidate, raw, _ = layout_binding.build_candidate(paths, plan)
        if read_binding_bytes(paths) != old:
            raise _conflict("Original active binding changed")
        _open_candidate(paths, candidate)
        inputs, result, _ = _evidence(paths, intent)
        journal = {"schema_version": 1, "phase": "binding_prepared", "inputs": inputs, "result": None}
        layout_files._journal_write(path, journal)
    active = read_binding_bytes(paths)
    if active not in (old, raw):
        raise _conflict("Active binding is neither original nor candidate")
    verify_published()
    _open_candidate(paths, candidate)
    if active == old:
        verify_published()
        if _verify(paths, intent, journal) != (result, candidate) or read_binding_bytes(paths) != old or _read(path) != journal:
            raise _conflict("Binding or activation evidence changed")
        place(require_private_directory(Path(paths.instance_root) / "config"), RECORD, raw, private_files.rename_entry)
    if read_binding_bytes(paths) != raw:
        raise _conflict("Candidate binding changed")
    verify_published()
    _open_candidate(paths, candidate)
    result, _ = _verify(paths, intent, journal)
    if _read(path) != journal:
        raise _conflict("Activation evidence changed")
    journal.update(phase="complete", result=result)
    layout_files._journal_write(path, journal)
    return result


def apply(paths, plan, *, attribution):
    """Apply a complete layout plan to the stopped instance, or continue or confirm its earlier application."""
    posix_files.require_anonymous_publication()
    normalize_attribution(attribution, trust="host_installer")
    if not complete_plan(plan) or set(plan) != layout_binding.PLAN_KEYS:
        raise DomainError("invalid_plan", "A complete fingerprinted layout plan is required")
    sha = plan["plan_digest"]

    def outcome(result, replayed):
        return {"schema_version": 2, "kind": "agentic_layout_v2", "plan_digest": sha, "no_change": False, **result,
                "worked": not replayed, "replayed": replayed}

    with Store(paths.agentic_runtime).lock(exclusive=True, timeout=10):
        posix_files.prepare_publication(Path(paths.agentic_runtime) / "publish-staging")
        pending = layout_intent.incomplete_intents(paths)
        matches = [item for item in layout_intent.retained_intents(paths) if item["plan"]["plan_digest"] == sha]
        if any((item["plan"], item["attribution"]) != (plan, attribution) for item in matches) or any(item["plan"] != plan for item in pending):
            raise _conflict("Another layout intent or attribution is incomplete")
        directory = history_directory(paths)
        path = directory / _journal_name(sha)
        if matches and not pending:
            journal = _read(path)
            result, candidate = _verify(paths, matches[0], journal)
            if journal["phase"] != "complete" or read_binding_bytes(paths) != canonical(candidate) + b"\n":
                raise _conflict("Completed activation binding changed")
            _open_candidate(paths, candidate)
            return outcome(result, True)
        intent = _begin(paths, plan, attribution, matches)
        _publish_stages(paths, plan, attribution, directory)
        return outcome(_activate(paths, plan, attribution, intent, path), False)
