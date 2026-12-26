from contextlib import contextmanager
import os
from pathlib import Path
import stat

from qorqut import file_identity, posix_files
from qorqut.private_files import read_private_file, require_private_directory
from qorqut_agentic.changes import normalize_attribution
from qorqut_agentic.layout import AREAS
from qorqut_agentic.store import Store
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from .layout_inspection import inspect_git, inspect_runtime, read_legacy_tree, validate_catalog
from .layout_intent import _conflict, _read_index, _safe_ancestors, body_of, incomplete_intents, parse_sealed, place, sealed_plan, stamp
from .support import canonical, decoded, digest, encoded, is_count, parents, read_chunks, relative, sealed
from .upgrade import history_directory, read_binding_bytes

_AREAS = ("packages", *AREAS)
_LIMIT = 512 * 1024 * 1024
_KEYS = {"schema_version", "phase", "plan_digest", "intent_sha256", "attribution", "root", "gitdir", "head_identity", "initial_dirs",
         "created_dirs", "effects", "next_effect", "receipt_sha256"}


def _identity(info):
    return {"device": info.st_dev, "inode": info.st_ino, "mode": private_files.mode_of(info, mask=0o7777)}


def _root_matches(rootfd, root, saved):
    """Whether both the open root and the folder now at its path are the saved one."""
    volume = file_identity.fd_parent_volume(rootfd)
    return all(file_identity.matches(saved, _identity(private_files.stat_folder(folder)), volume) for folder in (rootfd, root))


def _open_root(root):
    _safe_ancestors(root)
    return private_files.open_folder(root)


def _open_dir(rootfd, path, dirs):
    """The open folder ``path`` below the root; every folder on the way must have the identity recorded in ``dirs``."""
    folder = private_files.duplicate_folder(rootfd)
    try:
        for current in (*parents(path), path) if path else ():
            volume = private_files.stat_folder(folder).st_dev
            child = private_files.open_child_folder(folder, current.rpartition("/")[2])
            folder.close()
            folder = child
            if current not in dirs or not file_identity.matches(dirs[current], _identity(private_files.stat_folder(folder)), volume):
                raise _conflict("Authored directory identity changed: " + current)
        return folder
    except BaseException:
        folder.close()
        raise


def _directories(rootfd):
    """The identity of every authored folder by path."""
    result = {}

    def enter(parent, path, info):
        if private_files.mode_of(info, mask=0o7777) & ~0o777:
            raise _conflict("Special directory mode is unsupported: " + path)
        folder = private_files.open_child_folder(parent, relative(path).rpartition("/")[2])
        try:
            if _identity(private_files.stat_folder(folder)) != _identity(info):
                raise _conflict("Directory changed during inspection: " + path)
            result[path] = _identity(info)
            if len(result) > 100000:
                raise _conflict("Directory inspection limit exceeded")
            for name in sorted(private_files.list_entries(folder)):
                info = private_files.stat_entry(folder, name)
                if stat.S_ISDIR(info.st_mode):
                    enter(folder, f"{path}/{name}", info)
        finally:
            folder.close()

    for area in _AREAS:
        try:
            info = private_files.stat_entry(rootfd, area)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise _conflict("Unsafe authored directory: " + area)
        enter(rootfd, area, info)
    return result


def _authored(root):
    """``(files, metadata)`` of every authored area."""
    files, metadata = {}, {}
    for area in _AREAS:
        if os.path.lexists(Path(root) / area):
            found, issues = read_legacy_tree(root, area, metadata=metadata)
            if issues:
                raise _conflict("Unsafe authored tree: " + str(issues[0]))
            files.update(found)
    return files, metadata


def _journal_write(path, journal):
    """Replace the journal durably; its receipt digest is renewed in ``journal`` too."""
    journal.pop("receipt_sha256", None)
    raw = canonical(sealed(journal, "receipt_sha256")) + b"\n"
    if len(raw) > _LIMIT:
        raise _conflict("Relocation journal exceeds bound")
    place(path.parent, path.name, raw, private_files.rename_entry)


