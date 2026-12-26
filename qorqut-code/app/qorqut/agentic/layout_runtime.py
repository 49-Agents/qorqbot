from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3
import stat

from qorqut import file_identity
from qorqut.posix_files import immutable_database_uri
from qorqut.private_files import read_private_file, require_private_directory
from qorqut_agentic.changes import Changes, event_dict, normalize_attribution
from qorqut_agentic.core import LayerContext
from qorqut_agentic.store import Store, _verify_layout
from qorqut_agentic.util import new_id
from qorqut_system import private_files

from . import layout_binding, layout_files as files, layout_git as git
from .layout_inspection import inspect_runtime, unfinished_work
from .layout_intent import _conflict, body_of, incomplete_intents, parse_sealed, retained_intents, sealed_plan, stamp
from .managed_runtime_evidence import feed, is_content_table, quoted
from .support import canonical, digest, is_hex, sealed, without
from .upgrade import history_directory, read_binding_bytes

_LIMIT = 1024 * 1024
_INPUTS = {"plan_digest", "intent_sha256", "relocation_sha256", "git_receipt_sha256", "candidate_binding_sha256", "source_state",
           "attribution", "timestamp", "change_id"}
_RECEIPT = {"format_version", "input_sha256", "schema_from", "schema_to", "candidate_commit", "change_id", "sequence", "counts",
            "inventory_sha256", "logical_sha256", "receipt_sha256"}


def read_step(path, phases, message):
    """A small journal of two phases, of which only the second has a result."""
    raw = read_private_file(path, max_bytes=_LIMIT)
    try:
        value = parse_sealed(raw)
        if (set(value) != {"schema_version", "phase", "inputs", "result", "receipt_sha256"} or type(value["schema_version"]) is not int
                or value["schema_version"] != 1 or value["phase"] not in phases
                or (value["phase"] == phases[0]) != (value["result"] is None)):
            raise ValueError("invalid journal")
        return value
    except (ValueError, TypeError, KeyError) as exc:
        raise _conflict(message) from exc


def _read(path):
    return read_step(path, ("prepared", "runtime_published"), "Invalid runtime layout journal")


def _write(path, value):
    if len(canonical(value)) > _LIMIT - 256:
        raise _conflict("Runtime layout journal exceeds bound")
    files._journal_write(path, value)


def _digest_database(conn, excluded_key):
    """The digest of the schema and every row in rowid order, without the row ``excluded_key`` of ``meta``."""
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 * 1024 * 1024)
    hasher = hashlib.sha256()
    schema = list(conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))
    for row in schema:
        feed(hasher, "schema", *row)
    for kind, name, *_ in schema:
        if kind == "table" and is_content_table(name):
            feed(hasher, "table", name)
            condition, values = (" WHERE key != ?", (excluded_key,)) if name == "meta" else ("", ())
            for row in conn.execute(f"SELECT rowid,* FROM {quoted(name)}{condition} ORDER BY rowid", values):
                feed(hasher, "row", *row)
    return hasher.hexdigest()


