"""Tool names that were renamed keep working where they are stored (``qorqut.retired_operations``).

The Gmail tools were ``gmail_*`` and are ``google_gmail_*`` under the extension contract. One table maps each old name to its
tool. The operation registry resolves an old name to the installed tool (a stored Signoff plan or a call from an agent that names
an old tool runs the tool), a saved agent profile that holds a per-tool override under an old name reads it under the new one,
and an old name is never listed to an agent. Nothing here contacts anything: the descriptors are stand-ins."""
from types import SimpleNamespace as NS
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from qorqut import retired_operations
from qorqut.agents.models import AgentProfile
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import DomainError

OLD = ("gmail_capabilities_get", "gmail_identities_list", "gmail_folders_list", "gmail_messages_search", "gmail_message_get",
       "gmail_thread_get", "gmail_attachment_get", "gmail_receipt_get", "gmail_message_update", "gmail_folder_create",
       "gmail_folder_update", "gmail_folder_delete", "gmail_draft_create", "gmail_draft_update", "gmail_send", "gmail_reply",
       "gmail_forward")
SENDING = ("gmail_send", "gmail_reply", "gmail_forward")


def descriptor(name, *, signoff=False):
    return OperationDescriptor(name, schema(), effect_kind="compound" if signoff else "read", supports_signoff=signoff,
                               scope_kinds=frozenset({"global"}), global_capability="manage_gmail",
                               resolve_namespace=lambda ctx, args: "global", description="A stand-in.",
                               read=None if signoff else (lambda ctx, args, options, uow: {}),
                               prepare=(lambda *args: None) if signoff else None, apply=(lambda *args: None) if signoff else None)


def installed_registry(*, retire=True):
    """A registry with the seventeen Gmail tools under their new names, as the extension's install leaves it."""
    registry = OperationRegistry()
    for old, new in retired_operations.RETIRED.items():
        registry.register(descriptor(new, signoff=old in SENDING))
    if retire:
        retired_operations.apply_to(registry)
    return registry


class TableTest(unittest.TestCase):
    def test_the_table_names_the_seventeen_gmail_tools_and_each_new_name_is_the_old_one_under_google(self):
        self.assertEqual(sorted(retired_operations.RETIRED), sorted(OLD))
        for old, new in retired_operations.RETIRED.items():
            self.assertEqual(new, "google_" + old)
        self.assertEqual(len(set(retired_operations.RETIRED.values())), 17)

    def test_the_table_cannot_be_changed_by_a_caller(self):
        with self.assertRaises(TypeError):
            retired_operations.RETIRED["gmail_send"] = "something_else"

    def test_a_name_is_its_own_canonical_name_unless_the_table_retired_it(self):
        self.assertEqual(retired_operations.canonical("gmail_send"), "google_gmail_send")
        self.assertEqual(retired_operations.canonical("google_gmail_send"), "google_gmail_send")
        self.assertEqual(retired_operations.canonical("settings_get"), "settings_get")
        self.assertEqual(retired_operations.canonical("gmail_account_mutation"), "gmail_account_mutation")

    def test_the_two_names_of_a_tool_are_asked_for_together(self):
        self.assertEqual(retired_operations.names("gmail_send"), ("gmail_send", "google_gmail_send"))
        self.assertEqual(retired_operations.names("google_gmail_send"), ("gmail_send", "google_gmail_send"))
        self.assertEqual(retired_operations.names("settings_get"), ("settings_get",))

    def test_nothing_else_is_renamed(self):
        """The program, the capability and the mail kind keep their names; only the seventeen tools are in the table."""
        for name in ("gmail.account_mutation", "manage_gmail", "gmail"):
            self.assertNotIn(name, retired_operations.RETIRED)
            self.assertNotIn(name, retired_operations.RETIRED.values())


