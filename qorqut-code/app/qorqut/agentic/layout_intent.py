from __future__ import annotations

import base64
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

from qorqut import native_paths, source_snapshot
from qorqut.private_files import fsync_directory, read_private_file, require_private_directory
from qorqut_agentic.changes import normalize_attribution
from qorqut_agentic.layout import AREAS
from qorqut_agentic.store import Store
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files, programs

from .layout_inspection import read_legacy_tree
from .support import canonical, crosses_link, digest, encoded, is_hex, read_chunks, sealed, signature, without
from .upgrade import (MAX_RECORD, _unique, _write_private_temp, history_directory, history_snapshot, prepare_upgrade,
                      read_binding_bytes, retain_prior_binding)

MAX_INTENT_BYTES = 512 * 1024 * 1024
MAX_CAPTURE_BYTES = 96 * 1024 * 1024
MAX_HISTORY_ENTRIES = 10000
PREFERENCES = "qorqut-agentic/src/qorqut_agentic/resources/defaults/user-preferences"
_KEYS = {"schema_version", "phase", "plan", "attribution", "prior_binding_sha256", "authored", "absent", "index", "head", "staged",
         "receipt_sha256"}
_INTENT_RE = re.compile(r"layout-([0-9a-f]{64})\.json\Z")
_retained_read = ContextVar("agentic_retained_layout_read", default=None)


@contextmanager
def _retained_reads():
    """Within one locked open, bytes that were already validated are only parsed again; every file is still read."""
    token = _retained_read.set({})
    try:
        yield
    finally:
        _retained_read.reset(token)


def _conflict(message):
    return DomainError("operation_conflict", message)


def _safe_ancestors(path):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or crosses_link(path):
        raise _conflict("Unsafe path in offline layout preparation")


def stamp(info):
    """What stays the same of an untouched file or folder."""
    return info.st_mode, *signature(info)


def item_of(body):
    return {"sha256": digest(body), "content_base64": encoded(body)}


def body_of(item):
    return base64.b64decode(item["content_base64"], validate=True)


def object_id(body, kind="blob"):
    return hashlib.sha1(f"{kind} {len(body)}\0".encode() + body).hexdigest()


def parse_sealed(raw):
    """The JSON object whose canonical line ``raw`` is and whose ``receipt_sha256`` is right, else a ValueError or KeyError."""
    value = json.loads(raw, object_pairs_hook=_unique)
    if (not isinstance(value, dict) or raw != canonical(value) + b"\n"
            or value["receipt_sha256"] != digest(without(value, "receipt_sha256"))):
        raise ValueError("invalid receipt")
    return value


def sealed_plan(plan):
    return (isinstance(plan, dict) and is_hex(plan.get("plan_digest"))
            and digest(without(plan, "plan_digest")) == plan["plan_digest"])


def complete_plan(plan):
    return (isinstance(plan, dict) and plan.get("kind") == "agentic_layout_v2" and type(plan.get("schema_version")) is int
            and plan["schema_version"] == 2 and plan.get("layout_change") is True and plan.get("complete") is True
            and plan.get("conflicts") == [] and sealed_plan(plan))


def place(directory, name, raw, move):
    """Write ``raw`` durably, then give it its name with ``move`` (a rename replaces, a link refuses an existing name)."""
    temporary = _write_private_temp(directory, raw)
    try:
        move(directory, temporary.name, name)
        fsync_directory(directory)
    finally:
        temporary.unlink(missing_ok=True)


def read_held(folder, name, unsafe, oversized, changed, *, limit=96 * 1024 * 1024, mode=0o7777):
    """The open descriptor, stat and bytes of a regular file that did not change meanwhile; the messages refuse it."""
    descriptor = private_files.open_read(folder, name, nonblock=True)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit or private_files.mode_of(before, mask=0o7777) & ~mode:
            raise _conflict(unsafe)
        raw = b"".join(read_chunks(descriptor, limit, _conflict(oversized)))
        if (len(raw) != before.st_size or stamp(os.fstat(descriptor)) != stamp(before)
                or stamp(private_files.stat_entry(folder, name)) != stamp(before)):
            raise _conflict(changed)
        return descriptor, before, raw
    except BaseException:
        os.close(descriptor)
        raise


def _manifest(raw, plan):
    if len(raw) > source_snapshot.MAX_MANIFEST:
        raise ValueError("retained export manifest exceeds bound")
    manifest = source_snapshot.validate_manifest(json.loads(raw, object_pairs_hook=source_snapshot.unique_object))
    sha = digest(raw)
    if sha != plan["export"]["source_manifest_sha256"]:
        raise ValueError("retained export manifest digest mismatch")
    seed = plan.get("preference_seed")
    if seed is not None:
        suppliers = [row for row in manifest["components"] if row["name"] == "qorqut-agentic"]
        if len(suppliers) != 1 or any(seed.get(key) != value for key, value in (
                ("source_manifest_sha256", sha), ("resource", PREFERENCES), ("supplier_commit", suppliers[0]["commit"]),
                ("supplier_tree", suppliers[0]["tree"]))):
            raise ValueError("retained export preference supplier mismatch")
    return manifest