def _evidence(paths, plan, attribution, *, binding, current=True, retained=False):
    """``(folder, journal path, intent, relocation, Git journal, candidate record, its digest, authored files)``.

    ``binding`` also requires the prior binding to be active, ``retained`` accepts a completed intent; without
    ``current`` only the receipts are read and the authored files are None."""
    normalize_attribution(attribution, trust="host_installer")
    if not sealed_plan(plan):
        raise _conflict("Invalid layout plan")
    files._safe_ancestors(paths.agentic_root)
    files._safe_ancestors(paths.agentic_runtime)
    directory = require_private_directory(history_directory(paths))
    intents = [item for item in retained_intents(paths) if item["plan"] == plan] if retained else incomplete_intents(paths)
    if len(intents) != 1 or (intents[0]["plan"], intents[0]["attribution"]) != (plan, attribution):
        raise _conflict("Matching intent and attribution required")
    intent = intents[0]
    path = files.journal_path(directory, plan, "runtime-layout", "Unknown layout receipt", "relocation", "git-layout")
    relocation, originals, targets = files.completed(directory / f"relocation-{plan['plan_digest']}.json", plan, intent)
    journal = git._read_journal(directory / f"git-layout-{plan['plan_digest']}.json")
    if journal["phase"] != "git_published" or not git.matches(journal, plan, intent, relocation):
        raise _conflict("Matching completed Git publication required")
    candidate, _, sha = layout_binding.build_candidate(paths, plan)
    authored = None
    if current:
        if binding and digest(read_binding_bytes(paths)) != plan["binding"]["record_sha256"]:
            raise _conflict("Original active binding changed")
        files.check_state_folder(paths, plan)
        if not file_identity.records_match(files.without_mode(relocation["root"]), plan["identity"]["root"]):
            raise _conflict("Prepared root identity changed")
        authored = _published_tree(paths, directory, intent, relocation, journal, originals, targets)
    return directory, path, intent, relocation, journal, candidate, sha, authored


def _published_tree(paths, directory, intent, relocation, journal, originals, targets):
    """The authored files after a check that the reference, the index and the files are still the published ones."""
    root = paths.agentic_root
    rootfd = files._open_root(root)
    try:
        if not files._root_matches(rootfd, root, relocation["root"]):
            raise _conflict("Authored root changed")
        runner = git._runner(root, directory)
        destination = git._destination(runner, journal)
        git._reject_filters(runner)
        git._check_operation_locks(root, destination)
        if git._head_state(runner, rootfd, journal, destination) != "candidate":
            raise _conflict("Published ref changed")
        gitfd = private_files.open_child_folder(rootfd, ".git")
        try:
            identity = files._identity(private_files.stat_folder(gitfd))
            if not file_identity.matches(relocation["gitdir"], identity, private_files.stat_folder(rootfd).st_dev):
                raise _conflict("Git directory changed")
            state, _, held = git._index_state(gitfd, journal, body_of(intent["index"]), body_of(journal["final_index"]))
            if held is not None:
                os.close(held)
            if state != "final":
                raise _conflict("Published index changed")
        finally:
            gitfd.close()
        authored = files.published_tree(paths, rootfd, relocation, originals, targets)
        git._verify_candidate(runner, journal, intent, authored)
        return authored
    finally:
        rootfd.close()


def _fixed(plan, attribution, intent, relocation, journal, candidate_digest, timestamp, change_id):
    return {"plan_digest": plan["plan_digest"], "intent_sha256": intent["receipt_sha256"], "relocation_sha256": relocation["receipt_sha256"],
            "git_receipt_sha256": journal["receipt_sha256"], "candidate_binding_sha256": candidate_digest, "source_state": plan["state"],
            "attribution": attribution, "timestamp": timestamp, "change_id": change_id}


def _validate_private(journal, plan, attribution, intent, relocation, git_journal, candidate_digest):
    inputs = journal["inputs"]
    if (not isinstance(inputs, dict) or set(inputs) != _INPUTS or not isinstance(inputs["timestamp"], str) or not inputs["timestamp"]
            or not isinstance(inputs["change_id"], str) or not inputs["change_id"].startswith("chg_") or not is_hex(inputs["change_id"][4:], 32)
            or inputs != _fixed(plan, attribution, intent, relocation, git_journal, candidate_digest, inputs["timestamp"],
                                inputs["change_id"])):
        raise _conflict("Runtime preparation inputs changed")


def _key(plan):
    return "layout_upgrade:" + plan["plan_digest"]