class ApprovedSendTest(unittest.TestCase):
    def test_the_owner_approval_of_a_send_is_looked_for_under_both_names_of_the_tool(self):
        from qorqut.background.approved_send import approved_send_plan
        seen = []

        class Connection:
            def execute(self, sql, params):
                seen.append((sql, params))
                return NS(fetchall=lambda: [])
        with self.assertRaises(DomainError) as denied:
            approved_send_plan({"id": "job-1"}, {}, "gmail_send", NS(connection=Connection()))
        self.assertEqual(denied.exception.code, "forbidden")
        (sql, params), = seen
        self.assertEqual((set(params[:-1]), params[-1]), ({"gmail_send", "google_gmail_send"}, "job-1"))
        self.assertIn("operation_name IN", sql)


class RegistryTest(unittest.TestCase):
    def test_an_old_name_resolves_to_the_installed_tool_and_is_never_listed(self):
        registry = installed_registry()
        for old, new in retired_operations.RETIRED.items():
            self.assertTrue(registry.known(old), old)
            self.assertEqual(registry.canonical_name(old), new)
            self.assertEqual(registry.get(old).name, new)
            self.assertIs(registry.get(old), registry.get(new))
            self.assertEqual(registry.metadata(old), registry.metadata(new))
        listed = {entry.name for entry in registry.entries()} | {item.name for item in registry.installed()}
        self.assertEqual(listed, set(retired_operations.RETIRED.values()))

    def test_an_old_name_runs_the_arguments_check_of_the_tool(self):
        registry = installed_registry()
        self.assertEqual(registry.bind_arguments("gmail_send", {}), registry.bind_arguments("google_gmail_send", {}))

    def test_only_tools_that_are_installed_are_given_an_old_name(self):
        registry = OperationRegistry()
        registry.register(descriptor("google_gmail_send", signoff=True))
        retired_operations.apply_to(registry)
        self.assertTrue(registry.known("gmail_send"))
        self.assertFalse(registry.known("gmail_reply"))
        with self.assertRaises(DomainError) as unknown:
            registry.canonical_name("gmail_reply")
        self.assertEqual(unknown.exception.code, "operation_unavailable")

    def test_without_the_extension_nothing_is_added_and_an_old_name_is_unknown_as_before(self):
        registry = OperationRegistry()
        retired_operations.apply_to(registry)
        self.assertFalse(registry.known("gmail_send"))

    def test_a_retired_name_cannot_take_the_place_of_a_name_the_registry_has(self):
        registry = OperationRegistry()
        registry.register(descriptor("google_gmail_send", signoff=True))
        registry.register(descriptor("gmail_send"))
        with self.assertRaises(ValueError):
            registry.add_retired_name("gmail_send", "google_gmail_send")
        with self.assertRaises(ValueError):
            registry.add_retired_name("gmail_reply", "google_gmail_reply")         # the tool is not installed
        registry.add_retired_name("gmail_reply_old", "google_gmail_send")
        with self.assertRaises(ValueError):
            registry.add_retired_name("gmail_reply_old", "google_gmail_send")      # twice

    def test_a_frozen_registry_takes_no_more_names(self):
        registry = installed_registry(retire=False).freeze()
        with self.assertRaises(ValueError):
            registry.add_retired_name("gmail_send", "google_gmail_send")


