"""Enforcement: the note tools own a project's notes folder.

The activity hook refuses raw file tools in project notes folders and names the correct destination or note tool.
After shell commands it reports changed files to the service and returns feedback. The service validates and
rate-limits flares, and preparation restores the protective deny list. No client is run."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from datetime import timedelta
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import time
import unittest
from unittest import mock

from qorqut.bootstrap import activity_hook as hook
from qorqut.bootstrap import preparation
from qorqut.instance_paths import InstancePaths
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from test_experience import ExperienceCase
from test_preparation_modes import Fixture as PreparationFixture

SESSION = "00000000-0000-4000-8000-000000000001"
try:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    SERVICE = True
except ImportError:                                           # the service extras are not installed
    SERVICE = False


class HookCase(unittest.TestCase):
    """One prepared agent folder and one project in the instance's operations folder."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.operations = Path(temporary.name).resolve() / "operations"
        self.workspace = self.operations / "agents" / "agent-1"
        self.workspace.mkdir(parents=True)
        self.root = self.operations / "projects" / "alpha" / "notes"
        self.root.mkdir(parents=True)
        self.registration = self.workspace / ".qorqut" / "registration.json"
        private_files.make_private_directory(self.registration.parent)
        self.write_registration()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(hook, "session_owner", return_value="1:2").start()
        policy = SimpleNamespace(activity_reminder_due=lambda **_: False, from_prepared=lambda _: None,
                                 completion_wrapper=lambda _, text: text)
        mock.patch.object(hook, "agentic_policy", return_value=policy).start()

    def write_registration(self):
        self.registration.write_text(json.dumps({
            "schema_version": 1, "registration_id": "reg", "agent_id": "agent", "workspace": str(self.workspace),
            "service_url": "http://127.0.0.1:1", "credential_file": ".qorqut/credential",
            "checkpoint_protocol": {"claude-code": 0, "codex": 0}, "read_operations": []}))

    def send(self, runtime="claude-code", event="PreToolUse", now=None, **fields):
        return hook.record({"hook_event_name": event, "session_id": SESSION, "cwd": str(self.workspace), **fields},
                           self.registration, runtime, now=now)

    def call(self, tool, tool_input=None, runtime="claude-code", event="PreToolUse", tool_id="t1", now=None):
        return self.send(runtime, event, now, tool_name=tool, tool_input=tool_input if tool_input is not None else {},
                         tool_use_id=tool_id)

    def denial(self, output):
        specific = output["hookSpecificOutput"]
        self.assertEqual((specific["hookEventName"], specific["permissionDecision"]), ("PreToolUse", "deny"))
        return specific["permissionDecisionReason"]

    def feedback(self, output):
        specific = output["hookSpecificOutput"]
        self.assertEqual(specific["hookEventName"], "PostToolUse")
        return specific["additionalContext"]

    # ----- the refusal ------------------------------------------------------------------------------------------------

    def test_each_file_tool_is_denied_for_a_new_note_and_names_notes_create(self):
        target = self.root / "plan.md"
        for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"),
                          ("NotebookEdit", "notebook_path")):
            with self.subTest(tool=tool):
                reason = self.denial(self.call(tool, {key: str(target)}))
                self.assertIn("notes_create", reason)
                self.assertIn("folder", reason)
                self.assertIn(str(target), reason)

    def test_an_existing_note_names_notes_update_and_notes_register(self):
        target = self.root / "strategy-notes" / "plan.md"
        target.parent.mkdir()
        target.write_text("body")
        for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"),
                          ("NotebookEdit", "notebook_path")):
            with self.subTest(tool=tool):
                reason = self.denial(self.call(tool, {key: str(target)}))
                self.assertIn("notes_update", reason)
                self.assertIn("edits or append", reason)
                self.assertIn("notes_register", reason)
                self.assertIn(str(target), reason)

    def test_a_codex_apply_patch_is_denied_for_every_path_it_names(self):
        existing = self.root / "existing.md"
        existing.write_text("body")
        text = (f"*** Begin Patch\n*** Update File: {existing}\n@@\n-x\n+y\n"
                f"*** Add File: {self.root / 'added.md'}\n+y\n"
                f"*** Delete File: {self.root / 'gone.md'}\n"
                f"*** Update File: {existing}\n*** Move to: {self.root / 'moved.md'}\n@@\n-x\n+y\n*** End Patch\n")
        reason = self.denial(self.call("apply_patch", text, runtime="codex"))
        for name in ("existing.md", "added.md", "gone.md", "moved.md"):
            self.assertIn(name, reason)
        self.assertIn("notes_create", reason)      # the added note
        self.assertIn("notes_register", reason)    # the existing one

    def test_a_relative_path_is_resolved_against_the_session_cwd(self):
        reason = self.denial(self.call("Write", {"file_path": "../../projects/alpha/notes/relative.md"}))
        self.assertIn(str(self.root / "relative.md"), reason)

    def test_a_patch_wrapped_in_a_command_is_read_too(self):
        text = f"*** Begin Patch\n*** Add File: {self.root / 'via-command.md'}\n+y\n*** End Patch\n"
        reason = self.denial(self.call("apply_patch", {"command": ["apply_patch", text]}, runtime="codex"))
        self.assertIn("via-command.md", reason)

    # ----- what is not refused ----------------------------------------------------------------------------------------

    def test_other_files_are_refused_with_the_projects_work_folder(self):
        for name in ("image.png", "build.html", "script.py", "no-extension", "deep/nested/report.pdf"):
            with self.subTest(name=name):
                target = self.root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                reason = self.denial(self.call("Write", {"file_path": str(target)}))
                self.assertIn("work/", reason)
                self.assertIn(str(self.root.parent / "work" / target.relative_to(self.root)), reason)
                self.assertIn(str(target), reason)

    def test_a_code_repositorys_own_notes_folder_is_not_refused(self):
        code = self.operations / "projects" / "alpha" / "code" / "notes" / "report.md"
        self.assertEqual(self.call("Write", {"file_path": str(code)}), {})

    def test_a_new_project_or_nested_subproject_needs_no_registration_refresh(self):
        for folder in ('beta', 'alpha/subprojects/beta/subprojects/gamma'):
            with self.subTest(folder=folder):
                target = self.operations / 'projects' / folder / 'notes' / 'plan.md'
                self.assertIn('notes_create', self.denial(self.call('Write', {'file_path': str(target)})))

    def test_path_traversal_out_of_notes_is_not_refused(self):
        target = self.root / '..' / 'code' / 'report.md'
        self.assertEqual(self.call('Write', {'file_path': str(target)}), {})

    def test_symlinks_do_not_bypass_the_notes_gate(self):
        outside = self.operations / 'outside'
        outside.mkdir()
        (self.root / 'alias').symlink_to(outside, target_is_directory=True)
        self.assertIn('notes_create', self.denial(self.call('Write', {'file_path': str(self.root / 'alias' / 'x.md')})))
        link = self.operations / 'alias'
        link.symlink_to(self.root, target_is_directory=True)
        self.assertIn('notes_create', self.denial(self.call('Write', {'file_path': str(link / 'x.md')})))

    def test_malformed_input_fails_open(self):
        for tool, tool_input in (("Write", "projects/alpha/notes/x.md"), ("Write", {}),
                                 ("Edit", {"file_path": 7}), ("apply_patch", None), ("apply_patch", "*** Add File:")):
            with self.subTest(tool=tool, tool_input=tool_input):
                self.assertEqual(self.call(tool, tool_input), {})

    def test_a_shell_call_is_not_refused_at_pretooluse(self):
        self.assertEqual(self.call("Bash", {"command": "echo hi"}), {})

    # ----- the scan after a shell command -----------------------------------------------------------------------------

    def started(self):
        """A command start safely before anything this test writes."""
        return time.time() - 60

    def test_a_shell_command_that_writes_a_note_is_reported(self):
        self.call("Bash", {"command": "echo hi"}, tool_id="t9", now=self.started())
        (self.root / "new.md").write_text("body")
        with mock.patch.object(hook, "notes_flare") as flare:
            text = self.feedback(self.call("Bash", {"command": "echo hi"}, event="PostToolUse", tool_id="t9"))
        self.assertIn("new.md", text)
        self.assertIn("notes_register", text)
        report = flare.call_args.args[2][0]
        self.assertEqual((report["registration_id"], report["session_id"], report["project_folder"]),
                         ("reg", SESSION, "projects/alpha"))
        self.assertEqual(report["paths"], ["notes/new.md"])

    def test_a_note_untouched_by_the_command_is_not_reported(self):
        target = self.root / "old.md"
        target.write_text("body")
        os.utime(target, (time.time() - 1000, time.time() - 1000))  # the ctime of this call is still before the start
        self.call("Bash", {"command": "echo hi"}, tool_id="t9")
        with mock.patch.object(hook, "notes_flare") as flare:
            self.assertEqual(self.call("Bash", {"command": "echo hi"}, event="PostToolUse", tool_id="t9"), {})
        flare.assert_not_called()

    def test_a_shell_command_that_writes_other_files_reports_them_with_the_work_folder(self):
        self.call("Bash", {"command": "echo hi"}, tool_id="t9", now=self.started())
        (self.root / "image.png").write_bytes(b"...")
        (self.root / "build.html").write_text("html")
        (self.root / "deep" / "report.pdf").parent.mkdir()
        (self.root / "deep" / "report.pdf").write_bytes(b"...")
        with mock.patch.object(hook, "notes_flare") as flare:
            text = self.feedback(self.call("Bash", {"command": "echo hi"}, event="PostToolUse", tool_id="t9"))
        self.assertIn("image.png", text)
        self.assertIn("report.pdf", text)
        self.assertIn("build.html", text)
        self.assertIn("work", text)
        self.assertNotIn("notes_register", text)       # the .md guidance is named only when one is found
        self.assertEqual(flare.call_args.args[2][0]["paths"],
                         ["notes/build.html", "notes/deep/report.pdf", "notes/image.png"])

    def test_shell_reports_a_nested_subproject_created_since_preparation(self):
        self.call('exec_command', {'command': 'write'}, runtime='codex', tool_id='t9', now=self.started())
        root = self.operations / 'projects/alpha/subprojects/beta/notes'
        root.mkdir(parents=True)
        (root / 'file.md').write_text('body')
        with mock.patch.object(hook, 'notes_flare') as flare:
            text = self.feedback(self.call('exec_command', {'command': 'write'}, runtime='codex',
                                           event='PostToolUse', tool_id='t9'))
        self.assertIn('file.md', text)
        report = flare.call_args.args[2][0]
        self.assertEqual((report['project_folder'], report['paths']),
                         ('projects/alpha/subprojects/beta', ['notes/file.md']))

    def test_shell_reports_at_most_twenty_paths(self):
        self.call('Bash', {'command': 'write'}, tool_id='t9', now=self.started())
        for index in range(25):
            (self.root / f'{index}.md').write_text('body')
        with mock.patch.object(hook, 'notes_flare') as flare:
            text = self.feedback(self.call('Bash', {'command': 'write'}, event='PostToolUse', tool_id='t9'))
        self.assertIn('5 more', text)
        self.assertEqual(len(flare.call_args.args[2][0]['paths']), 20)

    def test_shell_reports_long_nested_file_paths(self):
        self.call('Bash', {'command': 'write'}, tool_id='t9', now=self.started())
        folder = self.root.joinpath(*(['a' * 190] * 3))
        folder.mkdir(parents=True)
        (folder / 'file.md').write_text('body')
        with mock.patch.object(hook, 'notes_flare') as flare:
            self.feedback(self.call('Bash', {'command': 'write'}, event='PostToolUse', tool_id='t9'))
        self.assertEqual(flare.call_args.args[2][0]['paths'], ['notes/' + '/'.join(['a' * 190] * 3) + '/file.md'])

    def test_failed_shell_and_symlink_are_reported_without_following_the_link(self):
        self.call('Bash', {'command': 'write'}, tool_id='t9', now=self.started())
        (self.root / 'outside-link').symlink_to(self.operations / 'outside')
        with mock.patch.object(hook, 'notes_flare') as flare:
            output = self.call('Bash', {'command': 'write'}, event='PostToolUseFailure', tool_id='t9')
        self.assertEqual(output['hookSpecificOutput']['hookEventName'], 'PostToolUseFailure')
        self.assertIn('outside-link', output['hookSpecificOutput']['additionalContext'])
        self.assertEqual(flare.call_args.args[2][0]['paths'], ['notes/outside-link'])

    def test_an_intervening_event_without_a_tool_name_keeps_the_scan(self):
        self.call('Bash', {'command': 'write'}, tool_id='t9', now=self.started())
        self.send(event='PermissionRequest')
        (self.root / 'new.md').write_text('body')
        with mock.patch.object(hook, 'notes_flare'):
            text = self.feedback(self.call('Bash', {'command': 'write'}, event='PostToolUse', tool_id='t9'))
        self.assertIn('new.md', text)

    def test_codex_call_id_can_match_shell_start_and_result(self):
        self.send('codex', 'PreToolUse', self.started(), tool_name='exec_command', call_id='c9')
        (self.root / 'new.md').write_text('body')
        with mock.patch.object(hook, 'notes_flare'):
            text = self.feedback(self.send('codex', 'PostToolUse', tool_name='exec_command', call_id='c9'))
        self.assertIn('new.md', text)

    def test_a_foreign_folder_is_not_reported(self):
        self.call("Bash", {"command": "echo hi"}, tool_id="t9", now=self.started())
        (self.operations / "projects" / "alpha" / "code" / "notes").mkdir(parents=True)
        (self.operations / "projects" / "alpha" / "code" / "notes" / "outside.md").write_text("body")
        with mock.patch.object(hook, "notes_flare") as flare:
            self.assertEqual(self.call("Bash", {"command": "echo hi"}, event="PostToolUse", tool_id="t9"), {})
        flare.assert_not_called()

    def test_a_result_without_its_own_command_start_is_not_scanned(self):
        (self.root / "earlier.md").write_text("body")
        with mock.patch.object(hook, "notes_flare") as flare:
            self.assertEqual(self.call("Bash", {"command": "echo hi"}, event="PostToolUse", tool_id="unknown"), {})
        flare.assert_not_called()

    def test_a_non_shell_tool_result_is_not_scanned(self):
        self.call("Bash", {"command": "echo hi"}, tool_id="t9", now=self.started())
        (self.root / "new.md").write_text("body")
        with mock.patch.object(hook, "notes_flare") as flare:
            self.assertEqual(self.call("Write", {"file_path": str(self.root / "new.md")},
                                       event="PostToolUse", tool_id="t9"), {})
        flare.assert_not_called()

    def test_a_tool_call_between_the_commands_start_and_result_keeps_the_pending_scan(self):
        self.call("Bash", {"command": "sleep 1"}, tool_id="t9", now=self.started())
        (self.root / "new.md").write_text("body")
        self.assertEqual(self.call("Read", {"file_path": str(self.root / "new.md")}), {})
        with mock.patch.object(hook, "notes_flare") as flare:
            text = self.feedback(self.call("Bash", {"command": "sleep 1"}, event="PostToolUse", tool_id="t9"))
        self.assertIn("new.md", text)
        self.assertEqual(flare.call_args.args[2][0]["paths"], ["notes/new.md"])

    def test_parallel_shell_commands_keep_their_own_start_times(self):
        first, second = self.call("Bash", {"command": "sleep 1"}, tool_id="a", now=self.started() - 60), \
            self.call("Bash", {"command": "sleep 1"}, tool_id="b", now=self.started())
        self.assertEqual((first, second), ({}, {}))
        activity = json.loads((self.workspace / ".qorqut/activity" / (SESSION + ".json")).read_text())
        self.assertEqual(sorted(activity["notes_scan"]), ["a", "b"])   # each command keeps its own start
        (self.root / "between.md").write_text("body")
        (self.root / "after.md").write_text("body")
        with mock.patch.object(hook, "notes_flare") as flare:
            text = self.feedback(self.call("Bash", {"command": "sleep 1"}, event="PostToolUse", tool_id="b"))
        self.assertEqual(flare.call_args.args[2][0]["paths"], ["notes/after.md", "notes/between.md"])
        activity = json.loads((self.workspace / ".qorqut/activity" / (SESSION + ".json")).read_text())
        self.assertEqual(sorted(activity["notes_scan"]), ["a"])       # only b's start was consumed
        with mock.patch.object(hook, "notes_flare") as flare:
            text = self.feedback(self.call("Bash", {"command": "sleep 1"}, event="PostToolUse", tool_id="a"))
        self.assertEqual(flare.call_args.args[2][0]["paths"], ["notes/after.md", "notes/between.md"])
        activity = json.loads((self.workspace / ".qorqut/activity" / (SESSION + ".json")).read_text())
        self.assertEqual(activity.get("notes_scan"), {})               # every start was consumed


