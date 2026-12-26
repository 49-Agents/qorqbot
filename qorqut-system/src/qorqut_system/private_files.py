"""Owner-private files, on the version this system uses.

A folder or file is private when it is a real object of this user, inside a real folder of this user, and holds no
group or other access. A file is writable by nobody else when it is this user's and neither group nor other access may
write it. A folder opened once is passed to the later operations as a ``Folder`` object, so no descriptor number
crosses a function boundary and the Windows version can address the same folder by path.
"""

from __future__ import annotations

import sys

if sys.platform == "win32":
    from .private_files_windows import (DIRECTORY_MODE, FILE_MODE, Folder, _refuse, append_entry, changed_at, clear_read_only, close_on_exec_flag, create_entry, create_file, duplicate_folder, ensure_entry,
        fsync_directory, is_executable, is_mine, is_owner_only_writable, is_private, is_private_and_mine,
        link_entry, list_entries, make_folder, make_folder_path,
        make_link, make_private_directory, make_private_folders, make_temporary_file, make_temporary_folder, mode_of, nonblocking_file_flag, open_child_folder, open_entry, open_folder,
        open_private_file, open_read, owner_of, ownership_of, private_umask, read_at, read_link, read_only_flags, read_private_file,
        remove_entry, remove_folder, remove_tree, rename_entry, rename_entry_exclusive, replace_entry, replace_link,
        reopen_folder, require_private_directory, scan_folder, set_private, stat_entry, stat_folder, sync_folder, sync_tree,
        temporary_file, temporary_folder, user_key, walk_entries,
        write_at, write_private_file)
else:
    from .private_files_unix import (DIRECTORY_MODE, FILE_MODE, Folder, _refuse, append_entry, changed_at, clear_read_only, close_on_exec_flag, create_entry, create_file, duplicate_folder, ensure_entry,
        fsync_directory, is_executable, is_mine, is_owner_only_writable, is_private, is_private_and_mine,
        link_entry, list_entries, make_folder, make_folder_path,
        make_link, make_private_directory, make_private_folders, make_temporary_file, make_temporary_folder, mode_of, nonblocking_file_flag, open_child_folder, open_entry, open_folder,
        open_private_file, open_read, owner_of, ownership_of, private_umask, read_at, read_link, read_only_flags, read_private_file,
        remove_entry, remove_folder, remove_tree, rename_entry, rename_entry_exclusive, replace_entry, replace_link,
        reopen_folder, require_private_directory, scan_folder, set_private, stat_entry, stat_folder, sync_folder, sync_tree,
        temporary_file, temporary_folder, user_key, walk_entries,
        write_at, write_private_file)

__all__ = ["DIRECTORY_MODE", "FILE_MODE", "Folder", "_refuse", "append_entry", "changed_at", "clear_read_only", "close_on_exec_flag", "create_entry", "create_file", "duplicate_folder", "ensure_entry", "fsync_directory", "is_executable", "is_mine", "is_owner_only_writable", "is_private", "is_private_and_mine", "link_entry", "list_entries", "make_folder", "make_folder_path", "make_link", "make_private_directory", "make_private_folders", "make_temporary_file", "make_temporary_folder", "mode_of", "nonblocking_file_flag", "open_child_folder", "open_entry", "open_folder", "open_private_file", "open_read", "owner_of", "ownership_of", "private_umask", "read_at", "read_link", "read_only_flags", "read_private_file", "remove_entry", "remove_folder", "remove_tree", "rename_entry", "rename_entry_exclusive", "reopen_folder", "replace_entry", "replace_link", "require_private_directory", "scan_folder", "set_private", "stat_entry", "stat_folder", "sync_folder", "sync_tree", "temporary_file", "temporary_folder", "user_key", "walk_entries", "write_at", "write_private_file"]
