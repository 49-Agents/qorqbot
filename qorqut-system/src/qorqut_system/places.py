import sys

if sys.platform == "win32":
    from . import places_windows as _half
else:
    from . import places_unix as _half

__all__ = ["SYSTEMCTL", "SYSTEMCTL_NAME", "SYSTEMD_RUN", "SYSTEMD_RUN_NAME", "channel_path_fits", "channel_path_limit",
           "data_folder", "outside_private_mounts", "require_service_manager", "run_folder", "run_session_host",
           "service_main_pid", "service_manager_available", "service_manager_environment", "session_host_command",
           "session_host_state", "stop_session_host", "temporary_folder"]
globals().update({name: getattr(_half, name) for name in __all__})