def is_identity(value, *, mode=0o7777):
    return (isinstance(value, dict) and set(value) == {"device", "inode", "mode"} and all(map(is_count, value.values()))
            and value["mode"] <= mode)


def _journal_read(path):
    raw = read_private_file(path, max_bytes=_LIMIT)
    try:
        value = parse_sealed(raw)
        effects, step, folders = value["effects"], value["next_effect"], [value["initial_dirs"], value["created_dirs"]]
        if (set(value) != _KEYS or value["schema_version"] != 1 or not isinstance(effects, list) or len(effects) > 300000
                or not is_count(step) or step > len(effects) or not all(isinstance(found, dict) for found in folders)
                or value["phase"] != ("files_published" if step == len(effects) else "relocating")
                or len(folders[0]) + len(folders[1]) > 100000 or set(folders[0]) & set(folders[1])
                or not all(map(is_identity, (value["root"], value["gitdir"], *folders[0].values(), *folders[1].values())))
                or len(decoded(value["head_identity"])) > 4096):
            raise ValueError("invalid journal")
        for name in (*folders[0], *folders[1]):
            if relative(name).split("/")[0] not in _AREAS:
                raise ValueError("invalid directory path")
        return value
    except (TypeError, ValueError, KeyError) as exc:
        raise _conflict("Invalid relocation journal") from exc


def _head_identity(rootfd):
    """The identity of ``.git`` and the bytes of its HEAD in base64."""
    gitfd = private_files.open_child_folder(rootfd, ".git")
    try:
        descriptor = private_files.open_read(gitfd, "HEAD")
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                raise _conflict("Unsafe Git HEAD")
            return _identity(private_files.stat_folder(gitfd)), encoded(os.read(descriptor, 4097))
        finally:
            os.close(descriptor)
    finally:
        gitfd.close()


def without_mode(identity):
    return {key: identity[key] for key in ("device", "inode")}


def check_state_folder(paths, plan):
    info = private_files.stat_folder(paths.agentic_runtime)
    if not file_identity.matches(plan["identity"]["state"], without_mode(_identity(info)), file_identity.parent_volume(paths.agentic_runtime)):
        raise _conflict("Runtime directory identity changed")


def _environment_facts(paths, plan, journal, rootfd):
    """Refuse a changed root, state folder, binding or database; gives HEAD as the journal records it."""
    _safe_ancestors(paths.agentic_runtime)
    check_state_folder(paths, plan)
    if not file_identity.records_match(without_mode(journal["root"]), plan["identity"]["root"]):
        raise _conflict("Root differs from prepared identity")
    if not _root_matches(rootfd, paths.agentic_root, journal["root"]):
        raise _conflict("Root directory identity changed")
    gitdir, head = _head_identity(rootfd)
    if not file_identity.matches(journal["gitdir"], gitdir, private_files.stat_folder(rootfd).st_dev):
        raise _conflict("Git directory identity changed")
    if digest(read_binding_bytes(paths)) != plan["binding"]["record_sha256"]:
        raise _conflict("Binding changed")
    if inspect_runtime(paths.agentic_runtime, paths.agentic_root, plan["binding"]["instance_id"]) != plan["state"]:
        raise _conflict("Runtime evidence changed")
    return head


def _facts(paths, plan, journal, rootfd):
    head, expected = _environment_facts(paths, plan, journal, rootfd), plan["git"]
    _read_index(paths.agentic_root, expected["index_sha256"])
    if head != journal["head_identity"]:
        raise _conflict("Git directory or HEAD identity changed")
    git = inspect_git(paths.agentic_root)
    if git["conflicts"] or any(git[key] != expected[key] for key in ("head", "index_sha256")):
        raise _conflict("Git evidence changed")


