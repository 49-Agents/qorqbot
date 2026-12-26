import json
import os

from qorqut import file_identity
from qorqut.private_files import read_private_file
from qorqut_agentic.changes import package_ids_of
from qorqut_agentic.store import Store, _verify_layout
from qorqut_system import private_files

from . import (copy_identity, layout_files, layout_git, layout_runtime, managed_binding, managed_feed, managed_files, managed_fold,
               managed_git, managed_intent, managed_journal, managed_verified, provisioning)
from .installation import MAX_RECORD, _validate_binding
from .layout_activation import _validate_completed_record
from .layout_intent import MAX_INTENT_BYTES, _conflict, body_of
from .support import crosses_link, digest, encoded, is_hex
from .upgrade import _installed_selection, _unique, history_directory, history_snapshot

_LIMIT = 128
INSTANCE_KEYS = ("instance_id", "root", "state", "initial_commit")
_LINKS = ("plan_digest", "prior_binding_sha256", "intent_sha256")


def _folders(paths):
    return ("root", paths.agentic_root), ("state", paths.agentic_runtime)


def is_folder(saved, path):
    info = os.stat(path, follow_symlinks=False)
    return file_identity.matches(saved, {"device": info.st_dev, "inode": info.st_ino}, file_identity.parent_volume(path))


def _identity(paths, record, expected):
    if any(record.get(key) != expected.get(key) for key in INSTANCE_KEYS):
        raise _conflict("Managed ancestry changes instance identity")
    if any(not path.is_absolute() or crosses_link(path) for _, path in _folders(paths)):
        raise _conflict("Unsafe managed instance identity")


def _metadata(record):
    metadata = record.get("managed_upgrade")
    if (not isinstance(metadata, dict) or set(metadata) != {"format_version", "resulting_commit", *_LINKS}
            or type(metadata["format_version"]) is not int or metadata["format_version"] != 1
            or not all(is_hex(metadata[key]) for key in _LINKS) or not is_hex(metadata["resulting_commit"], 40)):
        raise _conflict("Malformed managed binding metadata")
    return metadata


def _read_node(paths, metadata, pair):
    """``(prior binding, intent, journal)`` as retained bytes, and the parsed journal."""
    prior_raw = read_private_file(history_snapshot(paths, metadata["prior_binding_sha256"]), max_bytes=MAX_RECORD)
    if digest(prior_raw) != metadata["prior_binding_sha256"]:
        raise _conflict("Managed prior binding changed")
    return prior_raw, read_private_file(pair["intent"], max_bytes=MAX_INTENT_BYTES), *managed_journal.read_raw(pair["journal"])


def _check_identities(paths, record, intent, journal):
    """The present folders are the recorded ones, or a copy receipt accepts them.

    Of ``intent`` only ``plan.plan_digest``, ``plan.identity`` and ``receipt_sha256`` are read."""
    copied = copy_identity.accepts(paths, record, intent, journal)
    for name, path in _folders(paths):
        if not copied and not is_folder(intent["plan"]["identity"][name], path):
            raise _conflict("Managed instance directory identity changed")
    rootfd = layout_files._open_root(paths.agentic_root)
    try:
        gitdir, _ = layout_files._head_identity(rootfd)
        root = private_files.stat_folder(rootfd)
        if not copied and not (file_identity.matches(journal["gitdir"], gitdir, root.st_dev) and file_identity.matches(
                journal["root"], layout_files._identity(root), file_identity.fd_parent_volume(rootfd))):
            raise _conflict("Managed Git or authored root identity changed")
    finally:
        rootfd.close()


def _check_ancestor(paths, commit):
    git = layout_git._runner(paths.agentic_root, history_directory(paths))
    if layout_git._probe(git, ["merge-base", "--is-ancestor", commit, "HEAD"]).returncode:
        raise _conflict("Managed completion commit is not in current Git ancestry")


def _database(paths, offline_read_only):
    store = Store(paths.agentic_runtime)
    return layout_runtime._offline_reader(store) if offline_read_only else store.reader()


