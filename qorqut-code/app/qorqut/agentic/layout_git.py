from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
import struct
import time
from types import SimpleNamespace

from qorqut import file_identity, native_paths, posix_files
from qorqut.private_files import read_private_file
from qorqut_agentic.history import _GIT_OPTIONS, GitRunner
from qorqut_system import private_files, processes
from qorqut_system.errors import PipeExchange

from . import layout_files as files
from .layout_inspection import GIT_OPERATIONS
from .layout_intent import _conflict, body_of, incomplete_intents, item_of, object_id, parse_sealed, read_held
from .support import HEX, decoded, digest, is_count, is_hex

_KEYS = {"schema_version", "phase", "plan_digest", "intent_sha256", "relocation_sha256", "attribution", "root", "gitdir",
         "head_identity", "parent", "original_index_sha256", "identity", "timestamp", "message", "tree", "commit", "final_index",
         "receipt_sha256"}
_LIMIT, _AREAS, _OID = files._LIMIT, files._AREAS, HEX[40]
_IDENTITY = {"name": "Agentic Layout Migration", "email": "agentic-layout@localhost"}
_PHASES = ("preparing", "prepared", "ref_publishing", "ref_published", "index_publishing", "git_published")
_OWNED = ("device", "inode", "mode", "size", "mtime_ns")
_FILTERS = ["config", "--local", "--includes", "--name-only", "--null", "--get-regexp",
            r"^filter\..*\.(clean|smudge|process|required)$"]
_PLAIN = {"GIT_NO_REPLACE_OBJECTS": "1"}
_INDEX_BYTES = 96 * 1024 * 1024
_KIND, _FOREIGN = "git-layout", "Another or unknown layout journal exists"


def _authored_path(path):
    return path.split("/", 1)[0] in _AREAS


def _index_entries(raw):
    """``{path: (mode, object id, assume-unchanged)}`` of a version 2 or 3 index with plain entries and no extension but TREE."""
    try:
        end = len(raw) - 20
        if not 12 <= end <= _LIMIT - 20 or hashlib.sha1(raw[:end]).digest() != raw[end:]:
            raise ValueError("size or checksum")
        magic, version, count = struct.unpack_from(">4sII", raw)
        if magic != b"DIRC" or version not in (2, 3) or count > 300000:
            raise ValueError("header")
        offset, result = 12, {}
        for _ in range(count):
            if offset + 62 > end:
                raise ValueError("truncated entry")
            mode, oid, flags = struct.unpack_from(">24xI12x20sH", raw, offset)
            stop = raw.index(b"\0", offset + 62, end)
            name = raw[offset + 62:stop]
            path = name.decode("utf-8")
            # The flags hold assume-valid (8000), extended (4000), the stage (3000) and the length of the name.
            if flags & 0x7000 or not path or path in result or flags & 0xFFF != min(len(name), 0xFFF):
                raise ValueError("unmerged, extended or invalid entry")
            result[path] = mode, oid.hex(), bool(flags & 0x8000)
            offset += (62 + len(name) + 8) & ~7
            if offset > end or any(raw[stop:offset]):
                raise ValueError("invalid padding")
        while offset < end:
            signature, length = struct.unpack_from(">4sI", raw[:end], offset)
            offset += 8 + length
            if signature != b"TREE" or offset > end:
                raise ValueError("unsupported index extension")
        return result
    except (ValueError, struct.error) as exc:
        raise _conflict("Unsupported or invalid Git index feature") from exc


def _git_mode(mode):
    return 0o100755 if mode & 0o100 else 0o100644


def _index_delta(before, final, authored):
    unrelated, projected = ({path: entry for path, entry in entries.items() if not _authored_path(path)} for entries in (before, final))
    if unrelated != projected:
        raise _conflict("Unrelated staged entries or flags changed")
    if {path: entry for path, entry in final.items() if path not in projected} != {
            path: (_git_mode(mode), object_id(body), False) for path, (body, mode) in authored.items()}:
        raise _conflict("Prepared authored index does not match final files")