def _capture_manifest(plan):
    directory = source_snapshot._directory(plan["export"]["root"])
    try:
        with os.fdopen(private_files.open_read(directory, "SOURCE-MANIFEST.json", nonblock=True), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("export manifest is not a regular file")
            raw = stream.read(source_snapshot.MAX_MANIFEST + 1)
    finally:
        if isinstance(directory, int):  # A path where the system has no folder descriptors.
            os.close(directory)
    _manifest(raw, plan)
    return item_of(raw)


def _read_intent(path, expected=None):
    raw = read_private_file(path, max_bytes=MAX_INTENT_BYTES)
    memo = _retained_read.get()
    try:
        known = memo is not None and (memo.get("path"), memo.get("raw")) == (path, raw)
        value = json.loads(raw) if known else _decode_intent(path, raw)
        if expected is not None and value != expected:
            raise ValueError("unexpected intent receipt")
        sha = value["prior_binding_sha256"]
        if digest(read_private_file(path.parent / f"{sha}.json", max_bytes=MAX_RECORD)) != sha:
            raise ValueError("prior binding mismatch")
    except (KeyError, TypeError, ValueError) as exc:
        raise _conflict("Invalid or changed layout intent") from exc
    if memo is not None:
        memo.update(path=path, raw=raw)
    return value


def _decode_intent(path, raw):
    value = parse_sealed(raw)
    version, plan = value["schema_version"], value["plan"]
    if (type(version) is not int or version not in (1, 2) or set(value) != _KEYS | ({"export_manifest"} if version == 2 else set())
            or value["phase"] != "prepared" or not sealed_plan(plan) or path.name != f"layout-{plan['plan_digest']}.json"):
        raise ValueError("invalid intent")
    captured = [value["index"], *value["authored"].values(), *value["staged"]]
    if version == 2:
        if set(value["export_manifest"]) != {"sha256", "content_base64"}:
            raise ValueError("invalid retained export manifest")
        _manifest(body_of(value["export_manifest"]), plan)
        captured.append(value["export_manifest"])
    for item in captured:
        body = body_of(item)
        if digest(body) != item["sha256"] or "object_id" in item and object_id(body) != item["object_id"]:
            raise ValueError("captured content mismatch")
    for name, evidence in plan["existing_authored_files"].items():
        item = value["authored"][name]
        if (item["sha256"], item["mode"], len(body_of(item))) != (evidence["sha256"], evidence["mode"], evidence["bytes"]):
            raise ValueError("existing authored evidence mismatch")
    if ((value["head"], value["index"]["sha256"], value["prior_binding_sha256"])
            != (plan["git"]["head"], plan["git"]["index_sha256"], plan["binding"]["record_sha256"])
            or not is_hex(value["prior_binding_sha256"])):
        raise ValueError("captured identity mismatch")
    return value


def history_names(directory):
    names = []
    for name in private_files.walk_entries(directory):
        if len(names) >= MAX_HISTORY_ENTRIES:
            raise _conflict("History directory exceeds inspection bound")
        names.append(name)
    return sorted(names)


def retained_intents(paths):
    """Every retained layout intent, completed or not."""
    directory = history_directory(paths)
    _safe_ancestors(directory.parent)
    if not os.path.lexists(directory):
        return []
    _safe_ancestors(directory)
    require_private_directory(directory)
    result = []
    for name in history_names(directory):
        if name.startswith("layout-"):
            if not _INTENT_RE.fullmatch(name):
                raise _conflict("Unknown layout intent path")
            result.append(_read_intent(directory / name))
    return result


def incomplete_intents(paths):
    from . import layout_activation

    return layout_activation.incomplete(paths, retained_intents(paths))


def _read_index(root, expected):
    folder, changed = Path(root) / ".git", "Git index changed during capture"
    _safe_ancestors(folder / "index")
    descriptor, _, raw = read_held(folder, "index", "Unsafe or oversized Git index", "Git index exceeds capture bound", changed,
                                   limit=MAX_CAPTURE_BYTES)
    os.close(descriptor)
    if digest(raw) != expected:
        raise _conflict(changed)
    return raw


def _git(root, *arguments, limit):
    result = subprocess.run(
        [native_paths.executable("git"), "--no-optional-locks", "-C", str(root), *arguments], stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
        env=native_paths.environment({"PATH": programs.system_path(), "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
                         "GIT_CONFIG_GLOBAL": "/dev/null", "LC_ALL": "C", "GIT_NO_REPLACE_OBJECTS": "1"}))
    if result.returncode or len(result.stdout) > limit:
        raise _conflict("Cannot safely capture staged Git object")
    return result.stdout


def _capture_staged(root, entries, total):
    staged = []
    for entry in entries:
        try:
            header, path = entry.split("\t", 1)
            mode, oid, stage = header.split(" ")
            if not is_hex(oid, 40) or mode not in ("100644", "100755") or stage != "0":
                raise ValueError("unsupported index entry")
            # The size is known to be bounded before the object is read.
            size = int(_git(root, "cat-file", "-s", oid, limit=128))
            total += size
            if size < 0 or total > MAX_CAPTURE_BYTES:
                raise ValueError("capture bound")
            body = _git(root, "cat-file", "blob", oid, limit=size)
            if len(body) != size or object_id(body) != oid:
                raise ValueError("object identity mismatch")
        except (ValueError, TypeError) as exc:
            raise _conflict("Invalid or oversized authored index entry") from exc
        staged.append({"path": path, "mode": mode, "object_id": oid, **item_of(body)})
    return staged


def _capture(paths, plan, attribution):
    root, git, metadata, found = paths.agentic_root, plan["git"], {}, {}
    legacy, issues = read_legacy_tree(root, metadata=metadata)
    if issues or set(legacy) != set(plan["path_map"]) or metadata != plan["legacy_authored_files"]:
        raise _conflict("Authored files changed during capture")
    authored = dict(legacy)
    for area in AREAS:
        if os.path.lexists(Path(root) / area):
            files, issues = read_legacy_tree(root, area, metadata=found)
            if issues:
                raise _conflict("Existing authored area changed during capture")
            authored.update(files)
    if found != plan["existing_authored_files"]:
        raise _conflict("Existing authored area changed since preparation")
    metadata.update(found)
    index = _read_index(root, git["index_sha256"])
    total = sum(map(len, authored.values())) + len(index)
    if total > MAX_CAPTURE_BYTES:
        raise _conflict("Layout capture exceeds bound")
    staged = _capture_staged(root, git["index_entries"], total)
    tracked = _git(root, "ls-tree", "-r", "-z", "--name-only", git["head"], "--", "packages", *AREAS, limit=MAX_CAPTURE_BYTES)
    try:
        known = {path.decode("utf-8") for path in tracked.split(b"\0") if path}
    except UnicodeError as exc:
        raise _conflict("Unsupported tracked Git path") from exc
    known.update(item["old_path"] for item in plan["preservation"].get("locally_absent_files", []))
    known.update(item["path"] for item in staged)
    return sealed({
        "schema_version": 2, "phase": "prepared", "plan": plan, "attribution": attribution, "export_manifest": _capture_manifest(plan),
        "prior_binding_sha256": plan["binding"]["record_sha256"],
        "authored": {path: {**item_of(body), "mode": metadata[path]["mode"]} for path, body in sorted(authored.items())},
        "absent": sorted(known - authored.keys()), "index": item_of(index), "head": git["head"], "staged": staged}, "receipt_sha256")


def begin(paths, plan, *, attribution):
    """Capture and retain the intent of a complete plan, or confirm the one that is already retained."""
    from .layout_binding import project

    normalize_attribution(attribution, trust="host_installer")
    if (not complete_plan(plan) or not isinstance(plan.get("state"), dict)
            or not isinstance(plan["state"].get("database_fingerprint"), dict)
            or not isinstance(plan.get("existing_authored_files"), dict) or not isinstance(plan.get("legacy_authored_files"), dict)):
        raise DomainError("invalid_plan", "A complete fingerprinted legacy layout plan is required")
    _safe_ancestors(paths.agentic_runtime)
    _safe_ancestors(paths.agentic_root)
    name, prior_sha256 = f"layout-{plan['plan_digest']}.json", plan["binding"]["record_sha256"]

    def current():
        return prepare_upgrade(paths, plan["export"]["root"], plan["selected_extensions"])

    with Store(paths.agentic_runtime).lock(exclusive=True, timeout=10):
        if current() != plan:
            raise _conflict("The instance changed since layout preparation")
        existing = incomplete_intents(paths)
        if any(item["plan"]["plan_digest"] != plan["plan_digest"] for item in existing):
            raise _conflict("Another layout intent is incomplete")
        binding = read_binding_bytes(paths)
        if digest(binding) != prior_sha256:
            raise _conflict("The prior binding changed")
        intent = _capture(paths, plan, attribution)
        project(binding, plan, intent)
        raw = canonical(intent) + b"\n"
        if len(raw) > MAX_INTENT_BYTES:
            raise _conflict("Layout intent exceeds capture bound")
        if current() != plan:
            raise _conflict("The instance changed during layout capture")
        directory = history_directory(paths)
        if existing:
            saved = _read_intent(directory / name)
            if saved["schema_version"] == 1:
                intent = sealed({**without(intent, "export_manifest", "receipt_sha256"), "schema_version": 1}, "receipt_sha256")
            if saved != intent:
                raise _conflict("Retained layout intent changed")
            if read_private_file(history_snapshot(paths, prior_sha256), max_bytes=MAX_RECORD) != binding:
                raise _conflict("Retained prior binding changed")
        else:
            retain_prior_binding(paths, binding, prior_sha256)
            place(require_private_directory(directory), name, raw, private_files.link_entry)
            _read_intent(directory / name, intent)
        return {"phase": "prepared", "plan_digest": plan["plan_digest"], "created": not existing}