class SignoffHooksTest(unittest.TestCase):
    """A Signoff stored under an old name keeps the narrowing and the outcome line its tool's extension gives."""

    @staticmethod
    def rule(context, uow):
        return "manage_gmail" in context.global_capabilities

    @staticmethod
    def outcome(row, uow, *, detail=False):
        return {"kind": "account_email", "stage": "queued", "name": row["operation_name"]}

    def test_each_old_name_gets_the_callable_of_its_tool_and_only_when_the_tool_is_there(self):
        rules = {"google_gmail_send": self.rule, "google_gmail_reply": self.outcome, "other_tool": self.rule}
        mapped = retired_operations.with_retired_names(rules)
        self.assertEqual(set(mapped), {"google_gmail_send", "google_gmail_reply", "other_tool", "gmail_send", "gmail_reply"})
        self.assertIs(mapped["gmail_send"], self.rule)
        self.assertIs(mapped["gmail_reply"], self.outcome)
        self.assertEqual(rules.keys(), {"google_gmail_send", "google_gmail_reply", "other_tool"})     # the given map is not changed
        self.assertEqual(retired_operations.with_retired_names({}), {})
        self.assertEqual(retired_operations.with_retired_names({"gmail_send": self.rule}), {"gmail_send": self.rule})

    def test_a_stored_gmail_send_stays_hidden_from_an_agent_without_the_capability_and_keeps_its_outcome_line(self):
        from qorqut.signoffs.ports import HostExecution, PrivateSignoffVisibility
        visibility = PrivateSignoffVisibility(retired_operations.with_retired_names({"google_gmail_send": self.rule}))

        class Uow:
            def repository(self, name):
                return NS(get=lambda key: None)
        without = NS(principal_kind="agent", principal_id="agent-1", global_capabilities=frozenset())
        holder = NS(principal_kind="agent", principal_id="agent-2", global_capabilities=frozenset({"manage_gmail"}))
        _, hidden = visibility.narrow(without, Uow())
        self.assertIn("gmail_send", hidden)
        self.assertIn("google_gmail_send", hidden)
        _, hidden = visibility.narrow(holder, Uow())
        self.assertNotIn("gmail_send", hidden)
        self.assertNotIn("google_gmail_send", hidden)
        execution = HostExecution(retired_operations.with_retired_names({"google_gmail_send": self.outcome}))
        self.assertEqual(execution.outcome({"operation_name": "gmail_send"}, None)["name"], "gmail_send")
        self.assertEqual(execution.outcome({"operation_name": "google_gmail_send"}, None)["name"], "google_gmail_send")
        self.assertIsNone(execution.outcome({"operation_name": "gmail_reply"}, None))


def profile(overrides):
    return {"schema_version": 2, "agent_id": str(uuid4()), "profile_revision": 1, "name": "ordubashy", "display_name": "Ordubashy",
            "status": "active", "runtime": "claude-code",
            "role": {"id": "ordubashy", "version": "1.0.0", "digest": "sha256:" + "0" * 64},
            "scope": {"kind": "ecosystem", "global_capabilities": []}, "assignment_brief": "Brief.", "plugins": [],
            "tool_policy": {"overrides": overrides}, "presentation": {}, "created_at": "2026-12-01T00:00:00Z"}


class ProfileTest(unittest.TestCase):
    def test_a_saved_profile_with_an_override_under_an_old_name_reads_it_under_the_new_name(self):
        registry = installed_registry()
        read = AgentProfile.from_dict(profile({"gmail_send": "deny", "gmail_message_get": "allow"}), registry, stored=True)
        self.assertEqual(dict(read.data["tool_policy"]["overrides"]),
                         {"google_gmail_send": "deny", "google_gmail_message_get": "allow"})

    def test_a_write_names_the_new_tools_too(self):
        registry = installed_registry()
        written = AgentProfile.from_dict(profile({"gmail_forward": "signoff"}), registry)
        self.assertEqual(dict(written.data["tool_policy"]["overrides"]), {"google_gmail_forward": "signoff"})

    def test_a_mode_under_the_new_name_wins_over_one_under_the_old_name(self):
        registry = installed_registry()
        read = AgentProfile.from_dict(profile({"gmail_send": "allow", "google_gmail_send": "deny"}), registry, stored=True)
        self.assertEqual(dict(read.data["tool_policy"]["overrides"]), {"google_gmail_send": "deny"})

    def test_the_new_names_read_as_they_are(self):
        registry = installed_registry()
        read = AgentProfile.from_dict(profile({"google_gmail_send": "deny"}), registry, stored=True)
        self.assertEqual(dict(read.data["tool_policy"]["overrides"]), {"google_gmail_send": "deny"})

    def test_without_the_tools_installed_an_old_name_is_kept_as_a_deny_and_refused_as_a_grant(self):
        registry = OperationRegistry()
        read = AgentProfile.from_dict(profile({"gmail_send": "deny"}), registry, stored=True)
        self.assertEqual(dict(read.data["tool_policy"]["overrides"]), {"gmail_send": "deny"})
        with self.assertRaises(DomainError):
            AgentProfile.from_dict(profile({"gmail_send": "allow"}), registry, stored=True)

    def test_an_override_that_is_not_a_mode_is_still_refused_after_the_translation(self):
        registry = installed_registry()
        with self.assertRaises(DomainError):
            AgentProfile.from_dict(profile({"gmail_message_get": "signoff"}), registry, stored=True)   # a read cannot be held