def is_publication(value):
    """Whether this is the record of an index replacement, apart from the values of its numbers."""
    return (isinstance(value, dict) and set(value) == {"original", "replacement"} and all(isinstance(row, dict) for row in value.values())
            and set(value["original"]) == {*_OWNED, "ctime_ns"} and set(value["replacement"]) == {*_OWNED, "sha256"})


def has_counts(publication):
    return all(map(is_count, (*publication["original"].values(), *_owned(publication["replacement"]).values())))


def _owned(identity):
    return {key: identity[key] for key in _OWNED}


def _message(plan):
    return f"Agentic layout migration\n\nAgentic-layout-plan: {plan['plan_digest']}\n"


def _read_journal(path):
    raw = read_private_file(path, max_bytes=_LIMIT)
    try:
        value = parse_sealed(raw)
        phase = _PHASES.index(value["phase"])
        if (set(value) != _KEYS | ({"index_publication"} if phase >= 4 else set()) or value["schema_version"] != 1
                or value["identity"] != _IDENTITY or not is_count(value["timestamp"]) or not is_hex(value["plan_digest"])
                or value["message"] != _message(value) or not is_hex(value["parent"], 40)):
            raise ValueError("invalid journal")
        made = [value[key] for key in ("tree", "commit", "final_index")]
        if phase == 0:
            if made != [None] * 3:
                raise ValueError("invalid preparing state")
            return value
        if not is_hex(made[0], 40) or not is_hex(made[1], 40) or set(made[2]) != {"sha256", "content_base64"}:
            raise ValueError("invalid object identity")
        index = body_of(made[2])
        if digest(index) != made[2]["sha256"]:
            raise ValueError("invalid index digest")
        _index_entries(index)
        if phase >= 4:
            publication = value["index_publication"]
            if not is_publication(publication) or not has_counts(publication):
                raise ValueError("invalid index publication")
            original, replacement = publication["original"], publication["replacement"]
            if (original["mode"] > 0o777 or replacement["mode"] != original["mode"] or max(original["size"], len(index)) > _INDEX_BYTES
                    or (replacement["size"], replacement["sha256"]) != (len(index), digest(index))):
                raise ValueError("invalid index identity")
        return value
    except (ValueError, TypeError, KeyError) as exc:
        raise _conflict("Invalid Git layout preparation journal") from exc


def _runner(root, home):
    return GitRunner(native_paths.executable("git"), root, home)


def _probe(git, arguments):
    return git.run(arguments, check=False, env=_PLAIN, timeout=30)


def _reject_filters(git):
    """Must come before any command that could run a configured filter, such as ``status``."""
    result = _probe(git, _FILTERS)
    if result.returncode not in (0, 1) or result.stdout:
        raise _conflict("Configured Git filter drivers are unsupported during preparation")


def _run(git, args, *, index=None, data=None, env=None):
    settings = {**_PLAIN, **({} if index is None else {"GIT_INDEX_FILE": str(index)}), **(env or {})}
    output = git.run(["-c", "core.splitIndex=false", "-c", "index.sparse=false", *args], input=data, env=settings, timeout=30).stdout
    if len(output) > _LIMIT:
        raise _conflict("Git output exceeds preparation bound")
    return output


def _text(git, *args, **options):
    return _run(git, list(args), **options).strip().decode("ascii")


def parse_records(raw):
    """``(path, header fields)`` of each record of a NUL-separated listing."""
    for record in filter(None, raw.split(b"\0")):
        header, path = record.split(b"\t", 1)
        yield path.decode("utf-8"), header.split(b" ")


def tree_records(git, revision, *options):
    """``(path, (mode, object id, kind))`` of each entry of the whole tree."""
    for path, (mode, kind, oid) in parse_records(_run(git, ["ls-tree", "-r", *options, "-z", "--full-tree", revision])):
        yield path, (int(mode, 8), oid.decode("ascii"), kind)