def _derive(plan, intent, initial_dirs):
    """``(originals, targets, effects)``: the files before and after as ``{path: (bytes, mode)}`` and the steps between."""
    originals = {path: (body_of(item), item["mode"]) for path, item in intent["authored"].items()}
    if any(type(mode) is not int or mode & ~0o777 for _, mode in originals.values()):
        raise _conflict("Special authored file mode is unsupported")
    modes, targets, moves = {}, {}, plan["path_map"]
    for old, destinations in moves.items():
        relative(old)
        if old not in originals or not isinstance(destinations, list) or not destinations:
            raise _conflict("Invalid path mapping")
        for path in map(relative, destinations):
            if path in modes:
                raise _conflict("Duplicate target mapping")
            modes[path] = originals[old][1]
    for path, item in plan["files"].items():
        relative(path)
        body = body_of(item)
        if digest(body) != item["sha256"] or path in originals or path in initial_dirs:
            raise _conflict("Invalid or occupied target: " + path)
        if path not in modes and not path.startswith("user-preferences/"):
            raise _conflict("Unmapped target: " + path)
        targets[path] = body, modes.get(path, 0o644)
    if modes.keys() - targets.keys() or set(moves) != {path for path in originals if path.startswith("packages/")}:
        raise _conflict("Incomplete target mapping")
    if validate_catalog({path: body for path, (body, _) in _final(originals, targets).items()}):
        raise _conflict("Projected catalogue invalid")
    needed = {folder for path in targets for folder in parents(path)}
    if needed & originals.keys():
        raise _conflict("A target parent is an authored file")
    return originals, targets, [
        *({"kind": "mkdir", "path": path} for path in outermost_first(needed - initial_dirs.keys())),
        *({"kind": "publish", "path": path} for path in sorted(targets)),
        *({"kind": "remove", "path": path, "targets": sorted(moves[path])} for path in sorted(moves))]


def _final(originals, targets):
    return {**{path: item for path, item in originals.items() if not path.startswith("packages/")}, **targets}


def outermost_first(folders):
    return sorted(folders, key=lambda path: (path.count("/"), path))


def folders_of(journal):
    return {**journal["initial_dirs"], **journal["created_dirs"]}


def _verify_tree(paths, rootfd, journal, originals, targets):
    """The authored files, when they are exactly those of the journal's step or of its one interrupted effect."""
    _safe_ancestors(paths.agentic_root)
    if not _root_matches(rootfd, paths.agentic_root, journal["root"]):
        raise _conflict("Root directory identity changed")
    step, effects, folders, actual_folders = journal["next_effect"], journal["effects"], folders_of(journal), _directories(rootfd)
    current = effects[step] if step < len(effects) else {"kind": None, "path": None}
    kind, path = current["kind"], current["path"]
    if kind == "mkdir" and path in actual_folders and path not in folders:
        raise _conflict("Ambiguous directory creation without recorded identity: " + path)
    if not file_identity.tree_matches(folders, actual_folders, private_files.stat_folder(rootfd).st_dev):
        raise _conflict("Authored directory set or identity changed")
    files, metadata = _authored(paths.agentic_root)
    actual = {name: (body, metadata[name]["mode"]) for name, body in files.items()}
    done = effects[:step]
    if kind == "publish" and actual.get(path) == targets[path] or kind == "remove" and path not in actual:
        done.append(current)
    expected = dict(originals)
    for effect in done:
        if effect["kind"] == "publish":
            expected[effect["path"]] = targets[effect["path"]]
        elif effect["kind"] == "remove":
            del expected[effect["path"]]
    if actual != expected:
        raise _conflict("Authored files differ from recorded intermediate state")
    return actual


def published_tree(paths, rootfd, journal, originals, targets):
    """``_verify_tree`` of the published layout, whose catalogue must be valid too."""
    authored = _verify_tree(paths, rootfd, journal, originals, targets)
    if validate_catalog({path: body for path, (body, _) in authored.items()}):
        raise _conflict("Published catalogue invalid")
    return authored


