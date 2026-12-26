import os
import secrets

from qorqut import file_identity
from qorqut_system import private_files

from . import layout_files
from .layout_intent import _conflict, body_of
from .support import parents, relative


def original(intent):
    """The captured authored files, ``{path: (bytes, mode)}``."""
    return {path: (body_of(item), item["mode"]) for path, item in intent["authored"].items()}


def target(intent):
    """The authored files after the update."""
    result = original(intent)
    for change in intent["plan"]["changes"]:
        path = relative(change["path"])
        if change["op"] == "delete":
            result.pop(path, None)
            continue
        mode = change.get("mode", 0o644)
        if type(mode) is not int or mode & ~0o777:
            raise _conflict("Unsupported managed authored mode")
        result[path] = body_of(change), mode
    return result


def required_dirs(intent):
    return {folder for change in intent["plan"]["changes"] if change["op"] != "delete" for folder in parents(change["path"])}


def verify(paths, intent, journal):
    """The present authored files; a changed one may be in its old or its new state, every other one only as captured."""
    initial, final = original(intent), target(intent)
    changed = {change["path"] for change in intent["plan"]["changes"]}
    rootfd = layout_files._open_root(paths.agentic_root)
    try:
        if not layout_files._root_matches(rootfd, paths.agentic_root, journal["root"]):
            raise _conflict("Managed authored root changed")
        if not file_identity.tree_matches(layout_files.folders_of(journal), layout_files._directories(rootfd),
                                          private_files.stat_folder(rootfd).st_dev):
            raise _conflict("Managed authored directories changed")
        found, metadata = layout_files._authored(paths.agentic_root)
    finally:
        rootfd.close()
    current = {path: (body, metadata[path]["mode"]) for path, body in found.items()}
    for path in {*initial, *final, *current}:
        value = current.get(path)
        if value != initial.get(path) and (path not in changed or value != final.get(path)):
            raise _conflict(("Managed changed file has foreign contents: " if path in changed else
                             "Managed preserved authored file changed: ") + path)
    return current


def create_parents(paths, intent, journal, save):
    rootfd = layout_files._open_root(paths.agentic_root)
    try:
        for path in layout_files.outermost_first(required_dirs(intent) - layout_files.folders_of(journal).keys()):
            parent, _, name = path.rpartition("/")
            folder = layout_files._open_dir(rootfd, parent, layout_files.folders_of(journal))
            try:
                journal["created_dirs"][path] = layout_files.make_folder(folder, name)
            finally:
                folder.close()
            save()
    finally:
        rootfd.close()


def _require_original(folder, name, old, path, message):
    if layout_files._expected_file(folder, name, old, path) is None:
        raise _conflict(message + path)


def _write(folder, name, path, old, wanted):
    temporary = ".managed-" + secrets.token_hex(16)
    descriptor = private_files.create_file(folder, temporary)
    try:
        layout_files.write_all(descriptor, wanted[0])
        private_files.set_private(descriptor, mode=wanted[1])
        private_files.sync_folder(descriptor)
    finally:
        os.close(descriptor)
    try:
        if old is None:
            private_files.link_entry(folder, temporary, name)
        else:
            _require_original(folder, name, old, path, "Managed original file disappeared before replacement: ")
            private_files.rename_entry(folder, temporary, name)
    finally:
        private_files.remove_entry(folder, temporary, missing_ok=True)


def _replace(folder, name, path, old, wanted):
    if old is not None:
        _require_original(folder, name, old, path, "Managed original file disappeared: ")
    else:
        try:
            private_files.stat_entry(folder, name)
        except FileNotFoundError:
            pass
        else:
            raise _conflict("Managed target appeared: " + path)
    if wanted is None:
        private_files.remove_entry(folder, name)
    else:
        _write(folder, name, path, old, wanted)
    private_files.sync_folder(folder)


def publish(paths, intent, journal, save, hook):
    """Bring every changed file to its target; ``save()`` persists the journal after each created folder."""
    verify(paths, intent, journal)
    create_parents(paths, intent, journal, save)
    initial, final = original(intent), target(intent)
    rootfd = layout_files._open_root(paths.agentic_root)
    try:
        for change in intent["plan"]["changes"]:
            path = change["path"]
            current, old, wanted = verify(paths, intent, journal).get(path), initial.get(path), final.get(path)
            if current == wanted:
                continue
            if current != old:
                raise _conflict("Managed file changed before publication: " + path)
            parent, _, name = path.rpartition("/")
            folder = layout_files._open_dir(rootfd, parent, layout_files.folders_of(journal))
            try:
                hook("before_file", path=path)
                verify(paths, intent, journal)
                _replace(folder, name, path, old, wanted)
            finally:
                folder.close()
            hook("file", path=path)
    finally:
        rootfd.close()
    if verify(paths, intent, journal) != final:
        raise _conflict("Managed authored publication is incomplete")