def stage(git, index, removed, written, refusal="Git blob identity mismatch"):
    """Take ``removed`` paths out of the index file, then add ``written``, ``{path: (bytes, mode)}``."""
    lines = [b"0 " + b"0" * 40 + b"\t" + path.encode() + b"\0" for path in sorted(removed)]
    for path, (body, mode) in sorted(written.items()):
        oid = _text(git, "hash-object", "-w", "--stdin", data=body)
        if oid != object_id(body):
            raise _conflict(refusal)
        lines.append(f"{_git_mode(mode):o} {oid}\t{path}\0".encode())
    if lines:
        _run(git, ["update-index", "-z", "--index-info"], index=index, data=b"".join(lines))


def commit_body(tree, parent, fixed):
    """The commit object; ``fixed`` holds identity, timestamp and message."""
    who = f"{fixed['identity']['name']} <{fixed['identity']['email']}> {fixed['timestamp']} +0000"
    return f"tree {tree}\nparent {parent}\nauthor {who}\ncommitter {who}\n\n{fixed['message']}".encode()


def commit_tree(git, tree, parent, fixed):
    env = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER") for key, value in (
        ("NAME", fixed["identity"]["name"]), ("EMAIL", fixed["identity"]["email"]), ("DATE", f"@{fixed['timestamp']} +0000"))}
    return _text(git, "commit-tree", tree, "-p", parent, data=fixed["message"].encode(), env=env)


def _replace_entries(git, index, original, authored):
    """Make ``authored`` the only authored entries of the index file, whose present paths are ``original``."""
    stage(git, index, filter(_authored_path, original), authored)


def _unrelated_index_view(git, index):
    return {path: header for path, header in parse_records(_run(git, ["ls-files", "--stage", "-v", "-z"], index=index))
            if not _authored_path(path)}


def _make_candidates(git, directory, intent, journal, authored):
    """``(tree, commit, final index bytes)``, made beside the live repository state."""
    raw = body_of(intent["index"])
    original = _index_entries(raw)
    with private_files.temporary_folder(folder=directory, prefix=".git-layout-") as temporary:
        tree_index, live_index = Path(temporary) / "tree-index", Path(temporary) / "live-index"
        _run(git, ["read-tree", journal["parent"]], index=tree_index)
        _replace_entries(git, tree_index, _index_entries(tree_index.read_bytes()), authored)
        tree = _text(git, "write-tree", index=tree_index)
        live_index.write_bytes(raw)
        view = _unrelated_index_view(git, live_index)
        _replace_entries(git, live_index, original, authored)
        if _unrelated_index_view(git, live_index) != view:
            raise _conflict("Unrelated Git index view changed")
        final = live_index.read_bytes()
        _index_delta(original, _index_entries(final), authored)
        commit = commit_tree(git, tree, journal["parent"], journal)
        if not is_hex(tree, 40) or not is_hex(commit, 40):
            raise _conflict("Invalid candidate Git object identity")
        return tree, commit, final


def _verify_candidate(git, journal, intent, authored):
    """The commit replaces exactly the authored entries of its parent, and the final index those of the original index."""
    tree, parent = journal["tree"], journal["parent"]
    if _run(git, ["cat-file", "commit", journal["commit"]]) != commit_body(tree, parent, journal):
        raise _conflict("Candidate commit changed")
    expected = {path: entry for path, entry in tree_records(git, parent) if not _authored_path(path)}
    expected.update({path: (_git_mode(mode), object_id(body), b"blob") for path, (body, mode) in authored.items()})
    if dict(tree_records(git, tree)) != expected:
        raise _conflict("Candidate tree differs from expected content")
    # An index has no empty trees, so read-tree could have dropped one.
    before, after = ({path: entry for path, entry in tree_records(git, revision, "-t") if entry[2] == b"tree" and not _authored_path(path)}
                     for revision in (parent, tree))
    if before != after:
        raise _conflict("Candidate would change unrelated tree objects")
    _index_delta(_index_entries(body_of(intent["index"])), _index_entries(body_of(journal["final_index"])), authored)