def _belongs(journal, metadata, receipt_sha256, plan_digest):
    return (plan_digest == journal["plan_digest"] == metadata["plan_digest"] and journal["phase"] == "complete"
            and receipt_sha256 == journal["intent_sha256"] == metadata["intent_sha256"]
            and journal["prior_binding_sha256"] == metadata["prior_binding_sha256"])


def _has_file_effects(journal):
    return any(journal[key] is not None for key in ("git", "feed", "index_publication"))


def _check_effects(paths, intent, journal, commit, offline_read_only):
    """The commit, index publication and feed event of an update that changed files."""
    git, publication = journal["git"], journal["index_publication"]
    if git is None or git["commit"] != commit:
        raise _conflict("Managed Git proof is missing")
    final = managed_git.verify(paths, intent, git, history_directory(paths))
    if not layout_git.is_publication(publication) or publication["replacement"]["sha256"] != git["final_index"]["sha256"]:
        raise _conflict("Managed index publication evidence differs")
    original, replacement = publication["original"], publication["replacement"]
    if (not layout_git.has_counts(publication) or original["mode"] != replacement["mode"]
            or (original["size"], replacement["size"]) != (len(body_of(intent["index"])), len(final))):
        raise _conflict("Malformed managed index publication identity")
    with _database(paths, offline_read_only) as conn:
        conn.execute("BEGIN")
        _verify_layout(conn, "3")
        event = managed_feed.verify_event(conn, intent, commit)
    if journal["feed"] != event:
        raise _conflict("Managed event receipt differs")


def _check_provisioning(paths, metadata, items, provision, retained):
    sha, expected = metadata["prior_binding_sha256"], provisioning.receipt(items)
    if (not isinstance(provision, dict) or set(provision) != {"original", "created", "pending", "result"} or provision["pending"] is not None
            or set(provision["created"]) != set(expected["created"]) or provision["result"] != expected or not isinstance(retained, dict)
            or set(retained) != {"snapshot", "sha256", "created"} or type(retained["created"]) is not bool
            or (retained["snapshot"], retained["sha256"]) != (str(history_snapshot(paths, sha)), sha)):
        raise _conflict("Managed retained or provisioning evidence differs")
    origins = provision["original"]
    if set(origins) != {item["name"] for item in items}:
        raise _conflict("Managed provisioning origin evidence differs")
    for item in items:
        name, missing = item["name"], item["state"] == "missing"
        if missing and origins[name] is not None:
            raise _conflict("Invalid original provisioning identity")
        identity = provision["created"][name] if missing else origins[name]
        if not provisioning.is_identity(identity):
            raise _conflict("Invalid managed provisioning identity")


def packages_updated(prior, plan):
    old, new = ({package["id"]: package for package in inventory["packages"]} for inventory in (prior["inventory"], plan["target_inventory"]))
    return sorted({name for name in {*old, *new} if old.get(name) != new.get(name)}.union(
        package_ids_of([row["path"] for row in plan["changes"]])))


def result(prior, plan, journal, commit, sha):
    """What the journal of a complete update records for its caller; ``sha`` is the digest of the new binding."""
    event = journal["feed"] or {"change_id": None, "sequence": None}
    return {"schema_version": 2, "kind": "agentic_managed_update_v2", "plan_digest": plan["plan_digest"], "no_change": False,
            "upgrade_commit": commit, "sha256": sha,
            "packages_updated": packages_updated(prior, plan),
            "provisioning": journal["provisioning"]["result"], "prior_binding": journal["prior_binding"],
            "change_id": event["change_id"], "sequence": event["sequence"]}


