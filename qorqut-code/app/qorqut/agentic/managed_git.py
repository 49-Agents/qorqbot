import os
from pathlib import Path

from qorqut_system import private_files

from . import layout_git, managed_files
from .layout_intent import _conflict, body_of, item_of, object_id
from .support import digest, is_hex


def _entries(raw):
    """``{path: (mode, object id)}`` of a recursive ``ls-tree -z`` listing."""
    result = {}
    for path, (mode, kind, oid) in layout_git.parse_records(raw):
        if path in result or kind not in (b"blob", b"commit") or not is_hex(oid.decode("ascii"), 40):
            raise _conflict("Invalid or duplicate managed Git tree entry")
        result[path] = int(mode, 8), oid.decode("ascii")
    return result


def _project(intent):
    """``(index bytes, its entries, entries after the update, removed paths, written files)``."""
    raw, files = body_of(intent["index"]), managed_files.target(intent)
    entries = layout_git._index_entries(raw)
    removed = [change["path"] for change in intent["plan"]["changes"] if change["op"] == "delete"]
    written = {change["path"]: files[change["path"]] for change in intent["plan"]["changes"] if change["op"] != "delete"}
    final = {path: entry for path, entry in entries.items() if path not in removed}
    final.update({path: (layout_git._git_mode(mode), object_id(body), False) for path, (body, mode) in written.items()})
    return raw, entries, final, removed, written


def prepare(paths, intent, directory):
    """Make the unreferenced commit and final index of the reviewed changes; the same intent gives the same objects."""
    git = layout_git._runner(paths.agentic_root, directory)
    layout_git._reject_filters(git)
    original, _, final, removed, written = _project(intent)
    with private_files.temporary_folder(folder=directory, prefix=".managed-index-") as temporary:
        index = Path(temporary) / "index"
        with os.fdopen(private_files.create_file(temporary, "index"), "wb") as stream:
            stream.write(original)
        layout_git.stage(git, index, removed, written, "Managed Git blob identity differs")
        raw = index.read_bytes()
        if layout_git._index_entries(raw) != final:
            raise _conflict("Managed Git index contains unreviewed changes")
        tree = layout_git._text(git, "write-tree", index=index)
        commit = layout_git.commit_tree(git, tree, intent["head"], intent["fixed"])
    result = {"tree": tree, "commit": commit, "final_index": item_of(raw)}
    verify(paths, intent, result, directory)
    return result


def verify(paths, intent, result, directory):
    """The final index bytes, after a proof that index, tree and commit are exactly those of the intent."""
    if not isinstance(result, dict) or set(result) != {"tree", "commit", "final_index"}:
        raise _conflict("Malformed managed Git proof")
    if not is_hex(result["tree"], 40) or not is_hex(result["commit"], 40):
        raise _conflict("Invalid managed Git object id")
    _, initial, final, _, _ = _project(intent)
    item = result["final_index"]
    if not isinstance(item, dict) or set(item) != {"sha256", "content_base64"}:
        raise _conflict("Malformed managed final index")
    raw = body_of(item)
    if digest(raw) != item["sha256"] or layout_git._index_entries(raw) != final:
        raise _conflict("Managed final index differs")
    git = layout_git._runner(paths.agentic_root, directory)
    for revision, entries, message in ((intent["head"], initial, "Managed original index differs from parent commit"),
                                       (result["tree"], final, "Managed commit tree differs from reviewed paths")):
        if _entries(layout_git._run(git, ["ls-tree", "-r", "-z", "--full-tree", revision])) != {path: entry[:2] for path, entry in entries.items()}:
            raise _conflict(message)
    body = layout_git.commit_body(result["tree"], intent["head"], intent["fixed"])
    if layout_git._run(git, ["cat-file", "commit", result["commit"]]) != body:
        raise _conflict("Managed commit identity differs")
    if object_id(body, "commit") != result["commit"]:
        raise _conflict("Managed commit object id differs")
    return raw