def _fixed(plan, intent, relocation):
    return {"schema_version": 1, "plan_digest": plan["plan_digest"], "intent_sha256": intent["receipt_sha256"],
            "relocation_sha256": relocation["receipt_sha256"], "attribution": intent["attribution"], "root": relocation["root"],
            "gitdir": relocation["gitdir"], "head_identity": relocation["head_identity"], "parent": intent["head"],
            "original_index_sha256": intent["index"]["sha256"], "identity": _IDENTITY, "message": _message(plan)}


def matches(journal, plan, intent, relocation):
    return all(journal[key] == value for key, value in _fixed(plan, intent, relocation).items())


@contextmanager
def _relocated(paths, plan, attribution, message, *others):
    """The stage's evidence after a completed relocation, with the open root, under the exclusive lock."""
    with files.prepared(paths, plan, attribution) as (intent, directory):
        path = files.journal_path(directory, plan, "relocation", message, *others)
        relocation, originals, targets = files.completed(path, plan, intent)
        rootfd = files._open_root(paths.agentic_root)
        try:
            yield SimpleNamespace(
                paths=paths, plan=plan, intent=intent, directory=directory, relocation=relocation, relocation_path=path, rootfd=rootfd,
                tree=(paths, rootfd, relocation, originals, targets), git=_runner(paths.agentic_root, directory))
        finally:
            rootfd.close()


def _write_checked(path, journal, message):
    files._journal_write(path, journal)
    if _read_journal(path) != journal:
        raise _conflict(message)


def prepare(paths, plan, *, attribution):
    """Make the unreferenced candidate commit and final index and record them; nothing is published."""
    with _relocated(paths, plan, attribution, "Another or unknown relocation journal exists") as held:
        git, intent, relocation = held.git, held.intent, held.relocation

        def facts():
            _reject_filters(git)
            if incomplete_intents(paths) != [intent] or files._journal_read(held.relocation_path) != relocation:
                raise _conflict("Prepared intent or relocation receipt changed")
            files._facts(paths, plan, relocation, held.rootfd)
            return files.published_tree(*held.tree)

        authored = facts()
        _index_entries(body_of(intent["index"]))
        path = files.journal_path(held.directory, plan, _KIND, "Another or unknown Git layout journal exists")
        if os.path.lexists(path):
            journal = _read_journal(path)
            if not matches(journal, plan, intent, relocation):
                raise _conflict("Git preparation journal does not match intent")
        else:
            journal = {**_fixed(plan, intent, relocation), "phase": "preparing", "timestamp": int(time.time()), "tree": None,
                       "commit": None, "final_index": None}
            files._journal_write(path, journal)
        if journal["phase"] not in ("preparing", "prepared"):
            raise _conflict("Git reference publication already started")
        worked, before = journal["phase"] == "preparing", dict(journal)
        if worked:
            tree, commit, index = _make_candidates(git, held.directory, intent, journal, authored)
            journal.update(phase="prepared", tree=tree, commit=commit, final_index=item_of(index))
        _verify_candidate(git, journal, intent, authored)
        facts()
        if worked:
            if _read_journal(path) != before:
                raise _conflict("Git preparation journal changed")
            _write_checked(path, journal, "Git preparation receipt changed")
        return {"phase": "prepared", "plan_digest": plan["plan_digest"], "parent": journal["parent"], "commit": journal["commit"],
                "tree": journal["tree"], "index_sha256": journal["final_index"]["sha256"], "worked": worked}


def _destination(git, journal):
    """The branch that the recorded HEAD names, or ``HEAD`` when it is detached."""
    try:
        raw = decoded(journal["head_identity"])
        if raw == f"{journal['parent']}\n".encode("ascii"):
            return "HEAD"
        if not raw.startswith(b"ref: refs/heads/") or not raw.endswith(b"\n") or raw.count(b"\n") != 1:
            raise ValueError("unsupported HEAD")
        ref = os.fsdecode(raw[5:-1])
        if _probe(git, ["check-ref-format", ref]).returncode:
            raise ValueError("invalid branch")
        return ref
    except ValueError as exc:
        raise _conflict("Unsupported recorded Git HEAD destination") from exc