def _receipt(conn, inputs, plan, git_journal):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_key(plan),)).fetchone()
    if row is None:
        return None
    try:
        raw = row[0]
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > _LIMIT:
            raise ValueError("oversized runtime receipt")
        value = parse_sealed(raw.encode("utf-8") + b"\n")
        fixed = {"format_version": 1, "input_sha256": digest(inputs), "schema_from": plan["state"]["schema_version"], "schema_to": "3",
                 "candidate_commit": git_journal["commit"]}
        if (set(value) != _RECEIPT or any(value[key] != wanted for key, wanted in fixed.items())
                or value["change_id"] not in (None, inputs["change_id"]) or (value["change_id"] is None) != (value["sequence"] is None)):
            raise ValueError("invalid receipt")
        return value
    except (ValueError, TypeError, KeyError) as exc:
        raise _conflict("Conflicting runtime database receipt") from exc


def _check_identity(conn, plan):
    meta = dict(map(tuple, conn.execute("SELECT key,value FROM meta")))
    if (meta.get("schema_version"), meta.get("root_path"), meta.get("instance_id")) != (
            "3", plan["binding"]["root"], plan["binding"]["instance_id"]):
        raise _conflict("Runtime identity changed")
    _verify_layout(conn, "3")


def _inventory(conn, authored, message):
    """Every inventory row; the authored ones must describe exactly the authored files."""
    rows = [tuple(row) for row in conn.execute("SELECT path,sha256,size FROM inventory ORDER BY path")]
    if [row for row in rows if git._authored_path(row[0])] != sorted((path, digest(body), len(body)) for path, (body, _) in authored.items()):
        raise _conflict(message)
    return rows


def _verify_database(conn, receipt, plan, authored, inputs):
    _check_identity(conn, plan)
    if _digest_database(conn, _key(plan)) != receipt["logical_sha256"]:
        raise _conflict("Runtime logical state changed")
    changed = "Runtime inventory changed"
    if digest(_inventory(conn, authored, changed)) != receipt["inventory_sha256"]:
        raise _conflict(changed)
    counts = dict.fromkeys(("created", "modified", "deleted"), 0)
    if receipt["change_id"] is None:
        if receipt["counts"] != counts:
            raise _conflict("Empty runtime event has nonzero counts")
        return
    rows = conn.execute("SELECT * FROM changes WHERE change_id=?", (receipt["change_id"],)).fetchall()
    if len(rows) != 1 or rows[0]["sequence"] != receipt["sequence"]:
        raise _conflict("Runtime event changed")
    event = event_dict(conn, rows[0])
    for row in event["files"]:
        counts[{"create": "created", "edit": "modified", "delete": "deleted"}[row["action"]]] += 1
    if (not event["files"] or event["kind"] != "external_scan" or event["timestamp"] != inputs["timestamp"]
            or event["attribution"] != normalize_attribution(inputs["attribution"], trust="host_installer")
            or event["details"].get("layout_plan_digest") != plan["plan_digest"] or counts != receipt["counts"]
            or any(row["commit"] != receipt["candidate_commit"] for row in event["files"])):
        raise _conflict("Runtime event attribution, counts or linkage changed")


def _result(plan, git_journal, candidate_digest, receipt, worked):
    return {"phase": "runtime_published", "plan_digest": plan["plan_digest"], "commit": git_journal["commit"],
            "candidate_binding_sha256": candidate_digest, "state_receipt": receipt, "original_binding_active": True,
            "runtime_binding_activated": False, "worked": worked}


def layer_context(paths, store):
    """What the change feed needs of a layer that is not open."""
    return LayerContext(root=paths.agentic_root, store=store, git_executable=None, runtimes={}, clock=None,
                        attribution_source="host_installer")


