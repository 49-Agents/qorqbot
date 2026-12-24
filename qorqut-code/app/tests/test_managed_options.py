"""Per-agent launch options and the client table (``managed_runtime/options.py``, ``clients.py``), what the manager puts into a launch
because of them, and the owner-only routes ``GET/POST /api/root/agents/<id>/chat/options`` (``native_chat/launch_options.py``).

Nothing here starts a host or a CLI. The routes run through the real ``HTTPAPI`` dispatch and the real ``native_chat.http.route``
with a stand-in for the Chat facade (as ``test_managed_http.py`` does); without the service extras they are skipped.
"""

from contextlib import contextmanager
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

try:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    SERVICE = True
except ImportError:  # the service extras are not installed
    SERVICE = False

from qorqut.managed_runtime import clients, models, options
from qorqut.managed_runtime import manager as hosts
from qorqut.native_chat.session_work import SessionWork

import test_managed_manager as base

AGENT = base.AGENT
OTHER = base.OTHER
OWNER = "owner-principal"


def profile(runtime):
    return {"agent_id": AGENT, "profile_json": json.dumps({"runtime": runtime})}


def role_profile(role, runtime="claude-code"):
    """A profile row as the registry stores one: the role is ``role.id`` inside ``profile_json``."""
    return {"agent_id": AGENT, "workspace": "/w", "profile_json": json.dumps({"runtime": runtime, "role": {"id": role}})}


class OptionsFile(base.Fixture):
    def test_no_file_is_no_options(self):
        self.assertEqual(options.read(self.paths, AGENT), options.Options())
        self.assertEqual(options.read(None, AGENT), options.Options())
        self.assertEqual(options.read(self.paths, "../escape"), options.Options())
        self.assertFalse((self.paths.runtime / "managed-agents").exists(), "reading creates nothing")

    def test_a_write_is_private_atomic_and_read_back(self):
        written = options.write(self.paths, AGENT, client="codex", model="claude-haiku-4-5", effort="low")
        self.assertEqual(written, options.Options("codex", "claude-haiku-4-5", "low"))
        path = self.paths.runtime / "managed-agents" / AGENT / "options.json"
        self.assertEqual(path, options.options_file(self.paths, AGENT))
        self.assertEqual(json.loads(path.read_text()),
                         {"schema_version": 1, "client": "codex", "model": "claude-haiku-4-5", "effort": "low"})
        self.assertTrue(private_files.is_private(private_files.stat_entry(path.parent, path.name)))
        if sys.platform != "win32":      # a Windows file says private in its access list, not in a mode
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(options.read(self.paths, AGENT), written)
        self.assertEqual(options.read(self.paths, OTHER), options.Options(), "options are per agent")
        self.assertEqual([item.name for item in path.parent.iterdir()], ["options.json"], "no temporary file is left")

    def test_a_change_touches_only_the_named_fields_and_none_clears(self):
        options.write(self.paths, AGENT, client="claude", model="opus", effort="high")
        self.assertEqual(options.write(self.paths, AGENT, model="sonnet"), options.Options("claude", "sonnet", "high"))
        self.assertEqual(options.write(self.paths, AGENT, effort=None), options.Options("claude", "sonnet", None))
        self.assertEqual(options.write(self.paths, AGENT, model="  "), options.Options("claude", None, None), "blank clears")
        self.assertEqual(options.write(self.paths, AGENT), options.Options("claude", None, None))

    def test_the_host_state_files_are_left_alone(self):
        folder = self.paths.runtime / "managed-agents" / AGENT
        folder.mkdir(parents=True, mode=0o700)
        (folder / "host.json").write_text("{}")
        options.write(self.paths, AGENT, model="opus")
        self.assertEqual((folder / "host.json").read_text(), "{}")

    def test_validation(self):
        for changes in ({"client": "gemini"}, {"client": 3}, {"effort": "extreme"}, {"effort": "LOW"}, {"model": "-x"},
                        {"model": "a b"}, {"model": "a;b"}, {"model": "a" * 101}, {"model": 5}, {"model": "x\n"[0] + "é"},
                        {"unknown": "1"}, {"model": "ok", "effort": "bad"}):
            with self.subTest(changes=changes):
                with self.assertRaises(options.OptionsError) as raised:
                    options.write(self.paths, AGENT, **changes)
                self.assertEqual(raised.exception.code, "validation_error")
        self.assertFalse((self.paths.runtime / "managed-agents" / AGENT / "options.json").exists(), "nothing was written")
        for model in ("a" * 100, "claude-haiku-4-5", "claude-opus-4-1-20250805", "opus[1m]", "vendor/model:tag.v1_x"):
            with self.subTest(model=model):
                self.assertEqual(options.write(self.paths, AGENT, model=model).model, model)
        for effort in options.EFFORTS:
            self.assertEqual(options.write(self.paths, AGENT, effort=effort).effort, effort)
        self.assertEqual(options.EFFORTS, ("minimal", "low", "medium", "high", "xhigh", "max", "ultra"))

    def test_a_rejected_change_leaves_what_was_stored(self):
        options.write(self.paths, AGENT, model="opus")
        with self.assertRaises(options.OptionsError):
            options.write(self.paths, AGENT, model="sonnet", effort="bad")
        self.assertEqual(options.read(self.paths, AGENT).model, "opus")

    def test_a_broken_or_foreign_file_is_no_options(self):
        folder = private_files.make_private_directory(self.paths.runtime / "managed-agents" / AGENT, parents=True)
        path = folder / "options.json"
        # Written the way the options writer writes one: the reader accepts a private file and nothing else.
        for text in ("not json", "[]", json.dumps({"schema_version": 2, "client": "codex"}), "x" * 5000):
            private_files.replace_entry(folder, path.name, text.encode("utf-8"))
            self.assertEqual(options.read(self.paths, AGENT), options.Options(), text[:20])
        private_files.replace_entry(folder, path.name, json.dumps(
            {"schema_version": 1, "client": "codex", "model": "-bad", "effort": "low"}).encode("utf-8"))
        self.assertEqual(options.read(self.paths, AGENT), options.Options("codex", None, "low"), "a bad field is dropped, not the rest")
        if sys.platform == "win32":
            from windows_access import let_everyone_read
            let_everyone_read(path)              # what a mode of 0644 means there: the file's readers are its access list
        else:
            path.chmod(0o644)
        self.assertEqual(options.read(self.paths, AGENT), options.Options(), "a file others can read is not ours")


class ModelFamilies(base.Fixture):
    def test_fable_is_a_claude_model_and_never_reaches_codex(self):
        for name in ("fable", "Fable", "fable[1m]"):
            with self.subTest(name=name):
                self.assertEqual(models.family(name), "claude")
                self.assertTrue(models.fits("claude", name))
                self.assertFalse(models.fits("codex", name))
        self.assertEqual(models.SUGGESTIONS["claude"], ("opus", "sonnet", "fable", "haiku"))


