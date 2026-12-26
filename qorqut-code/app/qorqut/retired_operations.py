from __future__ import annotations

from collections.abc import Mapping
import logging
import threading
from types import MappingProxyType

# gmail_* became google_gmail_* when the connection became an extension; nothing else was renamed
_GMAIL = ("capabilities_get", "identities_list", "folders_list", "messages_search", "message_get", "thread_get",
    "attachment_get", "receipt_get", "message_update", "folder_create", "folder_update", "folder_delete",
    "draft_create", "draft_update", "send", "reply", "forward")
RETIRED = MappingProxyType({f"gmail_{name}": f"google_gmail_{name}" for name in _GMAIL})
_OLD_OF = MappingProxyType({current: former for former, current in RETIRED.items()})

_CLOUDFLARE = ("cloudflare_zone_token_ensure", "cloudflare_dns_records_ensure", "cloudflare_api_request")
# recorded content sessions only; the core's content_list and content_get stay
_CONTENT = ("content_session_start", "content_sessions_list", "content_session_get", "content_experiences_list",
    "content_session_round_submit", "content_session_complete", "content_session_abandon", "content_session_review",
    "content_session_round_feedback", "content_session_draft_set", "content_session_file_add",
    "content_session_inputs_add", "content_session_message_add", "content_experience_get")
_DELEGATION = ("delegated_assignments_create", "delegated_assignment_get", "delegated_assignments_list",
    "delegated_assignments_control", "delegated_assignments_revise", "delegated_assignment_checkpoint",
    "delegated_assignment_events_claim", "delegated_assignment_event_settle")
_WORKFLOW_SCHEDULES = ("workflow_schedule_set", "workflow_schedule_pause", "workflow_schedule_remove", "workflow_schedules_list",
    "schedules_workflow_set")
_BROADCASTS = ("broadcasts_create", "broadcasts_update", "broadcasts_pause", "broadcasts_resume", "broadcasts_cancel",
    "broadcasts_send_now", "broadcasts_list", "broadcasts_get", "broadcast_recipients")
_TERMINAL_CONTROL = ("agent_terminal_status", "agent_terminal_start", "agent_terminal_restart", "agent_terminal_kill",
    "agent_terminal_ping", "agent_terminal_execute_command", "terminal_command_issue")
_REMINDERS = ("reminders_create", "reminders_get", "reminders_list", "reminders_update", "reminders_snooze", "reminders_dismiss",
    "reminders_cancel", "owner_reminder", "owner_reminders_list")
_ROUTINES = ("routines_list", "routines_get", "routines_preview", "routines_runs", "routines_costs", "routines_create",
    "routines_update", "routines_delete", "routines_pause", "routines_resume", "routines_run", "routines_stop")
_TASK_PLANS = ("tasks_delegate", "tasks_step_done", "tasks_step_add", "tasks_step_skip", "tasks_step_confirm")
_TODO_FOCUS = ("attention_focus_set", "attention_focus_clear", "attention_workflow_context", "attention_workflow_sync",
    "attention_workflow_update")
_DIRECTIVES = ("owner_directive_capture", "owner_directives_list", "instruction_progress_get", "skill_rules_list")
REMOVED = frozenset({*_CLOUDFLARE, *_CONTENT, *_DELEGATION, *_WORKFLOW_SCHEDULES, *_TERMINAL_CONTROL, *_BROADCASTS, *_REMINDERS,
    *_ROUTINES, *_TASK_PLANS, *_TODO_FOCUS, *_DIRECTIVES, "viewbox_place", "agents_create", "brief_submit"})

_LOGGER = logging.getLogger(__name__)
_LOGGED: set[str] = set()
_LOGGED_LOCK = threading.Lock()


def canonical(name):
    return RETIRED.get(name, name)


def old_name(name):
    return _OLD_OF.get(name, name)


def names(name) -> tuple:
    current = canonical(name)
    former = old_name(current)
    return (former, current) if former != current else (name,)


def apply_to(registry) -> tuple:
    """Register the old name of each installed renamed tool; returns those names."""
    installed = {item.name for item in registry.installed()}
    added = tuple(former for former, current in RETIRED.items() if current in installed)
    for former in added:
        registry.add_retired_name(former, RETIRED[former])
    return added


def _knows(registry, name):
    known = getattr(registry, "known", None)
    return callable(known) and known(name)


def translate_overrides(overrides, registry):
    if not isinstance(overrides, Mapping) or RETIRED.keys().isdisjoint(overrides):
        return overrides
    result = {}
    for name, mode in overrides.items():
        current = canonical(name)
        if current != name and _knows(registry, current):
            result.setdefault(current, mode)
        else:
            result[name] = mode
    return result


def with_retired_names(hooks) -> dict:
    return {**hooks, **{former: hooks[current] for former, current in RETIRED.items()
                        if current in hooks and former not in hooks}}


def without_removed(overrides, registry):
    if not isinstance(overrides, Mapping) or REMOVED.isdisjoint(overrides):
        return overrides
    result = {}
    for name, mode in overrides.items():
        if name not in REMOVED or _knows(registry, name):
            result[name] = mode
            continue
        with _LOGGED_LOCK:
            first = name not in _LOGGED
            _LOGGED.add(name)
        if first:
            _LOGGER.warning("An agent profile holds a setting for the removed tool %s; it is ignored", name)
    return result