def _load_node(paths, record, evidence, *, offline_read_only=False, _read=None):
    """``(prior bytes, intent, journal, binding bytes)`` of one completed update after its full proof.

    ``_read`` is the result of ``_read_node`` when the caller already has it."""
    metadata = _metadata(record)
    sha, commit = metadata["plan_digest"], metadata["resulting_commit"]
    pair = evidence.get(sha)
    if not pair or set(pair) != {"intent", "journal"}:
        raise _conflict("Managed completion evidence is missing")
    prior_raw, intent_raw, _, journal = _read or _read_node(paths, metadata, pair)
    intent = managed_intent._read_retained(paths, intent_raw, prior_raw)
    plan = intent["plan"]
    _check_identities(paths, record, intent, journal)
    if not _belongs(journal, metadata, intent["receipt_sha256"], plan["plan_digest"]) or journal["attribution"] != intent["attribution"]:
        raise _conflict("Managed completion evidence differs")
    if journal["head_identity"] != encoded(f"ref: {plan['git']['branch']}\n".encode()):
        raise _conflict("Managed symbolic HEAD evidence differs")
    if not set(journal["created_dirs"]) <= managed_files.required_dirs(intent) - journal["initial_dirs"].keys():
        raise _conflict("Managed authored directory evidence differs")
    if plan["changes"]:
        _check_effects(paths, intent, journal, commit, offline_read_only)
    elif commit != intent["head"] or _has_file_effects(journal):
        raise _conflict("Managed binding-only completion has file effects")
    _check_ancestor(paths, commit)
    candidate, candidate_raw, candidate_sha = managed_binding.derive(prior_raw, intent, commit)
    if record != candidate or journal["candidate_sha256"] != candidate_sha:
        raise _conflict("Managed candidate differs from retained proof")
    _check_provisioning(paths, metadata, plan["provisioning"]["items"], journal["provisioning"], journal["prior_binding"])
    if journal["result"] != result(json.loads(prior_raw, object_pairs_hook=_unique), plan, journal, commit, candidate_sha):
        raise _conflict("Managed completion result differs")
    return prior_raw, intent, journal, candidate_raw


def _load_known_node(paths, record, metadata, journal, known):
    """The checks of ``_load_node`` that depend on more than the retained bytes, which were already proven as a whole."""
    if not _belongs(journal, metadata, known["receipt_sha256"], known["plan_digest"]):
        raise _conflict("Managed completion evidence differs")
    _check_identities(paths, record, {"plan": {"plan_digest": known["plan_digest"], "identity": known["identity"]},
                                      "receipt_sha256": known["receipt_sha256"]}, journal)
    commit = metadata["resulting_commit"]
    if known["changes"]:
        if journal["git"] is None or journal["git"]["commit"] != commit or journal["feed"] is None:
            raise _conflict("Managed Git proof is missing")
        with _database(paths, False) as conn:
            conn.execute("BEGIN")
            _verify_layout(conn, "3")
            managed_feed.verify_recorded_event(conn, journal["feed"])
    elif _has_file_effects(journal):
        raise _conflict("Managed binding-only completion has file effects")
    _check_ancestor(paths, commit)
    return True


def verify(paths, record, raw, *, layout_intents, layout_verified=None, offline_read_only=False):
    """The plan digests of all updates behind the installed binding, each complete and proven; no other may be retained."""
    return _verify_chain(paths, record, raw, managed_journal.discover(paths), layout_intents, layout_verified, offline_read_only)


def _verify_prior_for_resume(paths, record, raw, pending_digest, *, layout_intents, layout_verified=None):
    """``verify`` without the one update that is being resumed, which must be incomplete."""
    evidence = managed_journal.discover(paths)
    pair = evidence.pop(pending_digest, None)
    if pair is None:
        raise _conflict("Managed pending intent is missing")
    if "journal" in pair and managed_journal.read(pair["journal"])["phase"] == "complete":
        raise _conflict("Managed completion cannot be treated as an unfinished attempt")
    return _verify_chain(paths, record, raw, evidence, layout_intents, layout_verified, True)


def _check_database(paths, record, offline_read_only):
    with _database(paths, offline_read_only) as conn:
        conn.execute("BEGIN")
        _verify_layout(conn, "3")
        meta = dict(map(tuple, conn.execute("SELECT key,value FROM meta")))
    if ((meta.get("schema_version"), meta.get("root_path"), meta.get("instance_id")) != ("3", str(paths.agentic_root), record.get("instance_id"))
            or not meta.get("initialized_at")):
        raise _conflict("Managed runtime identity differs")


def _attempt(function, *args):
    """None when the cache or a check against it fails: then the full proof decides."""
    try:
        return function(*args)
    except Exception:
        return None