class ProfileRole(base.Fixture):
    def test_the_role_is_read_from_the_profile_json_text_or_object(self):
        self.assertEqual(options.profile_role(role_profile("ordubashy")), "ordubashy")
        self.assertEqual(options.profile_role({"profile_json": {"role": {"id": "learning-applier"}}}), "learning-applier")

    def test_a_profile_that_names_no_usable_role_has_none(self):
        for value in (profile("claude-code"), {"profile_json": "not json"}, {"profile_json": json.dumps({"role": "ordubashy"})},
                      {"profile_json": json.dumps({"role": {"id": 5}})}, {"profile_json": json.dumps([1])}, {"role": "ordubashy"},
                      {}, None, "ordubashy"):
            with self.subTest(value=value):
                self.assertIsNone(options.profile_role(value))


class EffectiveClient(base.Fixture):
    def test_a_stored_client_wins(self):
        options.write(self.paths, AGENT, client="codex")
        asked = []
        self.assertEqual(options.effective_client(self.paths, AGENT, profile("claude-code"), lambda c: asked.append(c) or False), "codex")
        self.assertEqual(asked, [], "readiness is not even asked")

    def test_the_profile_runtime_decides_while_its_client_is_ready(self):
        for runtime, expected in (("claude-code", "claude"), ("codex", "codex")):
            self.assertEqual(options.effective_client(self.paths, AGENT, profile(runtime), lambda c: True), expected)

    def test_the_other_client_is_used_when_the_profiles_is_not_ready(self):
        self.assertEqual(options.effective_client(self.paths, AGENT, profile("claude-code"), lambda c: c == "codex"), "codex")
        self.assertEqual(options.effective_client(self.paths, AGENT, profile("codex"), lambda c: c == "claude"), "claude")

    def test_the_profiles_client_when_neither_is_ready(self):
        self.assertEqual(options.effective_client(self.paths, AGENT, profile("codex"), lambda c: False), "codex")
        self.assertEqual(options.effective_client(self.paths, AGENT, profile("claude-code"), lambda c: False), "claude")

    def test_a_profile_without_a_known_runtime_is_claude_and_a_failing_readiness_is_not_ready(self):
        for item in (None, {}, {"agent_id": AGENT}, {"profile_json": "garbage"}, profile("gemini")):
            self.assertEqual(options.effective_client(self.paths, AGENT, item, lambda c: True), "claude")

        def broken(client):
            raise RuntimeError("status unreadable")
        self.assertEqual(options.effective_client(self.paths, AGENT, profile("codex"), broken), "codex")

    def test_the_first_successful_open_makes_the_client_sticky(self):
        self.assertTrue(options.remember(self.paths, AGENT, "codex"))
        self.assertEqual(options.read(self.paths, AGENT).client, "codex")
        self.assertFalse(options.remember(self.paths, AGENT, "claude"), "an agent that has a client keeps it")
        self.assertEqual(options.read(self.paths, AGENT).client, "codex")
        self.assertFalse(options.remember(self.paths, OTHER, "gemini"))
        self.assertEqual(options.read(self.paths, OTHER).client, None)
        # and a CLI becoming ready later does not move it
        self.assertEqual(options.effective_client(self.paths, AGENT, profile("claude-code"), lambda c: True), "codex")

    def test_ready_function_reads_the_status_once(self):
        view = {"claude": {"installed": True, "signed_in": True}, "codex": {"installed": True, "signed_in": False}}
        with mock.patch("qorqut.owner_settings.agent_clients_view", return_value=view) as read:
            ready = options.ready_function()
            self.assertEqual((ready("claude"), ready("codex"), ready("other")), (True, False, False))
        self.assertEqual(read.call_count, 1)
        with mock.patch("qorqut.owner_settings.agent_clients_view", side_effect=RuntimeError("no")):
            self.assertEqual(options.clients_ready(), {"claude": {"ready": False}, "codex": {"ready": False}})


