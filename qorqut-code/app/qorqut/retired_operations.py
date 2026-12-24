"""Tool names that were renamed, and where an old name is still read.

The seventeen Gmail tools were ``gmail_*`` and are ``google_gmail_*`` since the Google connection came under the extension
contract (a tool of an extension starts with the extension's id). A name was stored in many places before the rename: a
Signoff plan that waits for the owner, a job that is queued, an agent's own permission settings, the tool list a running agent
session holds. This table is the one place that says which old name is which tool; each place that reads a stored name asks it.

* ``apply_to`` gives the operation registry the old names of the tools that are installed, so a stored Signoff plan, a queued
  job or a call that names an old tool runs the installed one. An old name is never listed to an agent.
* ``translate_overrides`` reads an agent profile's per-tool settings under the new names.
* ``with_retired_names`` gives an old name the Signoff narrowing and the Signoff outcome of its tool.
* ``names`` gives both names of a tool, for a lookup that must find a record stored under either.

Only these names are in the table. Nothing else was renamed: the program ``gmail.account_mutation``, the capability
``manage_gmail`` and the mail kind ``gmail`` keep their names.

``REMOVED`` is the other kind of retired name: tools no longer part of the application, including the Cloudflare helper,
Content sessions, durable delegation tools, old schedule tools, the capture of owner directives, ``skill_rules_list`` and ``agents_create``. Such a tool has no new name; an agent profile saved before the removal may
still hold a per-tool setting for it, and ``without_removed`` reads the profile without that setting."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import threading
from types import MappingProxyType

_GMAIL = ("capabilities_get", "identities_list", "folders_list", "messages_search", "message_get", "thread_get",
          "attachment_get", "receipt_get", "message_update", "folder_create", "folder_update", "folder_delete",
          "draft_create", "draft_update", "send", "reply", "forward")

RETIRED = MappingProxyType({f"gmail_{name}": f"google_gmail_{name}" for name in _GMAIL})
_OLD_OF = MappingProxyType({new: old for old, new in RETIRED.items()})

_CLOUDFLARE = ("cloudflare_zone_token_ensure", "cloudflare_dns_records_ensure", "cloudflare_api_request")
# The recorded content sessions only: the core's own ``content_list`` and ``content_get`` (documents) are not here.
_CONTENT = ("content_session_start", "content_sessions_list", "content_session_get", "content_experiences_list",
            "content_session_round_submit", "content_session_complete", "content_session_abandon", "content_session_review",
            "content_session_round_feedback", "content_session_draft_set", "content_session_file_add",
            "content_session_inputs_add", "content_session_message_add", "content_experience_get")

# The durable delegation tools (the capability ``manage_delegated_assignments`` is retired with them).
_DELEGATION = ("delegated_assignments_create", "delegated_assignment_get", "delegated_assignments_list",
               "delegated_assignments_control", "delegated_assignments_revise", "delegated_assignment_checkpoint",
               "delegated_assignment_events_claim", "delegated_assignment_event_settle")

# These schedule tools took worker arguments and returned workflow schedules; the session tools have different contracts.
_WORKFLOW_SCHEDULES = ("workflow_schedule_set", "workflow_schedule_pause", "workflow_schedule_remove",
                       "workflow_schedules_list", "schedules_workflow_set")

# Broadcast tools used a different contract from the unified message schedules.
_BROADCASTS = ("broadcasts_create", "broadcasts_update", "broadcasts_pause", "broadcasts_resume", "broadcasts_cancel",
               "broadcasts_send_now", "broadcasts_list", "broadcasts_get", "broadcast_recipients")
_TERMINAL_CONTROL = ("agent_terminal_status", "agent_terminal_start", "agent_terminal_restart", "agent_terminal_kill",
                     "agent_terminal_ping", "agent_terminal_execute_command", "terminal_command_issue")

# Reminder tools: reminders are message schedules (schedules_message_set with shape "reminder").
_REMINDERS = ("reminders_create", "reminders_get", "reminders_list", "reminders_update", "reminders_snooze",
              "reminders_dismiss", "reminders_cancel", "owner_reminder", "owner_reminders_list")

# Routine tools: routines are script schedules (``schedules_script_set``, ``schedules_pause``, ``schedules_remove``, ``schedules_run_now``,
# ``schedules_script_stop``, ``schedules_script_costs``, ``schedules_list``/``schedules_get``/``schedules_history``, ``schedules_preview``).
# The shapes changed, so these are removed, not renamed: no old-name wrapper.
_ROUTINES = ("routines_list", "routines_get", "routines_preview", "routines_runs", "routines_costs", "routines_create",
             "routines_update", "routines_delete", "routines_pause", "routines_resume", "routines_run", "routines_stop")
_TASK_PLANS = ("tasks_delegate", "tasks_step_done", "tasks_step_add", "tasks_step_skip", "tasks_step_confirm")
_TODO_FOCUS = ("attention_focus_set", "attention_focus_clear", "attention_workflow_context",
               "attention_workflow_sync", "attention_workflow_update")

# The capture of the owner's future preferences for a later review, and the read ``preferences_list`` replaced (its answer
# differs, so it is no rename).
_DIRECTIVES = ("owner_directive_capture", "owner_directives_list", "instruction_progress_get", "skill_rules_list")

REMOVED = frozenset({*_CLOUDFLARE, *_CONTENT, *_DELEGATION, *_WORKFLOW_SCHEDULES, *_TERMINAL_CONTROL, *_BROADCASTS, *_REMINDERS, *_ROUTINES,
                     *_TASK_PLANS, *_TODO_FOCUS, *_DIRECTIVES, "viewbox_place", "agents_create", "brief_submit"})
_LOGGER = logging.getLogger(__name__)
_LOGGED: set[str] = set()
_LOGGED_LOCK = threading.Lock()


def canonical(name):
    """The tool ``name`` stands for now: itself, unless the table retired it."""
    return RETIRED.get(name, name)


def old_name(name):
    """The name the tool ``name`` had before it was renamed: itself, when it never was."""
    return _OLD_OF.get(name, name)


def names(name) -> tuple:
    """Every name a record of this tool may be stored under: the old name, then the new one; just ``name`` for any other."""
    new = canonical(name)
    old = old_name(new)
    return (old, new) if old != new else (name,)


def apply_to(registry) -> tuple:
    """Give ``registry`` the old name of each tool of the table that is installed on it; the names added. A tool that is not
    installed (its extension is absent, off or refused) gets none, and its old name stays unknown as it would be."""
    installed = {item.name for item in registry.installed()}
    added = []
    for old, new in RETIRED.items():
        if new in installed:
            registry.add_retired_name(old, new)
            added.append(old)
    return tuple(added)


def translate_overrides(overrides, registry):
    """``overrides`` (a profile's tool name -> mode) with every old name replaced by its tool's, when the registry knows the
    tool. A mode given under the new name wins over one given under the old name. A map that holds no old name comes back as it
    is; a tool the registry does not know keeps its old name, so it is refused as it always was."""
    if not isinstance(overrides, Mapping) or not any(name in RETIRED for name in overrides):
        return overrides
    known = getattr(registry, "known", None)
    result = {}
    for name, mode in overrides.items():
        new = canonical(name)
        if new != name and callable(known) and known(new):
            result.setdefault(new, mode)          # never over a mode already given under the new name
        else:
            result[name] = mode                   # a mode under the new name wins over one under the old name
    return result


def with_retired_names(hooks) -> dict:
    """``hooks`` (a map from tool name to a rule or a reader) with each old name added, holding the callable of its tool, for
    every tool of the table that ``hooks`` has. The given map is not changed."""
    result = dict(hooks)
    for old, new in RETIRED.items():
        if new in hooks and old not in hooks:
            result[old] = hooks[new]
    return result


def without_removed(overrides, registry):
    """``overrides`` (a profile's tool name -> mode) without the name of a removed tool that ``registry`` does not know. Each
    such name is logged once by name, never with its mode. A removed tool that the registry knows again (its extension is
    installed once more) is an ordinary tool and stays; every other name, known or not, is left to the profile check. A map that
    holds no removed name comes back as it is."""
    if not isinstance(overrides, Mapping) or not any(name in REMOVED for name in overrides):
        return overrides
    known = getattr(registry, "known", None)
    result = {}
    for name, mode in overrides.items():
        if name in REMOVED and not (callable(known) and known(name)):
            _log_once(name)
        else:
            result[name] = mode
    return result


def _log_once(name):
    with _LOGGED_LOCK:
        first = name not in _LOGGED
        _LOGGED.add(name)
    if first:
        _LOGGER.warning("An agent profile holds a setting for the removed tool %s; it is ignored", name)