def _reconcile(paths, store, conn, plan, journal, evidence):
    """Migrate the schema, record the layout as one external change linked to its commit, and give the receipt."""
    _, path, intent, _, git_journal, candidate, _, authored = evidence
    inputs = journal["inputs"]
    if journal["phase"] != "prepared":
        raise _conflict("Published private receipt has no database receipt")
    if inspect_runtime(paths.agentic_runtime, paths.agentic_root, plan["binding"]["instance_id"]) != plan["state"]:
        raise _conflict("Original runtime evidence changed")
    meta = dict(map(tuple, conn.execute("SELECT key,value FROM meta")))
    version = meta.get("schema_version")
    if (version not in ("1", "2", "3") or version != plan["state"]["schema_version"] or meta.get("root_path") != str(paths.agentic_root)
            or meta.get("instance_id") != candidate["instance_id"] or not meta.get("initialized_at") or unfinished_work(conn)):
        raise _conflict("Runtime identity, schema or unfinished work changed")
    _verify_layout(conn, version)
    if version != "3":
        store._migrate_to_current(conn, str(paths.agentic_root), inputs["timestamp"])
    changes = Changes(layer_context(paths, store))
    known = {row[0] for row in conn.execute("SELECT path FROM inventory") if git._authored_path(row[0])}
    scan = changes._scan_connection(conn, normalize_attribution(intent["attribution"], trust="host_installer"), paths={*authored, *known},
                                    change_id=inputs["change_id"], created_at=inputs["timestamp"],
                                    details={"layout_plan_digest": plan["plan_digest"]})
    if scan["skipped"]:
        raise _conflict("Unsafe authored content during scan")
    event = scan["change"] or {"change_id": None, "sequence": None, "files": []}
    committed = {row["path"]: row["after_sha256"] for row in event["files"]}
    if scan["change"] and changes._link_commit_connection(conn, git_journal["commit"], committed, change_id=event["change_id"]) != len(committed):
        raise _conflict("Runtime event linkage incomplete")
    inventory = _inventory(conn, authored, "Runtime inventory differs from verified authored tree")
    receipt = sealed({
        "format_version": 1, "input_sha256": digest(inputs), "schema_from": version, "schema_to": "3",
        "candidate_commit": git_journal["commit"], "change_id": event["change_id"], "sequence": event["sequence"],
        "counts": {key: scan[key] for key in ("created", "modified", "deleted")}, "inventory_sha256": digest(inventory),
        "logical_sha256": _digest_database(conn, _key(plan))}, "receipt_sha256")
    if _evidence(paths, plan, intent["attribution"], binding=True)[2:] != evidence[2:] or _read(path) != journal:
        raise _conflict("Layout evidence changed during runtime transaction")
    conn.execute("INSERT INTO meta(key,value) VALUES (?,?)", (_key(plan), canonical(receipt).decode("utf-8")))
    return receipt


def apply(paths, plan, *, attribution):
    """Bring the runtime database to the published layout in one transaction, or confirm the receipt it already has."""
    store = Store(paths.agentic_runtime)
    with store.lock(exclusive=True, timeout=10):
        evidence = _evidence(paths, plan, attribution, binding=True)
        _, path, intent, relocation, git_journal, _, sha, authored = evidence
        if os.path.lexists(path):
            journal = _read(path)
            _validate_private(journal, plan, attribution, intent, relocation, git_journal, sha)
        else:
            now = layer_context(paths, store).now()
            journal = {"schema_version": 1, "phase": "prepared", "result": None,
                       "inputs": _fixed(plan, attribution, intent, relocation, git_journal, sha, now, new_id("chg"))}
            _write(path, journal)
        with store.transaction() as conn:
            receipt = _receipt(conn, journal["inputs"], plan, git_journal)
            if receipt is None:
                receipt = _reconcile(paths, store, conn, plan, journal, evidence)
            else:
                _verify_database(conn, receipt, plan, authored, journal["inputs"])
                if journal["result"] not in (None, receipt):
                    raise _conflict("Private and database receipts differ")
        worked = journal["phase"] != "runtime_published"
        if worked:
            if _read(path) != journal:
                raise _conflict("Runtime preparation journal changed")
            journal.update(phase="runtime_published", result=receipt)
            _write(path, journal)
        return _result(plan, git_journal, sha, receipt, worked)