def _prove_node(paths, record, raw, sha, evidence, known, offline_read_only):
    """``(prior bytes, prior record, whether that record holds only the fields of the walk)`` of a proven node."""
    metadata = _metadata(record) if known is not None else None
    read = key = None
    if known is not None:
        read = _read_node(paths, metadata, evidence[metadata["plan_digest"]])
        prior_raw, intent_raw, journal_raw, journal = read
        key = _attempt(managed_verified.node_key, paths, sha, metadata["prior_binding_sha256"], intent_raw, journal_raw)
        entry = known.get(key)
        if entry is not None and _attempt(_load_known_node, paths, record, metadata, journal, entry):
            return prior_raw, dict(entry["prior"]), True
        record = json.loads(raw, object_pairs_hook=_unique)
    prior_raw, intent, _, candidate_raw = _load_node(paths, record, evidence, offline_read_only=offline_read_only, _read=read)
    if candidate_raw != raw:
        raise _conflict("Managed candidate bytes differ")
    prior = json.loads(prior_raw, object_pairs_hook=_unique)
    fact = key and _attempt(managed_verified.facts, intent, prior)
    if fact:
        known[key] = fact
        managed_verified.remember(paths, key, fact)
    return prior_raw, prior, False


def _verify_chain(paths, record, raw, evidence, layout_intents, layout_verified, offline_read_only):
    _installed_selection(record)
    _check_database(paths, record, offline_read_only)
    initial, used, hashes, size, partial, sha = record, set(), set(), 0, False, digest(raw)
    fold = managed_fold.load(paths)
    # Offline and read-only callers leave no cache behind and prove everything again.
    known = None if offline_read_only else managed_verified.load(paths)
    if known is not None and "managed_upgrade" in record and _attempt(lambda: json.loads(raw, object_pairs_hook=_unique)) != record:
        raise _conflict("Managed candidate bytes differ")

    def count(amount):
        nonlocal size
        size += amount
        if size > MAX_INTENT_BYTES:
            raise _conflict("Managed ancestry exceeds cumulative evidence bound")

    if "managed_upgrade" in record:
        count(len(raw))
    reached = fold is None
    while "managed_upgrade" in record:
        if len(hashes) >= _LIMIT:
            raise _conflict("Managed ancestry exceeds its bound")
        if sha in hashes:
            raise _conflict("Managed ancestry contains a cycle")
        hashes.add(sha)
        _identity(paths, record, initial)
        metadata = record["managed_upgrade"]
        plan_digest = metadata.get("plan_digest") if isinstance(metadata, dict) else None
        if not is_hex(plan_digest):
            raise _conflict("Malformed managed ancestry plan digest")
        if plan_digest in used:
            raise _conflict("Duplicate managed ancestry node")
        if fold is not None and sha == fold["tip_sha256"]:
            raw, record, amount = managed_fold.check(paths, fold, record, initial, offline_read_only=offline_read_only)
            count(amount)
            partial, reached = False, True
            break
        if fold is not None and any(node["plan_digest"] == plan_digest for node in fold["nodes"]):
            raise _conflict("Duplicate managed ancestry node")
        pair = evidence.get(plan_digest, {})
        if not is_hex(metadata.get("prior_binding_sha256")) or set(pair) != {"intent", "journal"}:
            raise _conflict("Managed ancestry evidence is missing or malformed")
        for path in (pair["intent"], pair["journal"], history_snapshot(paths, metadata["prior_binding_sha256"])):
            try:
                count(os.stat(path, follow_symlinks=False).st_size)
            except OSError as exc:
                raise _conflict("Managed ancestry evidence is missing") from exc
        sha_before = metadata["prior_binding_sha256"]
        raw, record, partial = _prove_node(paths, record, raw, sha, evidence, known, offline_read_only)
        used.add(plan_digest)
        sha = sha_before
    if not reached:
        raise _conflict("Managed ancestry fold is not in the binding ancestry")
    if partial:
        record = json.loads(raw, object_pairs_hook=_unique)
    if set(evidence) != used:
        raise _conflict("Unfinished or orphan managed update requires explicit offline resume")
    _identity(paths, record, initial)
    candidate = _validate_completed_record(paths, record, raw, _intents=layout_intents, _verified=layout_verified,
                                           offline_read_only=offline_read_only)
    _validate_binding(paths, record, _verified_candidate=candidate, _historical=True)
    return used
