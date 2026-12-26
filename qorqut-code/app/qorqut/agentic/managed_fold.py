"""One small record of old completed updates, whose large evidence is then deleted.

A folded update is not derived from its intent again. Its commit, feed event and links are still checked at every open.
Unlike the cache of ``managed_verified`` the record is evidence: a malformed one is refused, never ignored."""
import json
import os

from qorqut.private_files import fsync_directory, read_private_file, require_private_directory
from qorqut_agentic.store import Store, _verify_layout
from qorqut_system import private_files

from . import installation, layout_runtime, managed_feed, managed_journal
from .installation import MAX_RECORD
from .layout_intent import _conflict, parse_sealed
from .support import HEX, canonical, digest, sealed
from .upgrade import _unique, history_directory, history_snapshot, read_binding_bytes

NAME = "ancestry-fold.json"
KEEP = 2
_MAX_BYTES = 16 * 1024 * 1024
_MAX_NODES = 10000
_STEPS = 128
_INSTANCE_KEYS = ("instance_id", "root", "state", "initial_commit")
_HEX64, _HEX40 = HEX[64], HEX[40]
_DIGESTS = ("plan_digest", "prior_binding_sha256", "binding_sha256", "intent_sha256", "journal_sha256")
_NODE_KEYS = {*_DIGESTS, "resulting_commit", "changes", "feed"}
_KEYS = {"schema_version", "kind", "instance", "base_sha256", "tip_sha256", "nodes", "receipt_sha256"}
_CHANGED_BASE = "Managed ancestry fold base binding changed"


def location(paths):
    return history_directory(paths) / NAME


def _hex(value, pattern=_HEX64):
    return isinstance(value, str) and pattern.match(value) is not None


def _validate(raw):
    try:
        value = parse_sealed(raw)
        instance, nodes, previous, seen = value["instance"], value["nodes"], value["base_sha256"], set()
        if (set(value) != _KEYS or type(value["schema_version"]) is not int or value["schema_version"] != 1
                or value["kind"] != "agentic_managed_fold_v1" or not _hex(previous) or not isinstance(instance, dict)
                or set(instance) != set(_INSTANCE_KEYS) or not all(isinstance(item, str) for item in instance.values())
                or not isinstance(nodes, list) or not 1 <= len(nodes) <= _MAX_NODES):
            raise ValueError("shape")
        for node in nodes:
            if (not isinstance(node, dict) or set(node) != _NODE_KEYS
                    or not all(_hex(node[key]) for key in _DIGESTS) or not _hex(node["resulting_commit"], _HEX40)
                    or type(node["changes"]) is not bool or node["changes"] is not isinstance(node["feed"], dict)
                    or node["plan_digest"] in seen or node["prior_binding_sha256"] != previous):
                raise ValueError("node or linkage")
            seen.add(node["plan_digest"])
            previous = node["binding_sha256"]
        if previous != value["tip_sha256"]:
            raise ValueError("tip")
        return value
    except (ValueError, TypeError, KeyError) as exc:
        raise _conflict("Invalid managed ancestry fold") from exc


def load(paths):
    """The fold record, or None."""
    path = location(paths)
    return _validate(read_private_file(path, max_bytes=_MAX_BYTES)) if os.path.lexists(path) else None


def folded(paths):
    value = load(paths)
    return frozenset(node["plan_digest"] for node in value["nodes"]) if value else frozenset()


def _snapshot(paths, sha, message):
    raw = read_private_file(history_snapshot(paths, sha), max_bytes=MAX_RECORD)
    if digest(raw) != sha:
        raise _conflict(message)
    return raw


def check(paths, fold, record, initial, *, offline_read_only):
    """``(base binding bytes, base record, bytes for the cumulative bound)`` once the walk is at the fold's tip binding.

    ``record`` is the tip binding or its ``managed_verified.PRIOR_KEYS``."""
    from . import managed_ancestry

    if fold["instance"] != {key: initial[key] for key in _INSTANCE_KEYS}:
        raise _conflict("Managed ancestry fold belongs to another instance")
    nodes, links = fold["nodes"], ("plan_digest", "prior_binding_sha256", "intent_sha256", "resulting_commit")
    if record.get("managed_upgrade") != {"format_version": 1, **{key: nodes[-1][key] for key in links}}:
        raise _conflict("Managed ancestry fold does not match its tip binding")
    for node in nodes:
        managed_ancestry._check_ancestor(paths, node["resulting_commit"])
    events = [node["feed"] for node in nodes if node["changes"]]
    if events:
        store = Store(paths.agentic_runtime)
        with (layout_runtime._offline_reader(store) if offline_read_only else store.reader()) as conn:
            conn.execute("BEGIN")
            _verify_layout(conn, "3")
            for event in events:
                managed_feed.verify_recorded_event(conn, event)
    raw = _snapshot(paths, fold["base_sha256"], _CHANGED_BASE)
    try:
        base = json.loads(raw, object_pairs_hook=_unique)
    except (TypeError, ValueError) as exc:
        raise _conflict("Managed ancestry fold base binding is malformed") from exc
    if not isinstance(base, dict) or "managed_upgrade" in base:
        raise _conflict("Managed ancestry fold base binding is not a base binding")
    return raw, base, len(raw) + os.stat(location(paths), follow_symlinks=False).st_size