def _open_chain(path):
    """The open folder and the ``(device, inode)`` of each folder on the way from the anchor."""
    folder, passed = private_files.open_folder(path.anchor, follow_link=True), []
    try:
        for part in path.parts[1:]:
            child = private_files.open_child_folder(folder, part)
            folder.close()
            folder = child
            info = private_files.stat_folder(folder)
            passed.append((info.st_dev, info.st_ino))
        return folder, passed
    except BaseException:
        folder.close()
        raise


@contextmanager
def _offline_reader(store):
    """A connection to the stopped runtime's database that makes no sidecar file and refuses any change meanwhile."""
    path, name = Path(store.state_dir), "state.sqlite3"
    if not path.is_absolute() or ".." in path.parts:
        raise _conflict("Unsafe offline runtime path")
    folder = database = connection = None

    def states():
        found = []
        for entry in (name, name + "-wal", name + "-shm"):
            try:
                info = private_files.stat_entry(folder, entry)
            except FileNotFoundError:
                found.append(None)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise _conflict("Unsafe offline runtime database or sidecar")
            found.append((stamp(info), info.st_size))
        return found

    try:
        folder, passed = _open_chain(path)
        before = states()
        if before[0] is None or before[0][1] > 1024 * 1024 * 1024:
            raise _conflict("Missing or oversized offline runtime database")
        if before[1] is not None and before[1][1]:
            raise _conflict("Nonempty runtime WAL requires offline checkpoint before preparation")
        database = private_files.open_read(folder, name, nonblock=True)
        if stamp(os.fstat(database)) != before[0][0]:
            raise _conflict("Offline runtime database changed before inspection")
        connection = sqlite3.connect(immutable_database_uri(database), uri=True)
        connection.row_factory = sqlite3.Row
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 * 1024 * 1024)
        try:
            yield connection
        finally:
            if stamp(os.fstat(database)) != before[0][0] or states() != before:
                raise _conflict("Offline runtime database or sidecar changed during inspection")
            again, repeated = _open_chain(path)
            again.close()
            if repeated != passed:
                raise _conflict("Offline runtime path changed during inspection")
    except (OSError, sqlite3.Error) as exc:
        raise _conflict(f"Cannot safely inspect offline runtime: {exc}") from exc
    finally:
        if connection is not None:
            connection.close()
        if database is not None:
            os.close(database)
        if folder is not None:
            folder.close()


def _published_receipt(conn, journal, plan, git_journal):
    receipt = _receipt(conn, journal["inputs"], plan, git_journal)
    if receipt is None or journal["phase"] != "runtime_published" or journal["result"] != receipt:
        raise _conflict("Published runtime receipt required")
    return receipt


def _read_verified_receipt(store, plan, attr, intent, relocation, gj, candidate_digest, journal, *, offline_read_only=False):
    _validate_private(journal, plan, attr, intent, relocation, gj, candidate_digest)
    with (_offline_reader(store) if offline_read_only else store.reader()) as conn:
        conn.execute("BEGIN")
        _check_identity(conn, plan)
        return _published_receipt(conn, journal, plan, gj)


def verify_published(paths, plan, *, attribution):
    """Prove without a write that the database still is what ``apply`` left."""
    store = Store(paths.agentic_runtime)
    with store.lock(exclusive=False, timeout=10):
        _, path, intent, relocation, git_journal, _, sha, authored = _evidence(paths, plan, attribution, binding=False)
        journal = _read(path)
        _validate_private(journal, plan, attribution, intent, relocation, git_journal, sha)
        with store.reader() as conn:
            conn.execute("BEGIN")
            receipt = _published_receipt(conn, journal, plan, git_journal)
            _verify_database(conn, receipt, plan, authored, journal["inputs"])
        return without(_result(plan, git_journal, sha, receipt, False), "original_binding_active")