class ClientTable(base.Fixture):
    def test_the_entries(self):
        self.assertEqual(clients.CLIENTS, ("claude", "codex"))
        self.assertEqual((clients.driver("claude"), clients.receipt_client("claude")),
                         ("qorqut.managed_runtime.claude_driver:ClaudeSession", "claude"))
        self.assertEqual((clients.driver("codex"), clients.receipt_client("codex")),
                         ("qorqut.managed_runtime.codex_driver:CodexSession", "codex"))
        # No client has a first message of its own: nothing in the table names a role command.
        for client in clients.CLIENTS:
            self.assertNotIn("role", clients.entry(client))
        self.assertFalse(hasattr(clients, "role_command"))
        self.assertEqual((clients.by_provider("claude"), clients.by_provider("codex"), clients.by_provider("gemini")),
                         ("claude", "codex", None))
        self.assertEqual((clients.runtime_client("claude-code"), clients.runtime_client("codex"), clients.runtime_client(None)),
                         ("claude", "codex", None))
        with self.assertRaises(clients.UnknownClient):
            clients.entry("gemini")

    def test_both_clients_have_a_driver(self):
        self.assertEqual((clients.available("claude"), clients.available("codex"), clients.available("gemini")), (True, True, False))

    def test_prepared_allow_rules_go_on_the_command_line_for_an_untrusted_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(clients.allowed_tool_arguments("claude", folder), [], "no settings file: nothing")
            (Path(folder) / ".claude").mkdir()
            settings = Path(folder) / ".claude/settings.json"
            settings.write_text(json.dumps({"permissions": {"allow": ["mcp__qorqut__a", "Bash(touch x)", 5, "", "-bad"], "deny": ["Bash"]}}))
            self.assertEqual(clients.allowed_tool_arguments("claude", folder), ["--allowedTools", "mcp__qorqut__a", "Bash(touch x)"])
            self.assertEqual(clients.allowed_tool_arguments("codex", folder), [])
            for bad in ("{", "[]", json.dumps({"permissions": {"allow": "x"}}), json.dumps({"permissions": {"allow": []}})):
                settings.write_text(bad)
                self.assertEqual(clients.allowed_tool_arguments("claude", folder), [])

    def test_claude_gets_model_and_effort_flags_only_when_set(self):
        self.assertEqual(clients.launch_arguments("claude", None, None), [])
        self.assertEqual(clients.launch_arguments("claude", "claude-haiku-4-5", None), ["--model", "claude-haiku-4-5"])
        self.assertEqual(clients.launch_arguments("claude", None, "high"), ["--effort", "high"])
        self.assertEqual(clients.launch_arguments("claude", "opus", "xhigh"), ["--model", "opus", "--effort", "xhigh"])
        self.assertEqual(clients.launch_arguments("claude", None, "minimal"), ["--effort", "low"], "the lowest level Claude has")
        self.assertEqual(clients.launch_arguments("codex", "gpt", "high"), ["--model", "gpt", "--effort", "high", "--scoped-permissions"],
                         "Codex takes both, always together, plus its permission mode, through its driver")

    def test_claude_code_starts_each_role_on_its_owner_chosen_model_and_effort(self):
        self.assertEqual(clients.CLAUDE_ROLE_DEFAULTS, {"ordubashy": ("opus", "medium"), "learning-applier": ("fable", "medium"),
                                                        "session": ("sonnet", "high"), "watcher": ("haiku", "medium")})
        for role, expected in (("ordubashy", ("opus", "medium")), ("learning-applier", ("fable", "medium")),
                               ("session", ("sonnet", "high")), ("watcher", ("haiku", "medium")),
                               ("dev", (None, None)), (None, (None, None))):
            with self.subTest(role=role):
                self.assertEqual(clients.role_defaults("claude", role), expected)
                self.assertEqual(clients.role_defaults("codex", role), (None, None), "Codex's own role defaults are not this table")
        self.assertEqual(clients.role_defaults("gemini", "ordubashy"), (None, None))

    def test_a_stored_model_or_effort_wins_over_the_role_default_each_on_its_own(self):
        for stored, expected in (((None, None), ("opus", "medium")), (("sonnet", None), ("sonnet", "medium")),
                                 ((None, "max"), ("opus", "max")), (("claude-haiku-4-5", "low"), ("claude-haiku-4-5", "low"))):
            with self.subTest(stored=stored):
                self.assertEqual(clients.role_launch_choice("claude", "ordubashy", *stored), expected)
        self.assertEqual(clients.role_launch_choice("claude", "dev", None, "low"), (None, "low"))
        self.assertEqual(clients.role_launch_choice("codex", "ordubashy", None, None), (None, None))
        self.assertEqual(clients.role_launch_choice("codex", "ordubashy", "gpt-x", None), ("gpt-x", None))

    def test_the_clients_own_compaction_is_switched_off_only_when_asked_and_only_where_there_is_a_switch(self):
        memory_off = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
        self.assertEqual(clients.launch_environment(clients.CLAUDE), memory_off)
        self.assertEqual(clients.launch_environment(clients.CLAUDE, own_compaction=True), {**memory_off, "DISABLE_AUTO_COMPACT": "1"})
        self.assertEqual(clients.launch_environment(clients.CODEX, own_compaction=True), {})
        clients.launch_environment(clients.CLAUDE, own_compaction=True)["DISABLE_AUTO_COMPACT"] = "0"      # a copy each time
        self.assertEqual(clients.TABLE[clients.CLAUDE]["own_compaction"], {"DISABLE_AUTO_COMPACT": "1"})

    def test_codexs_window_is_raised_only_when_qorqbot_compacts_and_claude_code_gets_no_argument_for_it(self):
        self.assertEqual(clients.own_compaction_arguments(clients.CODEX, True), ["-c", "model_context_window=2000000"])
        self.assertEqual(clients.own_compaction_arguments(clients.CODEX, False), [])
        self.assertEqual(clients.own_compaction_arguments(clients.CODEX), [])
        self.assertEqual(clients.own_compaction_arguments(clients.CLAUDE, True), [])
        clients.own_compaction_arguments(clients.CODEX, True).append("x")                                    # a copy each time
        self.assertEqual(clients.TABLE[clients.CODEX]["own_compaction_arguments"], ["-c", "model_context_window=2000000"])
        self.assertGreater(clients.CODEX_CONTEXT_WINDOW, 1_000_000)

    def test_qorqbot_compacts_the_conversations_of_both_clients_and_of_no_other(self):
        self.assertTrue(clients.compacted_here(clients.CLAUDE))
        self.assertTrue(clients.compacted_here(clients.CODEX))
        for other in ("gemini", None, 3):
            self.assertFalse(clients.compacted_here(other))

    def test_handoff_limits_and_claude_auto_compact_window_give_ordubashy_the_larger_window(self):
        self.assertEqual(clients.HANDOFF_TOKENS, 400_000)
        self.assertEqual(clients.ORDUBASHY_HANDOFF_TOKENS, 520_000)
        self.assertEqual(clients.CLAUDE_COMPACTION_SETTING, {"autoCompactWindow": 460_000})
        self.assertEqual(clients.ORDUBASHY_CLAUDE_COMPACTION_SETTING, {"autoCompactWindow": 580_000})
        self.assertEqual(clients.claude_compaction_setting(), {"autoCompactWindow": 460_000})
        self.assertEqual(clients.claude_compaction_setting(ordubashy=True), {"autoCompactWindow": 580_000})
        clients.claude_compaction_setting(ordubashy=True)["autoCompactWindow"] = 0
        self.assertEqual(clients.ORDUBASHY_CLAUDE_COMPACTION_SETTING, {"autoCompactWindow": 580_000})

    def test_claude_codes_own_memory_is_off_in_every_session_and_codex_gets_nothing(self):
        self.assertEqual(clients.launch_environment(clients.CLAUDE)["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")
        self.assertEqual(clients.launch_environment(clients.CODEX), {})
        clients.launch_environment(clients.CLAUDE)["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "0"                # a copy each time
        self.assertEqual(clients.TABLE[clients.CLAUDE]["always"],
                         {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"})
        self.assertEqual(clients.CLAUDE_CONNECTORS_SETTING, {"disableClaudeAiConnectors": True})
        self.assertEqual(clients.CLAUDE_MEMORY_SETTING, {"autoMemoryEnabled": False})

    def test_codexs_own_memory_is_off_and_it_reads_the_whole_instruction_file_in_every_session_on_its_command_line(self):
        self.assertEqual(clients.always_arguments(clients.CODEX), ["-c", "features.memories=false", "-c", "features.apps=false", "-c", "project_doc_max_bytes=1048576"])
        self.assertEqual(clients.always_arguments(clients.CLAUDE), [])
        clients.always_arguments(clients.CODEX).append("x")                                                  # a copy each time
        self.assertEqual(clients.TABLE[clients.CODEX]["always_arguments"], ["-c", "features.memories=false", "-c", "features.apps=false", "-c", "project_doc_max_bytes=1048576"])

    def test_claude_code_is_asked_for_thinking_summaries_unless_the_installation_says_no_and_codex_never(self):
        self.assertEqual(clients.thinking_arguments(clients.CLAUDE, {}), ["--thinking-display", "summarized"])
        self.assertEqual(clients.thinking_arguments(clients.CLAUDE, {"QORQUT_SHOW_THINKING_SUMMARIES": " TRUE "}),
                         ["--thinking-display", "summarized"])
        self.assertEqual(clients.thinking_arguments(clients.CLAUDE, {"QORQUT_SHOW_THINKING_SUMMARIES": "false"}), [])
        self.assertEqual(clients.thinking_arguments(clients.CODEX, {}), [])
        with self.assertRaises(DomainError) as raised:
            clients.thinking_arguments(clients.CLAUDE, {"QORQUT_SHOW_THINKING_SUMMARIES": "flase"})
        self.assertEqual(raised.exception.code, "invalid_configuration")

    def test_permission_mode_fails_closed(self):
        workspace = self.base / "ws"
        (workspace / ".qorqut").mkdir(parents=True)
        settings = workspace / ".qorqut" / "claude-launch-settings.json"
        self.assertEqual(clients.permission_mode("claude", workspace), "deny", "no file")
        for text, expected in ((json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}), "bypass"),
                               (json.dumps({"permissions": {"defaultMode": "dontAsk"}}), "deny"),
                               (json.dumps({"permissions": {"defaultMode": "BYPASSPERMISSIONS"}}), "deny"),
                               (json.dumps({"permissions": {}}), "deny"), (json.dumps({"permissions": 1}), "deny"),
                               (json.dumps({}), "deny"), ("[]", "deny"), ("not json", "deny"), ("", "deny")):
            settings.write_text(text)
            self.assertEqual(clients.permission_mode("claude", workspace), expected, text)
        self.assertEqual(clients.permission_mode("codex", workspace), "deny", "no Codex config")
        (workspace / ".codex").mkdir()
        config = workspace / ".codex" / "config.toml"
        for text, expected in (('default_permissions = ":danger-full-access"\n', "bypass"), ('default_permissions = "workspace"\n', "deny"),
                               ("", "deny"), ("not = toml = at all", "deny")):
            config.write_text(text)
            self.assertEqual(clients.permission_mode("codex", workspace), expected, text)
        self.assertEqual(clients.permission_mode("gemini", workspace), "deny")


class ManagerLaunch(base.ManagerFixture):
    def open(self, **options_):
        if options_:
            options.write(self.paths, AGENT, **options_)
        return self.manager.ensure_open(base.PROFILE, 30)

    def spec(self):
        return self.launcher.started[0][1]

    def test_without_options_the_launch_is_what_it_always_was(self):
        self.open()
        spec = self.spec()
        self.assertEqual(spec["args"], ["--settings", str(self.workspace / ".qorqut/claude-launch-settings.json"), "--thinking-display", "summarized"])
        self.assertEqual((spec["client"], spec["driver"], spec["permission_mode"]),
                         ("claude", "qorqut.managed_runtime.claude_driver:ClaudeSession", "deny"))
        self.assertNotIn("send_role", spec)
        self.assertEqual((spec["model"], spec["effort"]), (None, None))

    def test_allow_rules_of_the_prepared_settings_reach_the_command_line(self):
        (self.workspace / ".claude").mkdir()
        (self.workspace / ".claude/settings.json").write_text(json.dumps({"permissions": {"allow": ["mcp__qorqut__a"]}}))
        self.open(model="opus")
        self.assertEqual(self.spec()["args"], ["--settings", str(self.workspace / ".qorqut/claude-launch-settings.json"), "--thinking-display", "summarized",
                                               "--allowedTools", "mcp__qorqut__a", "--model", "opus"])

    def test_model_and_effort_reach_the_command_line(self):
        self.open(model="claude-haiku-4-5", effort="low")
        spec = self.spec()
        self.assertEqual(spec["args"], ["--settings", str(self.workspace / ".qorqut/claude-launch-settings.json"), "--thinking-display", "summarized",
                                        "--model", "claude-haiku-4-5", "--effort", "low"])
        self.assertEqual((spec["model"], spec["effort"]), ("claude-haiku-4-5", "low"))

    def test_only_one_of_them(self):
        self.open(effort="max")
        self.assertEqual(self.spec()["args"][-2:], ["--effort", "max"])
        self.assertNotIn("--model", self.spec()["args"])

    def test_a_stored_model_of_the_other_client_is_not_passed_to_the_client(self):
        # An older stored mismatch must never make a session fail to open: the client starts on its own default model.
        self.open(client="codex", model="haiku", effort="high")
        spec = self.spec()
        self.assertEqual(spec["model"], None)
        self.assertNotIn("haiku", spec["args"])
        self.assertEqual(options.read(self.paths, AGENT).model, "haiku", "what is stored is the owner's to change")

    def open_role(self, role, **options_):
        """Open the agent as a profile that holds ``role``; the launch it made is the last one recorded."""
        if options_:
            options.write(self.paths, AGENT, **options_)
        self.launcher.inspections.clear()
        self.manager.ensure_open(role_profile(role), 30)
        return self.launcher.started[-1][1]

    def test_a_fresh_agent_of_each_role_starts_on_its_role_default(self):
        settings = ["--settings", str(self.workspace / ".qorqut/claude-launch-settings.json"), "--thinking-display", "summarized"]
        for role, model, effort in (("ordubashy", "opus", "medium"), ("learning-applier", "fable", "medium")):
            with self.subTest(role=role):
                spec = self.open_role(role)
                self.assertEqual(spec["args"], settings + ["--model", model, "--effort", effort])
                self.assertEqual((spec["client"], spec["model"], spec["effort"]), ("claude", model, effort))
                self.assertEqual(options.read(self.paths, AGENT).model, None, "a default is never stored")

    def test_a_stored_model_or_effort_wins_over_the_role_default_each_on_its_own(self):
        for chosen, expected in (({"model": "sonnet"}, ["--model", "sonnet", "--effort", "medium"]),
                                 ({"effort": "xhigh"}, ["--model", "opus", "--effort", "xhigh"]),
                                 ({"model": "sonnet", "effort": "low"}, ["--model", "sonnet", "--effort", "low"])):
            with self.subTest(chosen=chosen):
                spec = self.open_role("ordubashy", **chosen)
                self.assertEqual(spec["args"][-4:], expected)
                self.assertEqual((spec["model"], spec["effort"]), (expected[1], expected[3]))
            options.write(self.paths, AGENT, model=None, effort=None)

    def test_a_stored_model_of_the_other_client_leaves_the_role_default_to_apply(self):
        spec = self.open_role("ordubashy", client="claude", model="gpt-6-luna")
        self.assertEqual(spec["args"][-4:], ["--model", "opus", "--effort", "medium"])
        self.assertEqual(options.read(self.paths, AGENT).model, "gpt-6-luna", "what is stored is the owner's to change")

    def test_a_stored_fable_is_not_passed_to_a_codex_launch(self):
        spec = self.open_role("ordubashy", client="codex", model="fable")
        self.assertEqual(spec["client"], "codex")
        self.assertIsNone(spec["model"])
        self.assertNotIn("fable", spec["args"])
        self.assertEqual(options.read(self.paths, AGENT).model, "fable", "what is stored is the owner's to change")

    def test_a_role_without_a_default_and_an_agent_without_a_role_start_on_the_clients_own(self):
        for role in ("dev", "someone-else"):
            with self.subTest(role=role):
                spec = self.open_role(role)
                self.assertNotIn("--model", spec["args"])
                self.assertNotIn("--effort", spec["args"])
                self.assertEqual((spec["model"], spec["effort"]), (None, None))
        self.assertEqual(self.open_role("dev", effort="max")["args"][-2:], ["--effort", "max"], "a stored choice still applies")

    def test_codex_gets_no_role_default(self):
        for chosen, expected in (({"client": "codex"}, ["--scoped-permissions"]),
                                 ({"client": "codex", "model": "gpt-x", "effort": "high"},
                                  ["--model", "gpt-x", "--effort", "high", "--scoped-permissions"])):
            with self.subTest(chosen=chosen):
                options.write(self.paths, AGENT, model=None, effort=None)
                spec = self.open_role("ordubashy", **chosen)
                self.assertEqual(spec["client"], "codex")
                self.assertEqual(spec["args"][-len(expected):], expected)
                self.assertNotIn("opus", spec["args"])
                self.assertNotIn("medium", spec["args"])

    def test_the_client_is_started_with_the_owners_search_path_too(self):
        with mock.patch.object(hosts.agent_cli_launch, "search_environment", lambda env=None: {"PATH": "/owner/node/bin:/usr/bin"}):
            self.open()
        self.assertEqual(self.spec()["env"]["PATH"], "/owner/node/bin:/usr/bin")

    def test_a_self_contained_installation_puts_its_shipped_programs_before_the_owners(self):
        shipped = self.base / "folder" / "runtime" / "native" / "bin"
        shipped.mkdir(parents=True)
        with mock.patch.object(hosts.agent_cli_launch, "search_environment", lambda env=None: {"PATH": "/owner/node/bin:/usr/bin"}), \
                mock.patch.dict(os.environ, {"QORQUT_FOLDER_ROOT": str(self.base / "folder")}):
            self.open()
        self.assertEqual(self.spec()["env"]["PATH"], f"{shipped}{os.pathsep}/owner/node/bin:/usr/bin",
                         "the computer's own git comes after")

    def test_the_hosts_permission_mode_comes_from_the_prepared_settings(self):
        (self.workspace / ".qorqut" / "claude-launch-settings.json").write_text(
            json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}))
        self.open()
        self.assertEqual(self.spec()["permission_mode"], "bypass")

    def test_a_resumed_session_is_launched_on_its_own_id_and_with_no_role_command(self):
        self.resume = base.SESSION
        self.open()
        self.assertEqual(self.spec()["resume_session_id"], base.SESSION)
        self.assertNotIn("send_role", self.spec())

    def test_the_first_successful_open_stores_the_client_used(self):
        self.assertIsNone(options.read(self.paths, AGENT).client)
        self.open()
        self.assertEqual(options.read(self.paths, AGENT).client, "claude")

    def test_an_open_that_fails_stores_nothing(self):
        self.launcher.start_error = base.LaunchError("host_did_not_start")
        with self.assertRaises(hosts.ManagedError):
            self.open()
        self.assertIsNone(options.read(self.paths, AGENT).client)

    def test_readiness_picks_the_client_of_an_agent_with_none_stored(self):
        manager = hosts.ManagedRuntime(self.runtime, launcher=self.launcher, prepare=self.manager._prepare_override, resume=lambda a: None,
                                       executable=str(self.cli), clock=lambda: self.now[0], sleep=self.advance,
                                       ready=lambda client: client == "codex")
        self.assertEqual(manager.client_for(profile("claude-code")), "codex")
        manager.ensure_open(profile("claude-code"), 30)
        self.assertEqual(self.spec()["client"], "codex")
        self.assertEqual(options.read(self.paths, AGENT).client, "codex")

    def test_with_a_driver_the_codex_entry_launches_codex_pieces(self):
        options.write(self.paths, AGENT, client="codex", model="gpt-x", effort="high")
        with mock.patch.object(hosts.ManagedRuntime, "_resume_id", return_value=None) as resume:
            self.manager.ensure_open(base.PROFILE, 30)
        spec = self.spec()
        self.assertEqual((spec["client"], spec["driver"], spec["model"], spec["effort"]),
                         ("codex", "qorqut.managed_runtime.codex_driver:CodexSession", "gpt-x", "high"))
        self.assertNotIn("send_role", spec)
        self.assertEqual(spec["permission_mode"], "deny")
        self.assertEqual(spec["args"], ["-c", "features.memories=false", "-c", "features.apps=false", "-c", "project_doc_max_bytes=1048576", "--model", "gpt-x", "--effort", "high", "--scoped-permissions"])
        self.assertEqual(spec["ready_seconds"], 0)
        self.assertEqual(resume.call_args.args[-1], "codex")

    def test_a_codex_session_whose_conversation_qorqbot_compacts_gets_the_raised_window_on_its_command_line(self):
        options.write(self.paths, AGENT, client="codex", model="gpt-x", effort="high")
        asked = []
        self.runtime.compaction = SimpleNamespace(replaces_client=lambda agent_id: asked.append(agent_id) or self.own)
        for self.own, window in ((True, ["-c", "model_context_window=2000000"]), (False, [])):
            self.launcher.inspections.pop(AGENT, None)
            with mock.patch.object(hosts.ManagedRuntime, "_resume_id", return_value=None):
                self.manager.ensure_open(base.PROFILE, 30)
            spec = self.launcher.started[-1][1]
            self.assertEqual(spec["args"], ["-c", "features.memories=false", "-c", "features.apps=false", "-c", "project_doc_max_bytes=1048576", *window, "--model", "gpt-x", "--effort", "high",
                                            "--scoped-permissions"])
            self.assertNotIn("DISABLE_AUTO_COMPACT", spec["env"])
        self.assertEqual(asked, [AGENT] * 2)                 # asked once per start

    def test_codex_always_gets_model_and_effort_together_from_the_prepared_config(self):
        (self.workspace / ".codex").mkdir()
        (self.workspace / ".codex/config.toml").write_text(
            'model = "gpt-5.5"\nmodel_reasoning_effort = "high"\ndefault_permissions = ":danger-full-access"\n')
        for chosen, expected in (({}, ["--model", "gpt-5.5", "--effort", "high"]),
                                 ({"model": "gpt-x"}, ["--model", "gpt-x", "--effort", "high"]),
                                 ({"effort": "low"}, ["--model", "gpt-5.5", "--effort", "low"])):
            with self.subTest(chosen=chosen):
                self.assertEqual(clients.launch_arguments("codex", chosen.get("model"), chosen.get("effort"), self.workspace),
                                 expected + ["--bypass-permissions"])
        self.assertEqual(clients.launch_arguments("codex", None, None, self.base / "nothing"), ["--scoped-permissions"],
                         "no prepared config and nothing chosen: the driver's own defaults, never half of a pair")

    def test_a_codex_agent_opens_through_the_client_table_with_the_bypass_of_its_prepared_mode(self):
        (self.workspace / ".codex").mkdir()
        (self.workspace / ".codex/config.toml").write_text('default_permissions = ":danger-full-access"\n')
        self.open(client="codex")
        spec = self.spec()
        self.assertEqual((spec["client"], spec["permission_mode"]), ("codex", "bypass"))
        self.assertNotIn("send_role", spec)
        self.assertIn("--bypass-permissions", spec["args"])
        self.assertNotIn("--settings", spec["args"], "the Claude settings file is a Claude flag")

    def test_the_clients_own_home_folders_reach_the_launch_environment(self):
        with mock.patch.dict(os.environ, {"CODEX_HOME": "/scratch/codex-home", "CLAUDE_CONFIG_DIR": "/scratch/claude-config"}):
            self.open()
        env = self.spec()["env"]
        self.assertEqual((env["CODEX_HOME"], env["CLAUDE_CONFIG_DIR"]), ("/scratch/codex-home", "/scratch/claude-config"))

    def test_the_client_runs_with_the_owners_own_environment_not_the_services(self):
        # A folder or Mac installation: the service has its own HOME and an explicit CLAUDE_CONFIG_DIR, and the launcher
        # recorded what the owner's own command line had. The client gets the owner's: on a Mac an explicit CLAUDE_CONFIG_DIR
        # would make Claude Code read another Keychain item than the one the setup screen reads and the sign-in writes.
        owner_bin = "/Users/owner/bin" if sys.platform != "win32" else "C:/Users/owner/bin"   # a PATH entry needs a drive there
        native = {"HOME": "/Users/owner", "CLAUDE_CONFIG_DIR": None, "CODEX_HOME": None, "XDG_CONFIG_HOME": None,
                  "TMPDIR": "/var/owner-tmp", "PATH": owner_bin, "GIT_CONFIG_GLOBAL": None, "bad": 7}
        service = {"HOME": "/app/instance/home", "CLAUDE_CONFIG_DIR": "/Users/owner/.claude", "CODEX_HOME": "/Users/owner/.codex",
                   "XDG_CONFIG_HOME": "/app/instance/home/config", "GIT_CONFIG_GLOBAL": os.devnull,
                   "QORQUT_NATIVE_USER_ENV": json.dumps(native)}
        with mock.patch.dict(os.environ, service):
            self.open()
        env = self.spec()["env"]
        self.assertEqual((env["HOME"], env["TMPDIR"]), ("/Users/owner", "/var/owner-tmp"))
        for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL"):
            self.assertIn(name, env)
            self.assertIsNone(env[name], name + " is removed in the client, as the owner had it unset")
        self.assertNotIn("bad", env)
        self.assertIsInstance(env["PATH"], str)
        self.assertIn(owner_bin, env["PATH"].split(os.pathsep), "the owner's PATH is searched, after the session's own")

    def test_a_folder_the_owner_set_themselves_is_kept_and_settings_win(self):
        native = {"HOME": "/Users/owner", "CLAUDE_CONFIG_DIR": "/Volumes/work/claude", "TMPDIR": "/var/owner-tmp"}
        prepared = self.manager._prepare_override

        def with_settings(agent_id):
            result = prepared(agent_id)
            return {**result, "env": {**result["env"], "TMPDIR": "/from/settings"}}
        self.manager._prepare_override = with_settings
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/Volumes/work/claude", "QORQUT_NATIVE_USER_ENV": json.dumps(native)}):
            self.open()
        env = self.spec()["env"]
        self.assertEqual((env["CLAUDE_CONFIG_DIR"], env["HOME"], env["TMPDIR"]), ("/Volumes/work/claude", "/Users/owner", "/from/settings"))

    def test_every_supported_role_opens_alike(self):
        # Ordubashy, a global worker, the learning applier: the manager does not ask the role. What differs is what the prepared
        # workspace says: bypass, or deny (and the allowed tools on the command line).
        for role, mode_text, expected in (("ordubashy", "bypassPermissions", "bypass"), ("session", "dontAsk", "deny"),
                                          ("learning-applier", "dontAsk", "deny")):
            with self.subTest(role=role):
                self.launcher.started.clear()
                self.launcher.inspections.clear()
                (self.workspace / ".qorqut" / "claude-launch-settings.json").write_text(
                    json.dumps({"permissions": {"defaultMode": mode_text}}))
                self.manager.ensure_open({"agent_id": AGENT, "workspace": "/w", "role": role}, 30)
                self.assertEqual(self.spec()["permission_mode"], expected)

    def test_the_host_record_names_its_client_and_identity_follows_it(self):
        self.assertEqual(hosts.identity_of(AGENT, {"client": "codex"})["provider"], "codex")
        self.assertEqual(hosts.identity_of(AGENT, {})["provider"], "claude")
        self.assertEqual(hosts.identity_of(AGENT, {"client": "gemini"})["provider"], "claude")
        found = base.verified()
        found.agent_client = "codex"
        self.assertEqual(hosts.ManagedRuntime._record(found)["client"], "codex")