CLOUDFLARE = ("cloudflare_zone_token_ensure", "cloudflare_dns_records_ensure", "cloudflare_api_request")
TELEGRAM = ("telegram_send", "telegram_send_file", "telegram_history", "telegram_delivery_get", "telegram_notify",
            "telegram_status", "telegram_delivery_resolve")
DELEGATION = ("delegated_assignments_create", "delegated_assignment_get", "delegated_assignments_list",
              "delegated_assignments_control", "delegated_assignments_revise", "delegated_assignment_checkpoint",
              "delegated_assignment_events_claim", "delegated_assignment_event_settle")
CONTENT = ("content_session_start", "content_sessions_list", "content_session_get", "content_experiences_list",
           "content_session_round_submit", "content_session_complete", "content_session_abandon", "content_session_review",
           "content_session_round_feedback", "content_session_draft_set", "content_session_file_add",
           "content_session_inputs_add", "content_session_message_add", "content_experience_get")
WORKFLOW_SCHEDULES = ("workflow_schedule_set", "workflow_schedule_pause", "workflow_schedule_remove",
                      "workflow_schedules_list", "schedules_workflow_set")
TASK_PLANS = ("tasks_delegate", "tasks_step_done", "tasks_step_add", "tasks_step_skip", "tasks_step_confirm")
TERMINAL_CONTROL = ("agent_terminal_status", "agent_terminal_start", "agent_terminal_restart", "agent_terminal_kill",
                    "agent_terminal_ping", "agent_terminal_execute_command", "terminal_command_issue")