def _head_state(git, rootfd, journal, destination):
    """``original`` or ``candidate``: the commit that HEAD, still in its recorded form, now resolves to."""
    gitdir, encoded_head = files._head_identity(rootfd)
    if not file_identity.matches(journal["gitdir"], gitdir, private_files.stat_folder(rootfd).st_dev):
        raise _conflict("Git directory identity changed")
    states = {journal["parent"]: "original", journal["commit"]: "candidate"}
    if destination == "HEAD":
        head = decoded(encoded_head)
        if head not in [f"{oid}\n".encode() for oid in states]:
            raise _conflict("Detached HEAD changed")
    else:
        if encoded_head != journal["head_identity"]:
            raise _conflict("Git HEAD destination changed")
        resolved = _probe(git, ["symbolic-ref", "--no-recurse", "HEAD"])
        nested = _probe(git, ["symbolic-ref", "-q", "--no-recurse", destination])
        if resolved.returncode or resolved.stdout != os.fsencode(destination) + b"\n" or nested.returncode != 1:
            raise _conflict("Git branch destination is not direct")
    oid = _text(git, "rev-parse", "--verify", "--end-of-options", destination)
    if oid != _text(git, "rev-parse", "--verify", "HEAD") or oid not in states:
        raise _conflict("Git reference changed")
    if destination == "HEAD" and head != f"{oid}\n".encode():
        raise _conflict("Detached HEAD identity changed")
    return "original" if oid == journal["parent"] else "candidate"


def _check_operation_locks(root, destination, *, transaction=False, owned_index=None):
    """Refuse every unfinished Git operation.

    ``transaction`` requires exactly the locks of this update's reference transaction, ``owned_index`` allows the
    index.lock with that identity."""
    gitdir, seen = Path(root) / ".git", set()
    allowed = {"HEAD.lock", *(() if destination == "HEAD" else (destination + ".lock",))} if transaction else set()

    def found(name, info):
        if name not in allowed or not stat.S_ISREG(info.st_mode):
            raise _conflict("Unfinished Git operation: .git/" + name)
        seen.add(name)

    def inaccessible(_error):
        raise _conflict("Cannot inspect Git refs")

    for name in GIT_OPERATIONS:
        if os.path.lexists(gitdir / name):
            info = private_files.stat_folder(gitdir / name)
            if not (name == "index.lock" and owned_index is not None and stat.S_ISREG(info.st_mode)
                    and file_identity.matches(owned_index, _stable_index_identity(info), private_files.stat_folder(gitdir).st_dev)):
                found(name, info)
    refs = gitdir / "refs"
    if refs.is_symlink():
        raise _conflict("Unsafe Git refs directory")
    for parent, folders, names in os.walk(refs, onerror=inaccessible):
        if any((Path(parent) / name).is_symlink() for name in folders):
            raise _conflict("Unsafe Git refs directory")
        for path in (Path(parent) / name for name in names):
            info = private_files.stat_folder(path)
            if not stat.S_ISREG(info.st_mode):
                raise _conflict("Unsafe Git ref")
            if path.name.endswith(".lock"):
                found(str(path.relative_to(gitdir)), info)
    if seen != allowed:
        raise _conflict("Expected native Git transaction locks are missing")


_TRANSACTION_ERRORS = {"timeout": "Git reference transaction timed out", "bound": "Git reference transaction output exceeds bound",
             "ended": "Git reference transaction ended before acknowledgement",
             "acknowledgement": "Unexpected Git reference transaction acknowledgement",
             "dirty": "Git reference transaction did not finish cleanly"}


def _transaction(git, parent, candidate, guard, *, timeout=30):
    """Move HEAD's reference in one Git transaction; ``guard`` runs while Git holds its locks, which are never removed here."""
    deadline, committing = time.monotonic() + timeout, False
    exchange = processes.converse(
        [git.executable, "-C", git.root, *_GIT_OPTIONS, "-c", "core.splitIndex=false", "-c", "index.sparse=false", "update-ref", "--stdin"],
        env=git.env(_PLAIN), timeout=timeout)
    try:
        exchange.send(f"start\nupdate HEAD {candidate} {parent}\nprepare\n".encode())
        for answer in (b"start: ok", b"prepare: ok"):
            exchange.expect(answer)
        guard()
        if time.monotonic() >= deadline:
            raise _conflict("Git reference transaction timed out before commit")
        exchange.send(b"commit\n")
        committing = True
        exchange.expect(b"commit: ok")
        exchange.finish()
    except BaseException as exc:
        if not committing:
            exchange.abort(b"abort\n")
        if isinstance(exc, PipeExchange):
            raise _conflict(_TRANSACTION_ERRORS[exc.reason]) from None
        raise
    finally:
        exchange.close()