def _expected_file(parent, name, expected, path, *, keep_open=False):
    """The stamp of a file that is exactly ``expected`` (bytes, mode), after its descriptor with ``keep_open``; None if absent."""
    try:
        descriptor = private_files.open_read(parent, name, nonblock=True)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _conflict("Cannot safely open expected file: " + path) from exc
    try:
        body, mode = expected
        before, changed = os.fstat(descriptor), _conflict("File bytes changed: " + path)
        if (not stat.S_ISREG(before.st_mode) or private_files.mode_of(before, mask=0o7777) != mode
                or before.st_size != len(body)):
            raise _conflict("File type, mode or size changed: " + path)
        if b"".join(read_chunks(descriptor, len(body), changed)) != body:
            raise changed
        try:
            named = private_files.stat_entry(parent, name)
        except FileNotFoundError as exc:
            raise _conflict("File disappeared during verification: " + path) from exc
        if not stamp(before) == stamp(os.fstat(descriptor)) == stamp(named):
            raise _conflict("File identity changed during verification: " + path)
    except BaseException:
        os.close(descriptor)
        raise
    if keep_open:
        return descriptor, stamp(before)
    os.close(descriptor)
    return stamp(before)


def write_all(descriptor, body, refusal="short write"):
    view = memoryview(body)
    while view:
        count = os.write(descriptor, view)
        if count <= 0:
            raise OSError(refusal)
        view = view[count:]


def make_folder(parent, name):
    """Create a 0755 folder durably, whatever the umask is, and return its identity."""
    private_files.make_folder(parent, name, mode=0o755)
    folder = private_files.open_child_folder(parent, name)
    try:
        private_files.set_private(folder, mode=0o755)
        private_files.sync_folder(folder)
        identity = _identity(private_files.stat_folder(folder))
    finally:
        folder.close()
    private_files.sync_folder(parent)
    return identity


def _publish(folder, name, path, expected):
    if _expected_file(folder, name, expected, path) is not None:
        return
    # Without a name until it is complete: an interruption leaves nothing at the destination to adopt or delete.
    pending = posix_files.anonymous_file(folder)
    try:
        write_all(pending.fd, expected[0])
        private_files.set_private(pending.fd, mode=expected[1])
        private_files.sync_folder(pending.fd)
        posix_files.publish(pending, folder, name)
    finally:
        posix_files.discard(pending)


def _remove(folder, name, path, expected):
    held = _expected_file(folder, name, expected, path, keep_open=True)
    if held is None:
        return
    descriptor, identity = held
    try:
        try:
            named = private_files.stat_entry(folder, name)
        except FileNotFoundError as exc:
            raise _conflict("Source disappeared before removal: " + path) from exc
        if not stamp(named) == stamp(os.fstat(descriptor)) == identity:
            raise _conflict("Source identity changed before removal: " + path)
        private_files.remove_entry(folder, name)
    finally:
        os.close(descriptor)


def _apply_file(rootfd, journal, effect, originals, targets):
    path, folders = effect["path"], folders_of(journal)

    def opened(target, action):
        parent, _, name = target.rpartition("/")
        folder = _open_dir(rootfd, parent, folders)
        try:
            return action(folder, name)
        finally:
            folder.close()

    def finish(folder, name):
        if effect["kind"] == "publish":
            _publish(folder, name, path, targets[path])
        else:
            for target in effect["targets"]:
                if opened(target, lambda parent, final: _expected_file(parent, final, targets[target], target)) is None:
                    raise _conflict("Mapped destination is missing: " + target)
            _remove(folder, name, path, originals[path])
        private_files.sync_folder(folder)

    if effect["kind"] == "mkdir":
        journal["created_dirs"][path] = opened(path, make_folder)
    else:
        opened(path, finish)


@contextmanager
def prepared(paths, plan, attribution):
    """``(intent, history folder)`` of the one incomplete intent, which must be the plan's, under the exclusive lock."""
    normalize_attribution(attribution, trust="host_installer")
    if not sealed_plan(plan):
        raise DomainError("invalid_plan", "A complete prepared layout plan is required")
    _safe_ancestors(paths.agentic_runtime)
    _safe_ancestors(paths.agentic_root)
    with Store(paths.agentic_runtime).lock(exclusive=True, timeout=10):
        intents = incomplete_intents(paths)
        if len(intents) != 1 or (intents[0]["plan"], intents[0]["attribution"]) != (plan, attribution):
            raise _conflict("Matching prepared intent and attribution required")
        yield intents[0], require_private_directory(history_directory(paths))


