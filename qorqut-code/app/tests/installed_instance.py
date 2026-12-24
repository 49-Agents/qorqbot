"""A real, small installation for backup tests: the Agentic layer with its binding, and the history store."""
import importlib
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from qorqut.agentic.installation import initialize_installation, prepare_installation
from qorqut.operations_history.composition import history_for
from qorqut.storage import installation_parts, recovery
from qorqut.storage.exports import build_exports
from qorqut_operations.contracts import canonical_bytes
from qorqut_operations.storage.admission import InstallationRecoveryLock, RecoveryAdmission
from qorqut_operations.storage.quiescence import KnownZeroWriters, QuiescenceProof, RecoveryQuiescer

import instance_template

REPOSITORY = Path(__file__).resolve().parents[3]


def export():
    commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"], capture_output=True, text=True,
                            check=True).stdout.strip()
    return instance_template.shared_export(REPOSITORY, commit)


def own_built_ins(add_cleanup):
    """For a test, or a test class, that assembles the built-in extensions of its own export. A process loads each of them from one folder
    only, so what another test file loaded is put aside, and put back by the cleanup."""
    names = {path.name for path in (REPOSITORY / "qorqut-code/extensions").glob("*/code/qorqut_*")}

    def loaded():
        return {name: module for name, module in sys.modules.items() if name.split(".")[0] in names}

    path, modules = list(sys.path), loaded()

    def replace(entries, kept):
        for name in loaded():
            del sys.modules[name]
        sys.modules.update(kept)
        sys.path[:] = entries
        importlib.invalidate_caches()

    add_cleanup(replace, path, modules)
    replace([entry for entry in path if not any((Path(entry) / name).is_dir() for name in names)], {})


def add_installation(paths, database):
    """What ``initialize`` makes beside the database and the Context, at ``paths``."""
    initialize_installation(paths, prepare_installation(str(export()), ()))
    history_for(database, paths).initialize()


def quiesced(database, paths, action):
    """``action(proof)`` under the real barrier of an installation that has no other writers."""
    lock = InstallationRecoveryLock(paths.locks / "recovery")
    host = SimpleNamespace(inventory_and_freeze=lambda timeout: QuiescenceProof("host", "frozen"), thaw=lambda: None)
    quiescer = RecoveryQuiescer(
        database, admission=RecoveryAdmission(installation_lock=lock), installation_lock=lock, host_writers=host,
        background=KnownZeroWriters("jobs"), signoffs=KnownZeroWriters("signoffs"),
        browser_writers=KnownZeroWriters("browser"))
    with quiescer.quiesce() as proof:
        return action(proof)


def write_format_2(store, generation, barrier):
    """A format 2 generation as ``BackupStore.create`` wrote it before format 3: only its components, and in
    ``generation.json`` only the fields of then. Returns what ``verify`` says of it."""
    proof = store.context.barrier(barrier, store.database)
    folder = store.destination / generation
    folder.mkdir(mode=0o700, parents=True)
    saved = store.database.backup(folder / "state.sqlite3")
    context = store.context.capture(folder / recovery.CAPTURE_DIRECTORY, proof)
    source = recovery.authored_inventory(folder / "state.sqlite3", store.paths)
    recovery._capture_authored(source, folder / "authored", lambda: None)
    exports = build_exports(folder / "state.sqlite3", store.paths)
    record = {
        "schema_version": 2, "generation_id": generation, "state": "complete", "created_at": store.clock(),
        "source_root": str(store.root), "database_relative_path": store.database_relative,
        "database": {key: value for key, value in saved.items() if key != "path"},
        "authored": {"fingerprint": source.fingerprint, "archive_sha256": recovery._digest(folder / "authored/sources.tar"),
                     "files": len(source.data["files"]), "artifact_digests": list(source.data["artifact_digests"])},
        "exports": {"schema_version": 1, "fingerprint": exports.fingerprint, "record_counts": exports.counts},
        "context": context}
    (folder / "generation.json").write_bytes(canonical_bytes(record) + b"\n")
    return {**record, "complete": False,
            "contents": {part.name: {"state": "missing", "name": part.owner} for part in installation_parts.SAVED},
            "left_out": installation_parts.left_out(), "not_recognised": [], "not_saved": [], "working": []}