class ResumeByClient(base.Fixture):
    def test_a_conversation_of_another_client_is_not_resumed(self):
        capture = {"transcript_path": __file__, "receipt_id": 1, "captured_length": 1}

        @contextmanager
        def reading():
            yield SimpleNamespace(connection=object())
        runtime = SimpleNamespace(paths=self.paths, database=SimpleNamespace(read=lambda: reading()))
        manager = hosts.ManagedRuntime(runtime, ready=lambda c: True)
        chosen = SimpleNamespace(provider="codex", conversation_id=base.SESSION)
        with mock.patch("qorqut.native_chat.selection.selected", return_value=chosen), \
                mock.patch("qorqut.native_chat.store.get_capture", return_value=capture):
            self.assertIsNone(manager._resume_id(AGENT, False, "claude"))
            chosen.provider = "claude"
            self.assertEqual(manager._resume_id(AGENT, False, "claude"), base.SESSION)
            self.assertIsNone(manager._resume_id(AGENT, False, "codex"), "a Claude conversation is not resumed by Codex")
            chosen.provider = "codex"
            self.assertEqual(manager._resume_id(AGENT, False, "codex"), base.SESSION, "a Codex thread id is resumed by Codex")


# ----- the routes -----------------------------------------------------------------------------------------------------

class FakeManaged:
    def __init__(self):
        self.open = False
        self.held = 0

    def handle(self, agent_id):
        return SimpleNamespace(state="ready") if self.open else None

    @contextmanager
    def hold(self, agent_id, timeout=5.0):
        self.held += 1
        yield


