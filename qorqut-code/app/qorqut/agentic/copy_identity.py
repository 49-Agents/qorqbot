import json
import os
from pathlib import Path
import stat

from qorqut import file_identity
from qorqut.private_files import fsync_directory, read_private_file, write_private_file
from qorqut_system import private_files

from .support import canonical, crosses_link

RECEIPT = "agentic-copy-identity.json"
_MAX_BYTES = 65536


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _folders(root, state):
    return {"root": root, "state": state, "git": root / ".git"}


def identities(root, state):
    """The identities of the authored root, the state folder and the Git folder."""
    result = {}
    for name, path in _folders(root, state).items():
        _require(path.is_absolute() and not crosses_link(path), "Copied Agentic directories must be absolute and not symlinks")
        info = private_files.stat_folder(path)
        _require(stat.S_ISDIR(info.st_mode) and private_files.is_mine(info), "Copied Agentic directories must be owned by the installer")
        result[name] = {"device": info.st_dev, "inode": info.st_ino, "mode": private_files.mode_of(info, mask=0o7777)}
    return result


def _names_the_present_folders(saved, paths):
    present = identities(paths.agentic_root, paths.agentic_runtime)
    return (isinstance(saved, dict) and set(saved) == set(present)
            and all(file_identity.matches(saved[name], present[name], file_identity.parent_volume(path))
                    for name, path in _folders(paths.agentic_root, paths.agentic_runtime).items()))


def _open(paths):
    from .installation import _validated_installed_binding

    return _validated_installed_binding(paths, timeout=30)


def _binding(folder):
    from .installation import MAX_RECORD, RECORD

    return read_private_file(folder / "config" / RECORD, max_bytes=MAX_RECORD)


def authorize_copy(source_paths, destination_root):
    """Verify the source, which may be online, and write the receipt of its complete copy at ``destination_root``.

    The copy opens only where it is seen at the source's own paths, for example in a mount namespace."""
    from . import managed_journal

    source, destination = source_paths.instance_root, Path(destination_root)
    folders = source_paths.agentic_root, source_paths.agentic_runtime
    before, target = identities(*folders), identities(*(destination / folder.relative_to(source) for folder in folders))
    _require(before != target, "Destination must be a separate copy")
    with _open(source_paths) as record:
        _require(_binding(destination) == _binding(source), "Copied binding differs from the verified source")
        nodes = {}
        for plan, pair in managed_journal.discover(source_paths).items():
            journal = managed_journal.read(pair["journal"])
            _require(journal["phase"] == "complete", "An unfinished update cannot be copied")
            nodes[plan] = journal["intent_sha256"]
        _require(identities(*folders) == before, "Source directories changed during verification")
        write_private_file(destination / "config", RECEIPT, canonical({
            "version": 1, "instance_id": record["instance_id"], "canonical_root": str(source), "source": before, "destination": target,
            "nodes": nodes}) + b"\n")
        return {"authorized_completed_updates": len(nodes), "instance_id": record["instance_id"]}


def _recorded_source(paths, plan, pair):
    """``(intent digest, folder identities)`` that a completed update recorded."""
    from . import managed_intent, managed_journal
    from .installation import MAX_RECORD
    from .layout_intent import MAX_INTENT_BYTES
    from .upgrade import history_snapshot

    journal = managed_journal.read(pair["journal"]) if "journal" in pair else {"phase": None}
    _require(journal["phase"] == "complete", "An unfinished update must be finished before the copy receipt can be written")
    try:
        prior = read_private_file(history_snapshot(paths, journal["prior_binding_sha256"]), max_bytes=MAX_RECORD)
        intent = managed_intent._read_retained(paths, read_private_file(pair["intent"], max_bytes=MAX_INTENT_BYTES), prior)
        identity = intent["plan"]["identity"]
        root = {key: journal["root"][key] for key in ("device", "inode")}
        _require(intent["plan"]["plan_digest"] == plan and journal["intent_sha256"] == intent["receipt_sha256"]
                 and file_identity.records_match(identity["root"], root), "different identities")
    except Exception as exc:
        raise ValueError("A retained update journal does not agree with its intent") from exc
    return journal["intent_sha256"], {"root": journal["root"], "state": identity["state"], "git": journal["gitdir"]}


