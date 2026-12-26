import sys

if sys.platform == "win32":
    from . import processes_windows as _half
else:
    from . import processes_unix as _half

__all__ = ["CLAUDE_VERSIONED", "OpenFile", "_identified_alive", "ask_to_reload", "boot_id", "boot_id_plain", "cmdline",
           "cmdline_contains", "cmdline_parts", "converse", "cwd", "darwin", "effective_user_id", "environ",
           "environ_strict", "exe", "fields", "fields_as_given", "foreground_group", "identity", "ignore_hangup",
           "is_zombie", "is_zombie_as_given", "kill_pid", "kill_process", "kill_process_group", "machine_id", "main",
           "name", "namespace_id", "namespace_pids", "open_files", "open_flags", "open_links", "output_waiter", "owned",
           "owns_listener", "parent_pid", "pid_identity", "pids", "process_group", "process_token",
           "register_after_fork", "session_id", "start_in_background", "start_token", "stop_identified_process",
           "stop_process_group", "terminate_pid", "terminate_process", "terminate_process_group", "token_alive",
           "uids", "user_id", "wait_for_exit_without_reaping"]
globals().update({name: getattr(_half, name) for name in __all__})