class FakeChat:
    def __init__(self, paths):
        self.managed = FakeManaged()
        self.principal = OWNER
        self.agent = AGENT
        self.owner_ok = True
        self.role = None

        @contextmanager
        def read():
            yield SimpleNamespace()
        self.database = SimpleNamespace(read=read)
        self.paths = paths
        self.session_work = SessionWork()

    def _target(self, uow, principal_id, agent_id):
        if principal_id != OWNER or not self.owner_ok:
            raise DomainError("forbidden", "Agent chat is for the installation owner")
        if agent_id != self.agent:
            raise DomainError("not_found", "Select an active registered agent")
        return role_profile(self.role) if self.role else profile("claude-code")


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class Routes(base.Fixture):
    def setUp(self):
        super().setUp()
        from qorqut.transport.http import HTTPAPI
        self.principal = OWNER
        self.chat = FakeChat(self.paths)
        self.ready = {"claude": True, "codex": False}
        patcher = mock.patch.object(options, "clients_ready", lambda environ=None, run=None: {
            name: {"ready": value} for name, value in self.ready.items()})
        patcher.start()
        self.addCleanup(patcher.stop)

        @contextmanager
        def read():
            repository = SimpleNamespace(get=lambda name: {"owner_principal_id": self.principal})
            yield SimpleNamespace(repository=lambda name, **options_: repository)

        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = SimpleNamespace(database=SimpleNamespace(read=read), require_authority=lambda: None, native_chat=self.chat,
                                      paths=self.paths)
        api.authentication = SimpleNamespace(installation_owner=lambda: (SimpleNamespace(id=self.principal, display_name="Owner"),))
        api.origins = SimpleNamespace(validate=lambda request, mutation=False: None)
        api.statuses, api.owner_routes = {}, {}
        api.route_counters = SimpleNamespace(record=lambda *args, **options_: None)
        api.context = lambda actor, slug=None, owner=False: (SimpleNamespace(principal_kind="human", principal_id=self.principal), None)

        async def handler(request):
            return await api(request)
        self.client = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])]))
        self.addCleanup(self.client.close)

    url = f"/api/root/agents/{AGENT}/chat/options"

    def get(self, headers=None, agent=AGENT):
        return self.client.get(f"/api/root/agents/{agent}/chat/options", headers=headers or {})

    def post(self, body, headers=None, agent=AGENT):
        return self.client.post(f"/api/root/agents/{agent}/chat/options", content=body if isinstance(body, str) else json.dumps(body),
                                headers={"Content-Type": "application/json", **(headers or {})})

    def test_the_view_of_an_agent_with_nothing_set(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertEqual(response.json()["data"], {
            "client": None, "model": None, "effort": None, "default_model": None, "default_effort": None,
            "effective_client": "claude", "model_fits": True,
            "clients": {"claude": {"ready": True}, "codex": {"ready": False}},
            "suggestions": {"claude": ["opus", "sonnet", "fable", "haiku"], "codex": ["gpt-6-luna"]}, "session_open": False, "applied": False})
        self.assertFalse((self.paths.runtime / "managed-agents").exists(), "a read writes nothing")

    def test_the_view_reports_the_default_that_applies_when_nothing_is_stored(self):
        for role, model, effort in (("ordubashy", "opus", "medium"), ("learning-applier", "fable", "medium"),
                                    ("session", "sonnet", "high"), ("dev", None, None)):
            with self.subTest(role=role):
                self.chat.role = role
                data = self.get().json()["data"]
                self.assertEqual((data["model"], data["effort"]), (None, None))
                self.assertEqual((data["default_model"], data["default_effort"]), (model, effort))
        self.assertFalse((self.paths.runtime / "managed-agents").exists(), "a read writes nothing")

    def test_a_stored_choice_is_reported_beside_the_default_it_replaces(self):
        self.chat.role = "ordubashy"
        data = self.post({"model": "sonnet", "effort": "high"}).json()["data"]
        self.assertEqual((data["model"], data["effort"], data["default_model"], data["default_effort"]),
                         ("sonnet", "high", "opus", "medium"))
        self.assertEqual(options.read(self.paths, AGENT), options.Options(None, "sonnet", "high"), "the default is never stored")

    def test_an_agent_whose_client_is_codex_reports_the_codex_role_default_and_a_worker_the_one_of_ordubashy(self):
        from qorqut.bootstrap import codex_config
        for role, expected in (("ordubashy", codex_config.ROLE_MODEL_DEFAULTS["ordubashy"]),
                               ("learning-applier", codex_config.ROLE_MODEL_DEFAULTS["learning-applier"]),
                               ("session", codex_config.ROLE_MODEL_DEFAULTS["ordubashy"]), ("dev", (None, None))):
            with self.subTest(role=role):
                self.chat.role = role
                data = self.post({"client": "codex"}).json()["data"]
                self.assertEqual((data["effective_client"], data["default_model"], data["default_effort"]), ("codex", *expected))
        self.chat.role = "ordubashy"
        self.assertEqual(self.post({"client": "claude"}).json()["data"]["default_model"], "opus", "the default follows the client")

    def test_a_change_is_stored_and_the_view_returned(self):
        response = self.post({"model": "claude-haiku-4-5", "effort": "low"})
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual((data["model"], data["effort"], data["client"]), ("claude-haiku-4-5", "low", None))
        self.assertEqual(options.read(self.paths, AGENT), options.Options(None, "claude-haiku-4-5", "low"))
        self.assertEqual(self.get().json()["data"]["model"], "claude-haiku-4-5")
        cleared = self.post({"model": None}).json()["data"]
        self.assertEqual((cleared["model"], cleared["effort"]), (None, "low"))

    def test_the_effective_client_follows_readiness_until_one_is_chosen(self):
        self.ready = {"claude": False, "codex": True}
        self.assertEqual(self.get().json()["data"]["effective_client"], "codex")
        data = self.post({"client": "claude"}).json()["data"]
        self.assertEqual((data["client"], data["effective_client"]), ("claude", "claude"))

    def test_model_and_effort_may_change_with_a_session_open_and_the_client_may_not(self):
        self.chat.managed.open = True
        self.assertTrue(self.get().json()["data"]["session_open"])
        self.assertEqual(self.post({"model": "opus", "effort": "high"}).status_code, 200)
        refused = self.post({"client": "codex"})
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (422, "session_open"))
        self.assertIsNone(options.read(self.paths, AGENT).client)
        self.assertEqual(self.post({"client": "claude"}).status_code, 200, "the client already in use is no change")
        options.write(self.paths, AGENT, client="claude")
        self.assertEqual(self.post({"client": None}).status_code, 200, "clearing what resolves to the same client")
        self.chat.managed.open = False
        self.assertEqual(self.post({"client": "codex"}).json()["data"]["client"], "codex")

    def test_a_set_model_or_effort_reaches_an_open_session_at_once(self):
        sent = []
        host = SimpleNamespace(state="ready", client=SimpleNamespace(command=lambda name, **values: (
            sent.append((name, values)), {"status": "ok", "accepted": True})[1]))
        self.chat.managed.handle = lambda agent_id: host
        data = self.post({"model": "sonnet", "effort": "high"}).json()["data"]
        self.assertTrue(data["applied"])
        self.assertEqual(sent, [("model", {"model": "sonnet", "effort": "high"})])
        self.assertFalse(self.post({"model": None}).json()["data"]["applied"], "a cleared value waits for the next start")
        self.assertEqual(len(sent), 1)
        host.client.command = lambda name, **values: {"status": "rejected", "reason": "session_closed"}
        self.assertFalse(self.post({"effort": "low"}).json()["data"]["applied"])
        self.assertEqual(options.read(self.paths, AGENT).effort, "low", "stored whatever the session did")
        self.chat.managed.handle = lambda agent_id: None
        self.assertFalse(self.post({"effort": "max"}).json()["data"]["applied"], "no session open")

    def test_the_models_route_lists_what_the_agents_client_reports(self):
        from qorqut.managed_runtime import model_catalog
        asked = []
        listing = {"client": "claude", "models": [{"id": "opus", "label": "Opus 5.5", "description": "", "efforts": ["low", "high"],
                                                  "default_effort": None, "default": False, "older": False}],
                   "current": {"model": "claude-opus-5-5", "effort": "medium", "efforts": {"claude-opus-5-5": "medium"}}}
        with mock.patch.object(model_catalog, "catalog", lambda client: (asked.append(client), listing)[1]):
            data = self.client.get(f"/api/root/agents/{AGENT}/chat/models").json()["data"]
        self.assertEqual((data["client"], data["models"], data["current"]), ("claude", listing["models"], listing["current"]))
        self.assertEqual(asked, ["claude"])
        with mock.patch.object(model_catalog, "catalog", lambda client: None):
            data = self.client.get(f"/api/root/agents/{AGENT}/chat/models").json()["data"]
        self.assertEqual((data["models"], data["current"]), ([], {"model": None, "effort": None, "efforts": {}}))

    def test_a_host_that_cannot_be_verified_counts_as_open(self):
        def broken(agent_id):
            raise hosts.HostUnverified(agent_id)
        self.chat.managed.handle = broken
        self.assertTrue(self.get().json()["data"]["session_open"])
        self.assertEqual(self.post({"client": "codex"}).json()["error"]["code"], "session_open")

    def test_a_client_change_holds_off_an_open_in_progress(self):
        self.post({"model": "opus"})
        self.assertEqual(self.chat.managed.held, 0)
        self.post({"client": "claude"})
        self.assertEqual(self.chat.managed.held, 1)
        self.chat.managed.hold = mock.MagicMock(side_effect=DomainError("session_opening", "opening", retryable=True))
        response = self.post({"client": "codex"})
        self.assertEqual(response.json()["error"]["code"], "session_opening")
        self.assertEqual(options.read(self.paths, AGENT).client, "claude", "nothing changed")

    def test_invalid_bodies_and_values_are_refused_and_nothing_is_written(self):
        for body in ({"client": "gemini"}, {"effort": "extreme"}, {"model": "-x"}, {"model": "a b"}, {"model": "a" * 101}, {"model": 3},
                     {"principal_id": "someone-else"}, {"model": "opus", "extra": 1}):
            with self.subTest(body=body):
                response = self.post(body)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "validation_error"))
        for body in ([], "[]", "3", "not json"):          # not an object: the shared body reader refuses it
            with self.subTest(body=body):
                self.assertEqual(self.post(body).status_code, 400)
        self.assertFalse((self.paths.runtime / "managed-agents" / AGENT / "options.json").exists())

    def test_an_authorization_header_is_refused_before_anything_runs(self):
        for call in (lambda: self.get({"Authorization": "Bearer agent-credential"}),
                     lambda: self.post({"model": "opus"}, {"Authorization": "Bearer agent-credential"})):
            response = call()
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "forbidden"))
        self.assertFalse((self.paths.runtime / "managed-agents").exists())

    def test_only_the_owner_and_only_a_registered_agent(self):
        self.chat.owner_ok = False
        for response in (self.get(), self.post({"model": "opus"})):
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "forbidden"))
        self.chat.owner_ok = True
        for response in (self.get(agent=OTHER), self.post({"model": "opus"}, agent=OTHER)):
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (404, "not_found"))
        response = self.client.get("/api/root/agents/not-a-uuid/chat/options")
        self.assertEqual(response.status_code, 404)
        self.assertFalse((self.paths.runtime / "managed-agents").exists())

    def test_other_verbs_are_not_routes(self):
        self.assertGreaterEqual(self.client.delete(self.url).status_code, 400)
        self.assertFalse((self.paths.runtime / "managed-agents").exists())

    def test_a_client_change_clears_a_model_of_the_other_client_and_keeps_effort(self):
        self.post({"model": "haiku", "effort": "low"})
        data = self.post({"client": "codex"}).json()["data"]
        self.assertEqual((data["client"], data["model"], data["effort"], data["model_fits"]), ("codex", None, "low", True))
        self.assertEqual(options.read(self.paths, AGENT), options.Options("codex", None, "low"))
        # a model that fits the new client stays
        self.post({"model": "gpt-6-luna"})
        self.assertEqual(self.post({"client": "claude"}).json()["data"]["model"], None)
        self.post({"client": "codex", "model": "gpt-6-luna"})
        self.assertEqual(options.read(self.paths, AGENT).model, "gpt-6-luna")
        # clearing the client resolves to Claude Code here (it is ready): a Codex model goes too
        self.assertEqual(self.post({"client": None}).json()["data"]["model"], None)

    def test_a_named_model_of_the_other_client_is_refused_in_plain_words(self):
        options.write(self.paths, AGENT, client="codex")
        refused = self.post({"model": "haiku"})
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (422, "validation_error"))
        self.assertEqual(refused.json()["error"]["message"],
                         "haiku is a Claude Code model, and this agent uses Codex. Choose a Codex model, or leave it on default.")
        self.assertIsNone(options.read(self.paths, AGENT).model)
        both = self.post({"client": "codex", "model": "claude-haiku-4-5"})
        self.assertEqual(both.status_code, 422)
        self.assertEqual(options.read(self.paths, AGENT), options.Options("codex", None, None), "nothing changed")
        # a name of no known family may be typed for either client
        self.assertEqual(self.post({"model": "my-new-model"}).status_code, 200)

    def test_a_stored_mismatch_is_reported_by_the_view_and_clears_with_the_next_client_choice(self):
        options.write(self.paths, AGENT, client="codex", model="haiku")        # as the cutover tool or an older version left it
        data = self.get().json()["data"]
        self.assertEqual((data["model"], data["model_fits"]), ("haiku", False))
        self.assertEqual(self.post({"effort": "high"}).status_code, 200, "an unrelated change is not blocked by it")
        self.assertEqual(self.post({"model": None}).json()["data"]["model_fits"], True)

    def test_an_unwritable_state_folder_is_a_plain_refusal(self):
        with mock.patch.object(options, "write", side_effect=OSError("disk")):
            response = self.post({"model": "opus"})
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (503, "operation_unavailable"))


if __name__ == "__main__":
    unittest.main()