class RemovedTest(unittest.TestCase):
    """The tools of extensions that were taken out of the application: an old profile that still names one is read without it."""

    def setUp(self):
        retired_operations._LOGGED.clear()

    def test_the_table_names_the_tools_of_the_cloudflare_helper_the_content_sessions_and_delegation(self):
        self.assertEqual(sorted(retired_operations.REMOVED), sorted({*CLOUDFLARE, *CONTENT, *DELEGATION, *WORKFLOW_SCHEDULES,
                                                                   *TASK_PLANS, *retired_operations._TODO_FOCUS, *TERMINAL_CONTROL, *retired_operations._BROADCASTS, *retired_operations._REMINDERS, *retired_operations._ROUTINES, *retired_operations._DIRECTIVES, "viewbox_place", "agents_create", "brief_submit"}))
        self.assertFalse(set(TELEGRAM) & retired_operations.REMOVED)

    def test_a_saved_agent_create_override_and_role_default_load_without_the_tool(self):
        from qorqut.catalog.packages import load_package
        from qorqut.composition.catalog import builtin_registry

        registry = builtin_registry()
        self.assertFalse(registry.known("agents_create"))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "BRIEF.md").write_text("Role instructions.\n")
            for mode in ("allow", "signoff", "deny"):
                with self.subTest(mode=mode):
                    (root / "role.yaml").write_text(
                        "schema_version: 1\nid: ordubashy\nversion: 1.0.0\nscope_kinds: [ecosystem]\n"
                        "brief: BRIEF.md\nscope_brief: ecosystem-agent\nskills: []\n"
                        f"default_tool_policy:\n  agents_create: {mode}\n")
                    package = load_package(root, "role.yaml", "role", registry)
                    self.assertIn(b"agents_create", package.files["role.yaml"])
                    self.assertNotIn("agents_create", package.manifest["default_tool_policy"])
                    for stored in (True, False):
                        read = AgentProfile.from_dict(profile({"agents_create": mode}), registry, stored=stored)
                        self.assertEqual(dict(read.data["tool_policy"]["overrides"]), {})

    def test_a_saved_workflow_schedule_override_loads_without_granting_the_replacement(self):
        registry = installed_registry()
        for mode in ("allow", "signoff", "deny"):
            read = AgentProfile.from_dict(profile({"workflow_schedule_set": mode}), registry, stored=True)
            self.assertEqual(dict(read.data["tool_policy"]["overrides"]), {})

    def test_a_saved_brief_override_is_ignored_without_a_replacement(self):
        registry = installed_registry()
        self.assertFalse(registry.known("brief_submit"))
        self.assertNotIn("brief_submit", retired_operations.RETIRED)
        for mode in ("allow", "signoff", "deny"):
            for stored in (True, False):
                read = AgentProfile.from_dict(profile({"brief_submit": mode}), registry, stored=stored)
                self.assertEqual(dict(read.data["tool_policy"]["overrides"]), {})

    def test_older_schedule_upgrades_leave_a_pending_brief_untouched(self):
        from qorqut.migration.session_schedules import _close_removed_cards

        with sqlite3.connect(":memory:") as connection:
            connection.execute("CREATE TABLE signoffs(id TEXT, operation_name TEXT, state TEXT, status_revision INTEGER, "
                               "updated_sequence INTEGER, updated_at TEXT, error_json TEXT, execution_json TEXT)")
            connection.execute("CREATE TABLE change_sequences(name TEXT, value INTEGER)")
            connection.execute("INSERT INTO change_sequences VALUES('signoffs', 10)")
            connection.execute("INSERT INTO signoffs VALUES('brief', 'brief_submit', 'pending', 1, 5, 'then', NULL, '{}')")
            connection.execute("INSERT INTO signoffs VALUES('other', 'workflow_schedule_set', 'pending', 1, 6, 'then', NULL, '{}')")
            before = connection.execute("SELECT * FROM signoffs WHERE id='brief'").fetchone()
            _close_removed_cards(connection)
            self.assertEqual(connection.execute("SELECT * FROM signoffs WHERE id='brief'").fetchone(), before)
            self.assertEqual(connection.execute("SELECT state FROM signoffs WHERE id='other'").fetchone(), ("conflicted",))
            self.assertEqual(connection.execute("SELECT value FROM change_sequences").fetchone(), (11,))

    def test_the_documents_tools_of_the_core_are_not_removed_tools(self):
        for name in ("content_list", "content_get"):
            self.assertNotIn(name, retired_operations.REMOVED)

    def test_a_removed_name_is_not_a_renamed_one(self):
        self.assertFalse(set(retired_operations.REMOVED) & set(retired_operations.RETIRED))

    def test_every_removed_name_is_left_out_of_a_saved_profile_when_it_is_read(self):
        registry = installed_registry()
        overrides = {name: "deny" for name in sorted(retired_operations.REMOVED)}
        overrides["google_gmail_send"] = "deny"
        for stored in (True, False):
            read = AgentProfile.from_dict(profile(dict(overrides)), registry, stored=stored)
            self.assertEqual(dict(read.data["tool_policy"]["overrides"]), {"google_gmail_send": "deny"}, stored)

    def test_a_profile_listed_for_the_owner_leaves_the_removed_name_out(self):
        """Listing agents reads each saved profile through the plain parse, not the stored one."""
        registry = OperationRegistry()
        view = AgentProfile.from_dict(profile({"cloudflare_api_request": "allow"}), registry).to_dict()
        self.assertEqual(view["tool_policy"], {"overrides": {}})

    def test_the_next_write_of_the_profile_does_not_hold_the_removed_name(self):
        registry = installed_registry()
        before = AgentProfile.from_dict(profile({"cloudflare_api_request": "allow", "gmail_send": "deny"}), registry, stored=True)
        written = AgentProfile.from_dict(before.to_dict(), registry)
        self.assertEqual(written.to_dict()["tool_policy"], {"overrides": {"google_gmail_send": "deny"}})

    def test_a_deny_of_a_tool_this_installation_does_not_have_is_kept(self):
        # Denying an absent tool grants nothing: the profile reads, saved or written, and keeps the deny.
        registry = installed_registry()
        for stored in (True, False):
            read = AgentProfile.from_dict(profile({"cloudflare_api_request": "deny", "no_such_tool": "deny"}), registry,
                                          stored=stored)
            self.assertEqual(dict(read.data["tool_policy"]["overrides"]), {"no_such_tool": "deny"})

    def test_granting_any_other_unknown_name_is_still_refused(self):
        registry = installed_registry()
        for stored in (True, False):
            for mode in ("allow", "signoff"):
                with self.assertRaises(DomainError) as refused:
                    AgentProfile.from_dict(profile({"no_such_tool": mode}), registry, stored=stored)
                self.assertIn("no_such_tool", refused.exception.message)

    def test_a_removed_name_that_the_registry_knows_again_is_read_as_it_is(self):
        """A removed tool that comes back (its extension installed again) is an ordinary tool: its override stays."""
        registry = OperationRegistry()
        registry.register(descriptor("cloudflare_api_request"))
        read = AgentProfile.from_dict(profile({"cloudflare_api_request": "deny", "content_session_start": "deny"}),
                                      registry, stored=True)
        self.assertEqual(dict(read.data["tool_policy"]["overrides"]), {"cloudflare_api_request": "deny"})

    def test_a_telegram_tool_is_preserved_whether_or_not_it_is_installed(self):
        registry = OperationRegistry()
        registry.register(descriptor("telegram_send"))
        read = AgentProfile.from_dict(profile({"telegram_send": "deny"}), registry, stored=True)
        self.assertEqual(dict(read.data["tool_policy"]["overrides"]), {"telegram_send": "deny"})
        # Without Telegram the deny grants nothing and is kept, so the profile still reads; a grant is refused.
        absent = AgentProfile.from_dict(profile({"telegram_send": "deny"}), OperationRegistry(), stored=True)
        self.assertEqual(dict(absent.data["tool_policy"]["overrides"]), {"telegram_send": "deny"})
        with self.assertRaises(DomainError):
            AgentProfile.from_dict(profile({"telegram_send": "allow"}), OperationRegistry(), stored=True)

    def test_a_profile_without_a_removed_name_comes_back_as_it_is(self):
        overrides = {"google_gmail_send": "deny"}
        self.assertIs(retired_operations.without_removed(overrides, installed_registry()), overrides)
        self.assertEqual(retired_operations.without_removed({}, installed_registry()), {})

    def test_each_name_is_logged_once_by_name_and_never_with_its_mode(self):
        registry = OperationRegistry()
        with self.assertLogs("qorqut.retired_operations", level="INFO") as logged:
            for _ in range(3):
                AgentProfile.from_dict(profile({"cloudflare_api_request": "allow", "content_session_start": "deny"}), registry, stored=True)
        messages = [record.getMessage() for record in logged.records]
        self.assertEqual(len(messages), 2, messages)
        self.assertTrue(any("cloudflare_api_request" in message for message in messages))
        self.assertTrue(any("content_session_start" in message for message in messages))
        with self.assertNoLogs("qorqut.retired_operations", level="INFO"):
            AgentProfile.from_dict(profile({"cloudflare_api_request": "allow"}), registry, stored=True)

    def test_a_name_that_is_not_removed_logs_nothing(self):
        registry = installed_registry()
        with self.assertNoLogs("qorqut.retired_operations", level="DEBUG"):
            AgentProfile.from_dict(profile({"gmail_send": "deny"}), registry, stored=True)


if __name__ == "__main__":
    unittest.main()