@contextmanager
def _publishing(paths, plan, attribution, phases, message):
    """``_relocated`` with the Git journal, which must be in one of ``phases``, and its destination."""
    with _relocated(paths, plan, attribution, _FOREIGN, _KIND) as held:
        held.path = held.directory / f"{_KIND}-{plan['plan_digest']}.json"
        held.journal = _read_journal(held.path)
        if held.journal["phase"] not in phases or not matches(held.journal, plan, held.intent, held.relocation):
            raise _conflict(message)
        held.destination = _destination(held.git, held.journal)
        yield held


def _check_receipts(held):
    if (incomplete_intents(held.paths) != [held.intent] or files._journal_read(held.relocation_path) != held.relocation
            or _read_journal(held.path) != held.journal):
        raise _conflict("Private layout receipts changed")


def _published(held, phase, **details):
    journal = held.journal
    return {"phase": phase, "plan_digest": held.plan["plan_digest"], "destination": held.destination, "parent": journal["parent"],
            "commit": journal["commit"], "tree": journal["tree"], "original_index_sha256": journal["original_index_sha256"],
            "final_index_sha256": journal["final_index"]["sha256"], "runtime_binding_activated": False, **details}


def publish_ref(paths, plan, *, attribution):
    """Move the reference to the candidate; the live index stays the original."""
    with _publishing(paths, plan, attribution, ("prepared", "ref_publishing", "ref_published"),
                     "Matching prepared Git journal required") as held:
        git, journal, intent = held.git, held.journal, held.intent

        def facts(*, transaction=False):
            _reject_filters(git)
            _check_operation_locks(paths.agentic_root, held.destination, transaction=transaction)
            _check_receipts(held)
            files._environment_facts(paths, plan, held.relocation, held.rootfd)
            if files._read_index(paths.agentic_root, intent["index"]["sha256"]) != body_of(intent["index"]):
                raise _conflict("Original Git index changed")
            state = _head_state(git, held.rootfd, journal, held.destination)
            return state, files.published_tree(*held.tree)

        def guard():
            if facts(transaction=True)[0] != "original":
                raise _conflict("Git reference changed before commit")

        def record(phase):
            journal["phase"] = phase
            _write_checked(held.path, journal, "Git publication receipt changed")

        state, authored = facts()
        _verify_candidate(git, journal, intent, authored)
        if (journal["phase"], state) in (("prepared", "candidate"), ("ref_published", "original")):
            raise _conflict("Git reference does not match publication phase")
        worked = journal["phase"] != "ref_published"
        if journal["phase"] == "prepared":
            record("ref_publishing")
        if worked:
            if state == "original":
                _transaction(git, journal["parent"], journal["commit"], guard)
            state, authored = facts()
            if state != "candidate":
                raise _conflict("Candidate reference was not published")
            _verify_candidate(git, journal, intent, authored)
            record("ref_published")
        if facts()[0] != "candidate":
            raise _conflict("Published Git reference changed")
        return _published(held, "ref_published", active_index="original", worked=worked)


def _stable_index_identity(info):
    """The identity that a rename keeps; it changes ``ctime_ns``."""
    return {**files._identity(info), "size": info.st_size, "mtime_ns": info.st_mtime_ns}


def _original_index_identity(info):
    return {**_stable_index_identity(info), "ctime_ns": info.st_ctime_ns}


def _read_index_at(gitfd, name):
    """``(open descriptor, identity, bytes)``."""
    descriptor, info, raw = read_held(gitfd, name, "Unsafe or oversized Git index file", "Git index exceeds capture bound",
                                      "Git index changed during inspection", limit=_INDEX_BYTES, mode=0o777)
    return descriptor, _original_index_identity(info), raw