def _protected(paths, base, installed, kept):
    """The digests of the snapshots that later opens still read."""
    from .layout_intent import retained_intents

    upgrades = [record.get("layout_upgrade") for record in (base, installed)]
    found = [upgrade.get("prior_binding_sha256") for upgrade in upgrades if isinstance(upgrade, dict)]
    for intent in retained_intents(paths):
        found += [intent["prior_binding_sha256"], intent["plan"]["binding"].get("record_sha256")]
    return {*kept, *filter(_hex, found)}


def _remove(directory, name):
    """The size of the removed file, 0 when it was already gone."""
    try:
        size = private_files.stat_entry(directory, name).st_size
    except FileNotFoundError:
        return 0
    private_files.remove_entry(directory, name, missing_ok=True)
    return size


def _cleanup(paths, fold, protected):
    """Delete the folded evidence that is still there and give its size; an intent never goes before its journal."""
    directory = require_private_directory(history_directory(paths))
    names = [f"managed-{kind}-{node['plan_digest']}.json" for node in fold["nodes"] for kind in ("journal", "intent")]
    names += [f"{sha}.json" for sha in {node["prior_binding_sha256"] for node in fold["nodes"]} - protected]
    removed = sum(_remove(directory, name) for name in names)
    fsync_directory(directory)
    return removed


def _unfolded(paths, raw, record, tip):
    """``(nodes, base binding bytes)``: the updates above ``tip`` or, without one, above the base binding; the newest first."""
    evidence, nodes = managed_journal.discover(paths), []
    for _ in range(_STEPS):
        metadata = record.get("managed_upgrade")
        if tip is not None and digest(raw) == tip:
            return nodes, None
        if metadata is None:
            return nodes, raw
        pair = evidence.get(metadata["plan_digest"])
        if not pair or set(pair) != {"intent", "journal"}:
            raise _conflict("Managed completion evidence is missing")
        journal_raw, journal = managed_journal.read_raw(pair["journal"])
        if journal["phase"] != "complete" or journal["plan_digest"] != metadata["plan_digest"]:
            raise _conflict("Managed completion evidence differs")
        nodes.append({"plan_digest": metadata["plan_digest"], "prior_binding_sha256": metadata["prior_binding_sha256"],
                      "binding_sha256": digest(raw), "intent_sha256": metadata["intent_sha256"], "journal_sha256": digest(journal_raw),
                      "resulting_commit": metadata["resulting_commit"], "changes": journal["git"] is not None, "feed": journal["feed"]})
        raw = _snapshot(paths, metadata["prior_binding_sha256"], "Managed prior binding changed")
        record = json.loads(raw, object_pairs_hook=_unique)
    raise _conflict("Managed ancestry exceeds its bound")


def _write(paths, raw):
    directory = require_private_directory(history_directory(paths))
    private_files.replace_entry(directory, NAME, raw, prefix=".ancestry-fold.", suffix=".tmp")
    fsync_directory(directory)


def _publish(paths, installed, base_sha, nodes):
    value = sealed({"schema_version": 1, "kind": "agentic_managed_fold_v1", "instance": {key: installed[key] for key in _INSTANCE_KEYS},
                    "base_sha256": base_sha, "tip_sha256": nodes[-1]["binding_sha256"], "nodes": nodes}, "receipt_sha256")
    raw = canonical(value) + b"\n"
    if len(raw) > _MAX_BYTES:
        raise _conflict("Managed ancestry fold exceeds its size bound")
    _validate(raw)
    _write(paths, raw)
    if load(paths) != value:
        raise _conflict("Invalid managed ancestry fold")
    return value


def fold(paths, *, keep=KEEP):
    """Prove the whole chain, then fold all updates but the ``keep`` newest. The caller holds the exclusive store lock."""
    if not os.path.lexists(history_directory(paths)):
        return {"folded": 0}
    directory = require_private_directory(history_directory(paths))
    for name in list(private_files.walk_entries(directory)):
        if name.startswith(".ancestry-fold.") and name.endswith(".tmp"):  # Left by a stopped fold.
            private_files.remove_entry(directory, name, missing_ok=True)
    with installation._validated_installed_binding(paths, timeout=10, offline_read_only=True):
        value, raw = load(paths), read_binding_bytes(paths)
        installed = json.loads(raw, object_pairs_hook=_unique)
        nodes, base_raw = _unfolded(paths, raw, installed, value and value["tip_sha256"])
        if value is not None:
            if base_raw is not None:
                raise _conflict("Managed ancestry fold is not in the binding ancestry")
            base_raw = _snapshot(paths, value["base_sha256"], _CHANGED_BASE)
        nodes.reverse()
        count = max(len(nodes) - keep, 0)
        if count:
            value = _publish(paths, installed, digest(base_raw), [*(value["nodes"] if value else ()), *nodes[:count]])
        elif value is None:
            return {"folded": 0}
        kept = {value["base_sha256"], value["tip_sha256"], digest(raw), *(node["prior_binding_sha256"] for node in nodes[count:])}
        protected = _protected(paths, json.loads(base_raw, object_pairs_hook=_unique), installed, kept)
        return {"folded": count, "nodes": len(value["nodes"]), "removed_bytes": _cleanup(paths, value, protected)}
