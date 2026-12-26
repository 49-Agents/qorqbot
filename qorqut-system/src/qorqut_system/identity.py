"""A saved device number means nothing after a restart, so only live device numbers are compared."""
import os
import sys

if sys.platform == "win32":
    from .private_files_windows import _folder_parent_volume
else:
    from .private_files_unix import _descriptor

__all__ = ["records_match", "matches", "parent_volume", "fd_parent_volume", "tree_matches"]


def records_match(saved, other):
    return (isinstance(saved, dict) and isinstance(other, dict) and saved.keys() == other.keys()
            and all(value == other[key] for key, value in saved.items() if key != "device"))


def matches(saved, current, volume):
    """``volume`` is the live ``st_dev`` of the parent folder."""
    return records_match(saved, current) and current.get("device") == volume


def parent_volume(path):
    return os.stat(os.path.dirname(os.path.abspath(path)), follow_symlinks=False).st_dev


def fd_parent_volume(folder):
    if sys.platform == "win32":
        return _folder_parent_volume(folder)
    return os.stat("..", dir_fd=_descriptor(folder), follow_symlinks=False).st_dev


def tree_matches(saved, live, root_volume):
    """Both map relative paths to identities; each folder must lie on its parent's live volume."""
    if not isinstance(saved, dict) or set(saved) != set(live):
        return False
    for path, current in live.items():
        parent = path.rpartition("/")[0]
        if parent and parent not in live or not matches(saved[path], current,
                                                        live[parent]["device"] if parent else root_volume):
            return False
    return True