def _verify_open_index(gitfd, name, held, expected, identity):
    """The held file is still the one at ``name``, with the ``expected`` bytes and the recorded ``identity``."""
    descriptor, named, raw = _read_index_at(gitfd, name)
    os.close(descriptor)
    volume, current = private_files.stat_folder(gitfd).st_dev, _original_index_identity(os.fstat(held))
    if raw != expected or not all(file_identity.matches(identity, {key: found[key] for key in identity}, volume) for found in (current, named)):
        raise _conflict("Git index identity or contents changed: " + name)


def _index_state(gitfd, journal, original, final):
    """``(state, identity of the index, descriptor of the owned lock or None)``; the caller closes the descriptor.

    ``original`` and ``final`` name the index that is live, ``locked`` the original with the recorded index.lock."""
    descriptor, identity, raw = _read_index_at(gitfd, "index")
    os.close(descriptor)
    try:
        lock, lock_identity, lock_raw = _read_index_at(gitfd, "index.lock")
    except FileNotFoundError:
        lock = None
    try:
        if journal["phase"] == "ref_published":
            if raw != original or lock is not None:
                raise _conflict("Original index or index lock changed")
            return "original", identity, None
        publication, volume = journal["index_publication"], private_files.stat_folder(gitfd).st_dev
        owned, sha = _owned(publication["replacement"]), publication["replacement"]["sha256"]
        if raw == original and file_identity.matches(publication["original"], identity, volume):
            if lock is None:
                return "original", identity, None
            if lock_raw != final or digest(lock_raw) != sha or not file_identity.matches(owned, _owned(lock_identity), volume):
                raise _conflict("Index lock is not the recorded owned candidate")
            held, lock = lock, None
            return "locked", identity, held
        if lock is None and raw == final and digest(raw) == sha and file_identity.matches(owned, _owned(identity), volume):
            return "final", identity, None
        raise _conflict("Unexpected index or index-lock state")
    finally:
        if lock is not None:
            os.close(lock)


def _link_index(gitfd, pending):
    posix_files.publish(pending, gitfd, "index.lock")


def _replace_index(gitfd):
    private_files.rename_entry(gitfd, "index.lock", "index")


def _lock_index(gitfd, path, journal, identity, final, check):
    """Record the finished replacement, then publish it as index.lock; gives its descriptor."""
    pending, held = posix_files.anonymous_file(gitfd, read=True), None
    try:
        files.write_all(pending.fd, final)
        private_files.set_private(pending.fd, mode=identity["mode"])
        private_files.sync_folder(pending.fd)
        replacement = {**_stable_index_identity(os.fstat(pending.fd)), "sha256": digest(final)}
        original = identity if journal["phase"] == "ref_published" else journal["index_publication"]["original"]
        journal.update(phase="index_publishing", index_publication={"original": original, "replacement": replacement})
        files._journal_write(path, journal)
        check(None, expected="original")
        _link_index(gitfd, pending)
        private_files.sync_folder(gitfd)
        held = pending.fd
        return held
    finally:
        if held is None:
            posix_files.discard(pending)


def _swap_index(gitfd, journal, held, original, final):
    recorded = journal["index_publication"]
    owned, volume = _owned(recorded["replacement"]), private_files.stat_folder(gitfd).st_dev
    live, identity, raw = _read_index_at(gitfd, "index")
    try:
        if raw != original or not file_identity.matches(recorded["original"], identity, volume):
            raise _conflict("Original index changed before replacement")
        _verify_open_index(gitfd, "index.lock", held, final, owned)
        _verify_open_index(gitfd, "index", live, original, recorded["original"])
        _verify_open_index(gitfd, "index.lock", held, final, owned)
        _replace_index(gitfd)
    finally:
        os.close(live)


def _check_phase(journal, state):
    if journal["phase"] == "git_published" and state != "final":
        raise _conflict("Completed Git index publication changed")
    if journal["phase"] == "ref_published" and state != "original":
        raise _conflict("Original Git index required")