class MovedFileCase(unittest.TestCase):
    """A read of a file the owner moved out of the projects' notes folders is sent to where it is now.

    The workspace sits under ``operations/agents`` the way preparation puts it, so the hook's derived
    operations root is the one the move map lives in."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.operations = Path(temporary.name).resolve() / "instance" / "operations"
        self.workspace = self.operations / "agents" / "agent-1"
        self.workspace.mkdir(parents=True)
        self.registration = self.workspace / ".qorqut" / "registration.json"
        private_files.make_private_directory(self.registration.parent)
        self.registration.write_text(json.dumps({
            "schema_version": 1, "registration_id": "reg", "agent_id": "agent", "workspace": str(self.workspace),
            "service_url": "http://127.0.0.1:1", "credential_file": ".qorqut/credential",
            "checkpoint_protocol": {"claude-code": 0, "codex": 0}, "read_operations": []}))
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(hook, "session_owner", return_value="1:2").start()
        policy = SimpleNamespace(activity_reminder_due=lambda **_: False, from_prepared=lambda _: None,
                                 completion_wrapper=lambda _, text: text)
        mock.patch.object(hook, "agentic_policy", return_value=policy).start()

    def map(self, moves, text=None):
        runtime = self.operations / ".runtime"
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / "moved-files.json").write_text(text if text is not None else json.dumps(
            {"schema_version": 1, "moves": moves}))

    def read(self, path, runtime="claude-code", tool="Read", tool_input=None):
        return hook.record({"hook_event_name": "PreToolUse", "session_id": SESSION, "cwd": str(self.workspace),
                            "tool_name": tool, "tool_input": tool_input or {"file_path": str(path)}},
                           self.registration, runtime)

    def denial(self, output):
        specific = output["hookSpecificOutput"]
        self.assertEqual((specific["hookEventName"], specific["permissionDecision"]), ("PreToolUse", "deny"))
        return specific["permissionDecisionReason"]

    def test_a_moved_path_is_redirected_to_where_it_is_now(self):
        self.map([{"from": "projects/alpha/notes/img.png", "to": "projects/alpha/work/img.png",
                   "moved_at": "2026-12-11T18:00:00Z", "by": "owner"}])
        reason = self.denial(self.read(self.operations / "projects" / "alpha" / "notes" / "img.png"))
        self.assertEqual(reason, f"This file moved to {self.operations / 'projects' / 'alpha' / 'work' / 'img.png'}; "
                                 "read it there.")

    def test_an_existing_path_is_read_without_a_redirect(self):
        target = self.operations / "projects" / "alpha" / "notes" / "img.png"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"...")
        self.map([{"from": "projects/alpha/notes/img.png", "to": "projects/alpha/work/img.png",
                   "moved_at": "now", "by": "owner"}])
        self.assertEqual(self.read(target), {})

    def test_a_missing_or_invalid_map_reads_as_no_redirect(self):
        target = self.operations / "projects" / "alpha" / "notes" / "img.png"
        for text in (None, "{not json", json.dumps({"schema_version": 1, "moves": "no list"}),
                     json.dumps({"schema_version": 1, "moves": [{"from": "projects/alpha/notes/img.png", "to": None}]}),
                     json.dumps({"schema_version": 1, "moves": [{"from": "projects/alpha/notes/img.png", "to": "../../outside.png"}]}),
                     ' ' * (hook.MOVED_FILES_BYTES + 1)):
            with self.subTest(text=text):
                self.map([], text=text)
                self.assertEqual(self.read(target), {})
        (self.operations / ".runtime" / "moved-files.json").unlink()
        self.assertEqual(self.read(target), {})

    def test_a_path_the_map_does_not_name_is_read_without_a_redirect(self):
        self.map([{"from": "projects/alpha/notes/other.png", "to": "projects/alpha/work/other.png",
                   "moved_at": "now", "by": "owner"}])
        self.assertEqual(self.read(self.operations / "projects" / "alpha" / "notes" / "img.png"), {})

    def test_a_codex_read_the_hook_sees_a_path_of_is_redirected_too(self):
        self.map([{"from": "projects/alpha/notes/img.png", "to": "projects/alpha/work/img.png",
                   "moved_at": "now", "by": "owner"}])
        reason = self.denial(self.read(self.operations / "projects" / "alpha" / "notes" / "img.png",
                                       runtime="codex", tool="view_file"))
        self.assertIn("work", reason)
        self.assertIn("read it there", reason)

    def test_a_relative_read_path_is_resolved_against_the_cwd(self):
        self.map([{"from": "projects/alpha/notes/img.png", "to": "projects/alpha/work/img.png",
                   "moved_at": "now", "by": "owner"}])
        output = hook.record({"hook_event_name": "PreToolUse", "session_id": SESSION, "cwd": str(self.workspace),
                              "tool_name": "Read", "tool_input": {"file_path": "../../projects/alpha/notes/img.png"}},
                             self.registration, "claude-code")
        self.assertEqual(self.denial(output), f"This file moved to {self.operations / 'projects' / 'alpha' / 'work' / 'img.png'}; "
                                              "read it there.")

    def test_a_post_read_or_non_read_is_not_redirected(self):
        self.map([{"from": "projects/alpha/notes/img.png", "to": "projects/alpha/work/img.png"}])
        target = str(self.operations / 'projects/alpha/notes/img.png')
        base = {"session_id": SESSION, "cwd": str(self.workspace), "tool_input": {"file_path": target}}
        for event, tool, runtime in (('PostToolUse', 'Read', 'claude-code'), ('PreToolUse', 'write_file', 'codex')):
            with self.subTest(event=event, tool=tool):
                self.assertEqual(hook.record({**base, 'hook_event_name': event, 'tool_name': tool},
                                             self.registration, runtime), {})


class FeedbackCompositionTests(unittest.TestCase):
    def test_background_recovery_keeps_notes_feedback(self):
        from qorqut.bootstrap import activity_context
        import qorqut_agentic.behavior.instructions as instructions
        registration = {'registration_id': 'reg', 'workspace': '/tmp/agent'}
        handoff = {'response': {'effective_config_id': 'cfg'}}
        previous = {'registration_id': 'reg', 'effective_config_id': 'cfg'}
        event = {'hook_event_name': 'PostToolUse', 'session_id': SESSION}
        output = {'hookSpecificOutput': {'hookEventName': 'PostToolUse', 'additionalContext': 'notes_register'}}
        delivered = []
        with mock.patch.object(activity_context, 'installation_config', return_value={'root': '/tmp'}), \
             mock.patch.object(activity_context, 'load_registration', return_value=registration), \
             mock.patch.object(hook, 'session_owner', return_value='1:2'), \
             mock.patch.object(activity_context.handoff, 'result_path', return_value=Path('/tmp/item')), \
             mock.patch.object(activity_context.handoff, 'read', side_effect=[handoff, previous]), \
             mock.patch.object(activity_context.handoff, 'same', return_value=True), \
             mock.patch.object(activity_context.recovery, 'locked', return_value=nullcontext()), \
             mock.patch.object(activity_context.recovery, 'read', return_value={'owner': '1:2', 'failure_id': 'f'}), \
             mock.patch.object(activity_context.recovery, 'clear'), \
             mock.patch.object(activity_context, 'write_json_private'), \
             mock.patch.object(instructions, 'from_prepared', return_value=SimpleNamespace(render=lambda _: 'Recovered.')):
            self.assertTrue(activity_context.emit(event, Path('/tmp/registration'), 'codex', output, None,
                                                  deliver=lambda value, _: delivered.append(value) or True))
        self.assertEqual(delivered[0]['hookSpecificOutput']['additionalContext'], 'notes_register\n\nRecovered.')


class FlarePostTests(unittest.TestCase):
    """The report the hook sends the service is fire and forget."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.registration = self.workspace / ".qorqut" / "registration.json"
        private_files.make_private_directory(self.registration.parent)
        credential = self.workspace / ".qorqut" / "credential"
        private_files.replace_entry(credential.parent, credential.name, b"t" * 40)
        self.registration.write_text(json.dumps({"registration_id": "reg", "agent_id": "agent",
                                                 "workspace": str(self.workspace),
                                                 "service_url": "http://127.0.0.1:1050/mcp"}))
        self.report = {"registration_id": "reg", "session_id": SESSION, "action": "notes-written",
                       "project_folder": "projects/alpha", "paths": ["notes/new.md"]}

    def test_a_failed_post_never_raises_and_never_slows_the_hook(self):
        with mock.patch.object(subprocess, 'Popen', side_effect=OSError('down')):
            hook.notes_flare(self.registration, 'codex', [self.report])
        hook.notes_flare_main(self.registration, json.dumps(self.report), post=mock.Mock(side_effect=OSError('down')))

    def test_a_real_detached_report_posts_while_the_server_is_unresponsive(self):
        received, release, messages = threading.Event(), threading.Event(), []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                messages.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                received.set()
                release.wait(3)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status":"ok","data":{"result":{}}}')
                except OSError:
                    pass
            def log_message(self, *_args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        registration = json.loads(self.registration.read_text())
        registration['service_url'] = f'http://127.0.0.1:{server.server_port}/mcp'
        self.registration.write_text(json.dumps(registration))
        original_popen, children = subprocess.Popen, []
        def spawn(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            children.append(child)
            return child
        with mock.patch.object(subprocess, 'Popen', side_effect=spawn) as popen:
            hook.notes_flare(self.registration, 'codex', [self.report])
        self.assertIs(popen.call_args.kwargs['stdout'], subprocess.DEVNULL)
        if hook.sys.platform != 'win32':     # a client that ends the hook's own session does not end the reporter
            self.assertTrue(popen.call_args.kwargs['start_new_session'])
        self.assertTrue(received.wait(3))
        self.assertFalse(release.is_set())
        self.assertEqual(messages, [('/api/agent/attention-hook', self.report)])
        release.set()
        children[0].wait(timeout=3)


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class RouteTests(unittest.TestCase):
    """The attention-hook notes action through the real HTTPAPI dispatch."""

    def setUp(self):
        from qorqut.transport.http import HTTPAPI
        api = HTTPAPI.__new__(HTTPAPI)
        self.actor = SimpleNamespace(registration_id="reg-1", principal=SimpleNamespace(id="agent-1"))
        api.runtime = SimpleNamespace(require_authority=lambda: None,
                                      agent_context=lambda principal, **_: SimpleNamespace(principal_id=principal.id),
                                      attention_runtime=SimpleNamespace(hook_claim=lambda *args: {'owner': list(args)}))
        api.authentication = SimpleNamespace(agent=lambda _header: self.actor)
        api.origins = SimpleNamespace(validate=lambda _request, mutation=False: None)
        api.agent_routes = {}
        api.statuses = {}
        api.route_counters = SimpleNamespace(record=lambda *_args, **_options: None)

        async def handler(request):
            return await api(request)
        self.client = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])]))
        self.addCleanup(self.client.close)

    def post(self, body):
        return self.client.post("/api/agent/attention-hook", content=json.dumps(body),
                                headers={"Content-Type": "application/json", "Authorization": "Bearer t"})

    def test_the_route_passes_the_report_and_returns_its_answer(self):
        with mock.patch("qorqut.notes_hook.report", return_value={"raised": True, "flare": {"id": "f1"}}) as report:
            response = self.post({"registration_id": "reg-1", "session_id": "s", "action": "notes-written",
                                  "project_folder": "projects/p", "paths": ["notes/a.md"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["result"], {"raised": True, "flare": {"id": "f1"}})
        arguments = report.call_args.args
        self.assertEqual(arguments[2:], ("s", "projects/p", ["notes/a.md"]))
        self.assertEqual(arguments[1].principal_id, "agent-1")

    def test_another_registrations_report_is_forbidden(self):
        with mock.patch("qorqut.notes_hook.report") as report:
            response = self.post({"registration_id": "other", "session_id": "s", "action": "notes-written",
                                  "project_folder": "projects/p", "paths": ["notes/a.md"]})
        self.assertEqual(response.status_code, 403)
        report.assert_not_called()

    def test_missing_or_unknown_fields_are_refused_without_running_the_report(self):
        for body in ({"registration_id": "reg-1", "session_id": "s", "action": "notes-written",
                      "project_folder": "projects/p"},
                     {"registration_id": "reg-1", "session_id": "s", "action": "notes-written",
                      "project_folder": "projects/p", "paths": [], "extra": 1}):
            with self.subTest(body=body):
                with mock.patch("qorqut.notes_hook.report") as report:
                    response = self.post(body)
                self.assertEqual(response.status_code, 422)
                report.assert_not_called()

    def test_existing_attention_claim_still_uses_its_original_contract(self):
        response = self.post({'registration_id': 'reg-1', 'session_id': 's', 'action': 'claim'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data']['result'], {'owner': ['agent-1', 'reg-1', 's']})
        response = self.post({'registration_id': 'reg-1', 'session_id': 's', 'action': 'claim',
                              'project_folder': 'projects/p'})
        self.assertEqual(response.status_code, 422)


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class RouteReportTests(ExperienceCase):
    """The notes action end to end: the real route, the real report and the real flare, at one clock."""

    def setUp(self):
        super().setUp()
        from qorqut.transport.http import HTTPAPI
        self.runtime.paths = InstancePaths(Path(self.runtime.database.path).parent, {})
        self.projects = self.runtime.paths.operations / "projects"
        (self.projects / "alpha/notes").mkdir(parents=True)
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                ("p1", "alpha", str(self.projects / "alpha"), "Alpha", "now", "now"))
        self.runtime.require_authority = lambda: None
        self.runtime.agent_context = lambda _principal, **_: self.runtime.worker
        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = self.runtime
        self.actor = SimpleNamespace(registration_id="reg-1", principal=SimpleNamespace(id=self.runtime.worker.principal_id))
        api.authentication = SimpleNamespace(agent=lambda _header: self.actor)
        api.origins = SimpleNamespace(validate=lambda _request, mutation=False: None)
        api.agent_routes = {}
        api.statuses = {}
        api.route_counters = SimpleNamespace(record=lambda *_args, **_options: None)

        async def handler(request):
            return await api(request)
        self.client = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])]))
        self.addCleanup(self.client.close)

    def post(self, paths, folder="projects/alpha"):
        return self.client.post("/api/agent/attention-hook", headers={"Content-Type": "application/json",
                                                                      "Authorization": "Bearer t"},
                                content=json.dumps({"registration_id": "reg-1", "session_id": "s",
                                                    "action": "notes-written", "project_folder": folder,
                                                    "paths": paths}))

    def test_a_reported_note_raises_the_flare_once(self):
        from qorqut import notes_hook
        with mock.patch.object(notes_hook, "datetime", SimpleNamespace(now=lambda _tz=None: self.now)):
            first = self.post(["notes/a.md"])
            again = self.post(["notes/b.md"])
        self.assertEqual(first.status_code, 200)
        result = first.json()["data"]["result"]
        self.assertTrue(result["raised"])
        self.assertEqual((result["flare"]["agent"]["id"], result["flare"]["note"]),
                         (self.runtime.worker.principal_id, "Notes written as plain files: notes/a.md"))
        self.assertEqual(result["flare"]["items"], [{"kind": "project", "id": "p1", "title": "Alpha"}])
        self.assertEqual((again.json()["data"]["result"]["raised"], again.json()["data"]["result"]["reason"]),
                         (False, "rate_limited"))