def journal_path(directory, plan, kind, message, *others):
    """The path of the plan's journal of this kind; a journal of these kinds for another plan refuses with ``message``."""
    for item in directory.iterdir():
        for prefix in (kind, *others):
            if item.name.startswith(prefix + "-") and item.name != f"{prefix}-{plan['plan_digest']}.json":
                raise _conflict(message)
    return directory / f"{kind}-{plan['plan_digest']}.json"


def completed(path, plan, intent):
    """``(journal, originals, targets)`` of the plan's finished relocation."""
    journal = _journal_read(path)
    originals, targets, effects = _derive(plan, intent, journal["initial_dirs"])
    if (journal["phase"] != "files_published" or not _belongs(journal, plan, intent, effects)
            or set(journal["created_dirs"]) != {effect["path"] for effect in effects if effect["kind"] == "mkdir"}):
        raise _conflict("Matching completed relocation required")
    return journal, originals, targets


def _belongs(journal, plan, intent, effects):
    return ((journal["plan_digest"], journal["intent_sha256"], journal["attribution"], journal["effects"])
            == (plan["plan_digest"], intent["receipt_sha256"], intent["attribution"], effects))


def _relocation(paths, plan, intent, path, rootfd):
    """The journal, new or continued, with the files before and after."""
    if os.path.lexists(path):
        journal = _journal_read(path)
        originals, targets, effects = _derive(plan, intent, journal["initial_dirs"])
        if not _belongs(journal, plan, intent, effects):
            raise _conflict("Relocation journal does not match prepared intent")
        if set(journal["created_dirs"]) != {effect["path"] for effect in effects[:journal["next_effect"]] if effect["kind"] == "mkdir"}:
            raise _conflict("Invalid recorded directory identities")
        return journal, originals, targets
    folders = _directories(rootfd)
    originals, targets, effects = _derive(plan, intent, folders)
    gitdir, head = _head_identity(rootfd)
    journal = {"schema_version": 1, "phase": "relocating", "plan_digest": plan["plan_digest"], "intent_sha256": intent["receipt_sha256"],
               "attribution": intent["attribution"], "root": _identity(private_files.stat_folder(rootfd)), "gitdir": gitdir,
               "head_identity": head, "initial_dirs": folders, "created_dirs": {}, "effects": effects, "next_effect": 0}
    _facts(paths, plan, journal, rootfd)
    _verify_tree(paths, rootfd, journal, originals, targets)
    _journal_write(path, journal)
    return journal, originals, targets


def relocate(paths, plan, *, attribution):
    """Publish the prepared layout's files, one journalled effect at a time, or continue where that stopped."""
    with prepared(paths, plan, attribution) as (intent, directory):
        path = journal_path(directory, plan, "relocation", "Another or unknown relocation journal exists")
        rootfd = _open_root(paths.agentic_root)
        try:
            journal, originals, targets = _relocation(paths, plan, intent, path, rootfd)
            effects = journal["effects"]
            _facts(paths, plan, journal, rootfd)
            _verify_tree(paths, rootfd, journal, originals, targets)
            worked = journal["phase"] != "files_published"
            while journal["next_effect"] < len(effects):
                _verify_tree(paths, rootfd, journal, originals, targets)
                _apply_file(rootfd, journal, effects[journal["next_effect"]], originals, targets)
                journal["next_effect"] += 1
                if journal["next_effect"] == len(effects):
                    published_tree(paths, rootfd, journal, originals, targets)
                    _facts(paths, plan, journal, rootfd)
                    journal["phase"] = "files_published"
                _journal_write(path, journal)
        finally:
            rootfd.close()
    files = {name: {"sha256": digest(body), "mode": mode} for name, (body, mode) in _final(originals, targets).items()}
    return {"phase": "files_published", "plan_digest": plan["plan_digest"], "result_sha256": digest(files), "worked": worked}