def _index_effect(gitfd, path, journal, original, final, check):
    """Replace the live index by ``final`` from any recorded state; False when that was already complete.

    ``check(descriptor of the held lock or None, expected=state)`` verifies everything around the index."""
    state, identity, held = _index_state(gitfd, journal, original, final)
    try:
        _check_phase(journal, state)
        if journal["phase"] == "git_published":
            check(None, expected="final")
            return False
        if state != "locked":
            check(None, expected=state)
        if state == "original":
            held = _lock_index(gitfd, path, journal, identity, final, check)
        private_files.sync_folder(gitfd)
        if state != "final":
            check(held, expected="locked")
            _swap_index(gitfd, journal, held, original, final)
            private_files.sync_folder(gitfd)
            check(None, expected="final")
        journal["phase"] = "git_published"
        files._journal_write(path, journal)
        check(None, expected="final")
        return True
    finally:
        if held is not None:
            os.close(held)


def publish_index(paths, plan, *, attribution):
    """Replace the live index by the recorded one after the reference moved."""
    with _publishing(paths, plan, attribution, _PHASES[3:], "Matching published Git reference required") as held:
        git, journal, intent, rootfd = held.git, held.journal, held.intent, held.rootfd
        original, final = body_of(intent["index"]), body_of(journal["final_index"])
        if "index_publication" in journal and journal["index_publication"]["original"]["size"] != len(original):
            raise _conflict("Recorded original index size changed")
        gitfd = private_files.open_child_folder(rootfd, ".git")

        def check(lock, *, expected):
            _reject_filters(git)
            state, _, inspected = _index_state(gitfd, journal, original, final)
            try:
                if state != expected or (lock is None) != (inspected is None):
                    raise _conflict("Git index publication state changed")
                owned = None
                if lock is not None:
                    owned = _owned(journal["index_publication"]["replacement"])
                    _verify_open_index(gitfd, "index.lock", lock, final, owned)
                _check_operation_locks(paths.agentic_root, held.destination, owned_index=owned)
                _check_receipts(held)
                identity = files._identity(private_files.stat_folder(gitfd))
                if not file_identity.matches(held.relocation["gitdir"], identity, private_files.stat_folder(rootfd).st_dev):
                    raise _conflict("Git directory identity changed")
                files._environment_facts(paths, plan, held.relocation, rootfd)
                if _head_state(git, rootfd, journal, held.destination) != "candidate":
                    raise _conflict("Published Git reference changed")
                return files.published_tree(*held.tree)
            finally:
                if inspected is not None:
                    os.close(inspected)

        try:
            state, _, lock = _index_state(gitfd, journal, original, final)
            try:
                _check_phase(journal, state)
                _verify_candidate(git, journal, intent, check(lock, expected=state))
            finally:
                if lock is not None:
                    os.close(lock)
            worked = _index_effect(gitfd, held.path, journal, original, final, check)
        finally:
            gitfd.close()
        return _published(held, "git_published", index_publication=journal["index_publication"], active_index="final", worked=worked)


def publish(paths, plan, *, attribution):
    """Prepare and publish the layout commit, or continue where that stopped."""
    with _relocated(paths, plan, attribution, _FOREIGN, _KIND) as held:
        path, phase = held.directory / f"{_KIND}-{plan['plan_digest']}.json", "preparing"
        if os.path.lexists(path):
            journal, fixed = _read_journal(path), _fixed(plan, held.intent, held.relocation)
            if any(journal[key] != fixed[key] for key in ("plan_digest", "intent_sha256", "relocation_sha256", "attribution")):
                raise _conflict("Matching Git preparation journal required")
            phase = journal["phase"]
    results = []
    if phase == "preparing":
        results.append(prepare(paths, plan, attribution=attribution))
    if phase in _PHASES[:3]:
        results.append(publish_ref(paths, plan, attribution=attribution))
    results.append(publish_index(paths, plan, attribution=attribution))
    return {**results[-1], "worked": any(result["worked"] for result in results)}