def _restored_receipt(paths, instance_id, updates):
    receipt = {"version": 1, "instance_id": instance_id, "canonical_root": str(paths.instance_root),
               "destination": identities(paths.agentic_root, paths.agentic_runtime)}
    _, first = next(iter(updates.values()))
    if all(source == first for _, source in updates.values()):
        return {**receipt, "source": first, "nodes": {plan: sha for plan, (sha, _) in updates.items()}}
    # Updates from before and after an earlier restore; versions that do not know this format refuse it.
    return {**receipt, "version": 2, "nodes": {plan: {"intent_sha256": sha, "source": source} for plan, (sha, source) in updates.items()}}


def _without_devices(value):
    """A restart renumbers devices."""
    return {key: _without_devices(item) for key, item in value.items() if key != "device"} if isinstance(value, dict) else value


def _is_same_receipt(path, receipt):
    try:
        found = json.loads(read_private_file(path, max_bytes=_MAX_BYTES))
    except ValueError:
        return False
    return receipt is not None and canonical(_without_devices(found)) == canonical(_without_devices(receipt))


def authorize_restored(paths):
    """Write the receipt of an installation restored in place, for a caller that holds the lifetime lock and knows that
    the folders its updates name are gone."""
    from . import managed_journal
    from qorqut_agentic.store import Store

    config = paths.instance_root / "config"
    record = json.loads(_binding(paths.instance_root))
    _require((record["root"], record["state"]) == (str(paths.agentic_root), str(paths.agentic_runtime)),
             "The binding belongs to another installation path")
    with Store(paths.agentic_runtime).reader() as conn:
        found = conn.execute("SELECT value FROM meta WHERE key='instance_id'").fetchone()
        _require(found is not None and found[0] == record["instance_id"], "The binding belongs to another instance")
    updates = {plan: _recorded_source(paths, plan, pair) for plan, pair in managed_journal.discover(paths).items()}
    path, pending = config / RECEIPT, f".{RECEIPT}.pending"
    private_files.remove_entry(config, pending, missing_ok=True)
    written = not os.path.lexists(path)
    if written:
        try:
            with _open(paths):
                return {"authorized_completed_updates": 0, "instance_id": record["instance_id"]}
        except Exception as exc:
            if not updates:
                raise ValueError(f"The installation does not open: {exc}") from exc
    receipt = _restored_receipt(paths, record["instance_id"], updates) if updates else None
    if written:
        # The link gives the name only to the complete receipt and never replaces another one.
        write_private_file(config, pending, canonical(receipt) + b"\n")
        private_files.link_entry(config, pending, RECEIPT)
        private_files.remove_entry(config, pending)
        fsync_directory(config)
    else:
        _require(_is_same_receipt(path, receipt), "A copy receipt that this restore did not write is already there")
    try:
        with _open(paths):
            pass
    except Exception as exc:
        if written:
            private_files.remove_entry(config, RECEIPT)
            fsync_directory(config)
        raise ValueError(f"The installation does not open with its copy receipt: {exc}") from exc
    return {"authorized_completed_updates": len(updates), "instance_id": record["instance_id"]}


def accepts(paths, record, intent, journal):
    """Whether the receipt names the present folders and exactly this completed update with its recorded folders."""
    path = paths.instance_root / "config" / RECEIPT
    if not os.path.lexists(path):
        return False
    receipt = json.loads(read_private_file(path, max_bytes=_MAX_BYTES))
    keys = {"version", "instance_id", "canonical_root", "destination", "nodes"}
    version = receipt.get("version")
    if (version not in (1, 2) or set(receipt) != (keys | {"source"} if version == 1 else keys)
            or receipt["instance_id"] != record["instance_id"] or receipt["canonical_root"] != str(paths.instance_root)
            or journal["phase"] != "complete" or not _names_the_present_folders(receipt["destination"], paths)):
        return False
    node = receipt["nodes"].get(intent["plan"]["plan_digest"])
    if version == 1:
        node = {"intent_sha256": node, "source": receipt["source"]}
    if not isinstance(node, dict) or set(node) != {"intent_sha256", "source"} or node["intent_sha256"] != intent["receipt_sha256"]:
        return False
    source = node["source"]
    return (set(source) == {"root", "state", "git"} and file_identity.records_match(journal["root"], source["root"])
            and file_identity.records_match(journal["gitdir"], source["git"])
            and all(file_identity.records_match(intent["plan"]["identity"][name], {key: source[name][key] for key in ("device", "inode")})
                    for name in ("root", "state")))