class ReportTests(ExperienceCase):
    """The report itself over the private-thread runtime: validation, the rate limit and the raised flare."""

    def setUp(self):
        super().setUp()
        self.runtime.paths = InstancePaths(Path(self.runtime.database.path).parent, {})
        self.projects = self.runtime.paths.operations / 'projects'
        (self.projects / 'alpha/notes').mkdir(parents=True)
        with self.runtime.database.transaction() as uow:
            for identity, slug, folder, archived in (
                    ('p1', 'alpha', None, None), ('p3', 'gamma', None, None), ('p2', 'gone', None, 'then'),
                    ('p4', 'beta', 'alpha/subprojects/beta', None)):
                uow.connection.execute(
                    "INSERT INTO projects(id,slug,folder,workspace,name,created_at,updated_at,archived_at) "
                    "VALUES(?,?,?,?,?,?,?,?)", (identity, slug, folder, str(self.projects / (folder or slug)),
                                                slug.title(), 'now', 'now', archived))
            uow.connection.execute("INSERT INTO documents(id,project_id,namespace,kind,path,created_at,updated_at) "
                                   "VALUES('d1','p1','project','project_owned_note','notes/registered.md','now','now')")

    def report(self, paths, *, project="projects/alpha", session="session-1", ctx=None):
        from qorqut import notes_hook
        return notes_hook.report(self.runtime, ctx or self.runtime.worker, session, project, paths, now=self.now)

    def test_a_valid_report_raises_one_flare_as_the_agent(self):
        result = self.report(["notes/strategy-notes/a.md", "notes/b.md"])
        self.assertTrue(result["raised"])
        self.assertEqual(result["dropped"], [])
        flare = result["flare"]
        self.assertEqual(flare["agent"]["id"], self.runtime.worker.principal_id)
        self.assertEqual(flare["conversation_id"], "session-1")
        self.assertEqual(flare["state"], "open")
        self.assertEqual(flare["items"], [{"kind": "project", "id": "p1", "title": "Alpha"}])
        self.assertEqual(flare["note"], "Notes written as plain files: notes/b.md, notes/strategy-notes/a.md")

    def test_registered_or_misplaced_paths_are_dropped(self):
        result = self.report(["notes/registered.md", "code/x.md", "notes/../secret.md",
                              "notes/a.md", "notes/pic.png"])
        self.assertTrue(result["raised"])
        self.assertEqual(result["dropped"], [
            {"path": "notes/registered.md", "reason": "registered"},
            {"path": "code/x.md", "reason": "not a notes path"},
            {"path": "notes/../secret.md", "reason": "not a notes path"}])
        self.assertEqual(result["flare"]["note"],
                         "Notes written as plain files: notes/a.md, notes/pic.png")

    def test_only_dropped_paths_raise_no_flare(self):
        result = self.report(["notes/registered.md"])
        self.assertEqual(result, {"raised": False, "dropped": [{"path": "notes/registered.md", "reason": "registered"}]})

    def test_archived_and_nested_projects_resolve_by_their_registered_workspace(self):
        for project, identity in (("projects/gone", "p2"), ("projects/alpha/subprojects/beta", "p4")):
            with self.subTest(project=project):
                self.assertEqual(self.report(['notes/a.md'], project=project)['flare']['items'][0]['id'], identity)

    def test_an_unknown_or_inexact_project_folder_is_refused(self):
        for project in ("projects/missing", "p1", "projects/alpha/notes", "projects/alpha/code", "/projects/alpha",
                        "projects/../alpha", "projects/alpha/subprojects/unregistered"):
            with self.subTest(project=project):
                with self.assertRaises(DomainError) as caught:
                    self.report(["notes/a.md"], project=project)
                self.assertEqual(caught.exception.code, "validation_error")

    def test_a_project_row_whose_workspace_is_not_its_folder_resolves_to_nothing(self):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("INSERT INTO projects(id,slug,folder,workspace,name,created_at,updated_at) "
                                   "VALUES('p5','delta',NULL,?,'Delta','now','now')",
                                   (str(self.projects / 'mismatch'),))
        with self.assertRaises(DomainError) as caught:
            self.report(["notes/a.md"], project="projects/mismatch")
        self.assertEqual(caught.exception.code, "validation_error")

    def test_malformed_payloads_are_refused(self):
        for paths in ("notes/a.md", [], ["notes/a.md"] * 21, [""]):
            with self.subTest(paths=paths):
                with self.assertRaises(DomainError) as caught:
                    self.report(paths)
                self.assertEqual(caught.exception.code, "validation_error")
        with self.assertRaises(DomainError):
            self.report(["notes/a.md"], session=123)

    def test_one_flare_per_agent_per_project_per_hour(self):
        first = self.report(["notes/a.md"])
        self.assertTrue(first["raised"])
        for paths in (["notes/a.md"], ["notes/other.md"]):
            with self.subTest(paths=paths):
                again = self.report(paths)
                self.assertEqual((again["raised"], again["reason"], again["flare_id"]),
                                 (False, "rate_limited", first["flare"]["id"]))
        another_project = self.report(["notes/a.md"], project="projects/gamma")
        self.assertTrue(another_project["raised"])           # the limit is per project
        another_agent = self.report(["notes/a.md"], ctx=self.runtime.coordinator)
        self.assertTrue(another_agent["raised"])             # and per agent
        self.now += timedelta(hours=1, seconds=1)
        later = self.report(["notes/b.md"])
        self.assertTrue(later["raised"])
        self.assertNotEqual(later["flare"]["id"], first["flare"]["id"])

    def test_other_flares_do_not_limit_hook_flares_and_closure_preserves_the_limit(self):
        self.ok('flare_raise', {'items': [{'kind': 'project', 'id': 'p1'}]}, ctx=self.runtime.worker)
        first = self.report(['notes/a.md'])
        self.assertTrue(first['raised'])
        closed = self.ok('flare_close', {'flare_id': first['flare']['id'], 'note': 'Reviewed.'})
        self.assertEqual(closed['note'], 'Notes written as plain files: notes/a.md\nReviewed.')
        self.assertFalse(self.report(['notes/b.md'])['raised'])

    def test_symlink_outside_notes_is_not_reported(self):
        notes = self.runtime.paths.operations / 'projects/alpha/notes'
        (notes / 'link').symlink_to(self.runtime.paths.instance_root, target_is_directory=True)
        result = self.report(['notes/link/outside.md'])
        self.assertFalse(result['raised'])
        self.assertEqual(result['dropped'][0]['reason'], 'not a notes path')

    def test_concurrent_reports_share_one_hourly_limit(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.report(['notes/a.md']), range(4)))
        self.assertEqual(sum(result['raised'] for result in results), 1)


