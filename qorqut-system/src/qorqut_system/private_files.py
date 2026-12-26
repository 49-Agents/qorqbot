import sys

if sys.platform == "win32":
    from . import private_files_windows as _half
else:
    from . import private_files_unix as _half

__all__ = ["DIRECTORY_MODE", "FILE_MODE", "Folder", "_refuse", "append_entry", "changed_at", "clear_read_only", "close_on_exec_flag",
           "create_entry", "create_file", "duplicate_folder", "ensure_entry", "fsync_directory", "is_executable",
           "is_mine", "is_owner_only_writable", "is_private", "is_private_and_mine", "link_entry", "list_entries",
           "make_folder", "make_folder_path", "make_link", "make_private_directory", "make_private_folders",
           "make_temporary_file", "make_temporary_folder", "mode_of", "nonblocking_file_flag", "open_child_folder",
           "open_entry", "open_folder", "open_private_file", "open_read", "owner_of", "ownership_of", "private_umask",
           "read_at", "read_link", "read_only_flags", "read_private_file", "remove_entry", "remove_folder",
           "remove_tree", "rename_entry", "rename_entry_exclusive", "replace_entry", "replace_link",
           "reopen_folder", "require_private_directory", "scan_folder", "set_private", "stat_entry", "stat_folder", "sync_folder",
           "sync_tree", "temporary_file", "temporary_folder", "user_key", "walk_entries", "write_at",
           "write_private_file"]
globals().update({name: getattr(_half, name) for name in __all__})