class PreparationTests(PreparationFixture):
    """The protective deny list is applied without blocking working folders."""

    def setUp(self):
        super().setUp()
        self.paths = InstancePaths(self.root, {})
        self.resolver.paths = self.paths
        self.connection.execute("INSERT INTO projects VALUES ('p1', 'alpha', NULL)")
        self.connection.execute("INSERT INTO projects VALUES ('p2', 'gone', '2026-01-01T00:00:00Z')")

    def rule(self, path):
        """The deny rule preparation writes for one protected path: a folder rule ends inside the parens."""
        suffix = "" if path.name.endswith((".md", ".yaml", ".json")) else "/**"
        return f"Edit({preparation._absolute_rule(path)}{suffix})"

    def test_the_protective_deny_list_is_applied(self):
        deny = json.loads(self.build(False).files[".claude/settings.local.json"])["permissions"]["deny"]
        for path in (self.workspace / "agent.yaml", self.workspace / "CLAUDE.md", self.workspace / "AGENTS.md",
                     self.workspace / ".codex", self.workspace / ".agents", self.workspace / ".mcp.json",
                     self.workspace / ".claude", self.workspace / ".qorqut", self.workspace / "PLAN.md",
                     self.workspace / "notes", self.paths.runtime, self.paths.context,
                     self.paths.operations / "CLAUDE.md"):
            with self.subTest(path=path):
                self.assertIn(self.rule(path), deny)
        project = self.paths.operations / "projects" / "alpha"
        for part in ("CLAUDE.md", "context", "tasks", "log"):
            with self.subTest(part=part):
                self.assertIn(self.rule(project / part), deny)
        # The connector gate guard is still there, appended to the restored list (plain file rules).
        self.assertIn(f"Edit({preparation._absolute_rule(self.workspace / '.qorqut' / 'activity-hook.py')})", deny)
        self.assertIn("Bash(*.qorqut/activity-hook*)", deny)
        # The agent's own working folders stay writable.
        allow = json.loads(self.build(False).files[".claude/settings.local.json"])["permissions"]["allow"]
        self.assertIn(f"Edit({preparation._absolute_rule(self.workspace / 'work')}/**)", allow)
        self.assertNotIn(self.rule(self.workspace / "work"), deny)
        self.assertNotIn(self.rule(self.workspace / "scratch"), deny)

    def test_registration_has_no_stale_project_snapshot(self):
        registration = json.loads(self.build(False).files[".qorqut/registration.json"])
        self.assertNotIn("notes_roots", registration)


if __name__ == "__main__":
    unittest.main()
