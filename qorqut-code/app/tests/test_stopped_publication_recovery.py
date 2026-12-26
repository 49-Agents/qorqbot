"""An interrupted Overseer publication is finished by the portable command while Qorqbot is stopped.

A new instance is brought to one accepted, prepared change with the product's own functions; the only stand-ins are the
two readers of the owner's request and answer. The publication is then cut off at the product's own hooks. Each test
restores that instance at its own place, because the saved publication names absolute paths.

This file is also the program of the helper processes: ``serve`` runs a Qorqbot whose publication fails while it keeps
running, ``die`` and ``hold`` run the portable command and end or pause it at a chosen place.
"""
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import uuid4

import no_real_clients  # noqa: F401 - before every product import

from qorqut_agentic import AgenticLayer
from qorqut_agentic import cli
from qorqut_agentic.errors import AgenticError
from qorqut_agentic.files import SafeTree
from qorqut_agentic.history import GitRunner
from qorqut_agentic.overseer.publication import PublicationExecutor
from qorqut_operations.contracts import DomainError

from test_extension_runtime import REPOSITORY, _commit, remove_tree, stop_runtime

NOW = "2026-12-13T12:00:00Z"
INTENT = "overseer_after_publication_intent"
GIT = "overseer_after_publication_git"
FINALIZE = "overseer_before_publication_finalize"
POINTS = (INTENT, GIT, FINALIZE)
NOTE, TEXT = "user-preferences/scoped/skills/role/imported-role-skills/calendar.md", "Synthetic note.\n"
REFUSED = ("Qorqbot cannot start: an interrupted change must be finished first. No data needs to be repaired by hand. "
           "Make sure that Qorqbot is stopped, then run:\n")
AFTER = ("\nAfter that, start Qorqbot again. If this command has already failed, do what its message says. If the "
         "message does not tell you to run it again, save it and ask for help.")
UNFINISHED = ("This change could not be finished automatically, so Qorqbot cannot start yet. Your data is kept. Do not delete "
              "anything in the Qorqbot folder. Save the message above and ask for help with it.")
SCOPE = {"description": "Synthetic", "project_ids": [], "work_types": [], "workflow_refs": [], "conditions": [],
         "exceptions": []}


class Interrupted(BaseException):
    """Ends the work where the hook stands, as a killed process would: nothing is handled or recorded."""


def interrupt(**_):
    raise Interrupted


def disk_full(**_):
    raise OSError(28, "Synthetic: no space left on device")


def build(export, paths):
    from qorqut.extensions import NO_EXTENSIONS
    from qorqut.service.runtime import build_runtime
    return build_runtime(export, paths=paths, extensions=NO_EXTENSIONS, make_tables=True)


def close(runtime):
    runtime.domains.shared_context.close()
    runtime.database.close()


class Gateway:
    """Stand-in for the host's owner-message and Signoff readers."""

    def __init__(self, actor):
        self.actor, self.arguments = actor, None

    def resolve_invocation(self, kind, ref):
        return {"invocation_key": "test-owner-request-" + self.arguments["application_id"], "reference": ref, "allowed_kinds": [kind], "origin": "owner",
                "owner_principal_id": "synthetic-owner", "conversation_id": "synthetic-conversation",
                "executor": {"actor_id": self.actor, "actor_kind": "agent"}, "arguments": self.arguments,
                "source_text": "Please apply the accepted change.", "source_hash": "0" * 64}

    def resolve_response(self, binding, ref):
        return {"reference": ref, "state": "answered", "superseded_by_id": None,
                "owner_principal_id": "synthetic-owner", "response_key": "response-" + binding["id"],
                "message_ref": None, "answered_at": NOW, "notes": "",
                "selected_choice_ids": [next(k for k, v in binding["choice_actions"].items() if v != "later")]}


def respond(overseer, gateway, purpose, run, targets):
    request = {"provider": "qorqut_signoff", "signoff_id": str(uuid4()), "proposal_revision": 1,
               "payload_hash": "1" * 64}
    binding = {"schema_version": 1, "id": str(uuid4()), "purpose": purpose, "run_id": run, "targets": targets,
               "owner_scope": {"kind": "global", "project_id": None}, "request_key": "test-" + purpose + "-" + run,
               "request_ref": request,
               "choice_actions": {"review": {"yes": "accept"}, "plan": {"yes": "proceed"}}[purpose]}
    overseer.inputs.bind(binding, "test-bind-" + binding["id"])
    return overseer.apply_owner_response(
        binding["id"], {"reference": {**request, "status_revision": 1}, "interpretation": None},
        operation_id="test-answer-" + binding["id"], gateway=gateway)


def publishing_layer(root):
    """A small layer ready for ``prepare_application``: the shipped Overseer workflows, preferences and role
    skills, and two plugin packages with lookalike names."""
    import qorqut_agentic
    layer = AgenticLayer.initialize(root / "agentic", root / "state",
                                    git_user={"name": "Test", "email": "test@example.invalid"})
    shipped = Path(qorqut_agentic.__file__).parent / "resources/defaults"
    for source, target in (("overseer", "overseer"), ("user-preferences", "user-preferences"),
                           ("operations/imported-role-skills", "operations/imported-role-skills")):
        shutil.copytree(shipped / source, layer.root / target, dirs_exist_ok=True)
    for name in ("imported-email-management", "imported-email-management-2"):
        folder = layer.root / "plugins" / name
        folder.mkdir(parents=True)
        (folder / "agentic.yaml").write_text(
            f"schema_version: 1\nid: {name}\nname: Email\ndescription: Email.\nentries:\n  - id: email\n"
            "    kind: skill\n    description: Email.\n    when_to_use: Always.\n    path: SKILL.md\n")
        (folder / "SKILL.md").write_text("---\nname: email\ndescription: Email.\n---\nEmail.\n")
    for args in (["add", "-A"], ["commit", "-qm", "Seed the packages"]):  # an installer's commit
        subprocess.run(["git", "-C", str(layer.root), *args], check=True, capture_output=True)
    layer.overseer.applications.configure_runtime(worktrees_root=root / "worktrees", states_root=root / "states",
                                                  external_task_gateway=object())
    return layer


def prepare_publication(runtime, actor):
    """One accepted change in phase ``prepared``, the state just before publication."""
    layer = runtime.agentic_layer
    overseer, apps = layer.overseer, layer.overseer.applications
    gateway = Gateway(actor)
    proposal, delta = str(uuid4()), str(uuid4())
    source = {"provider": "synthetic", "kind": "message", "record_id": "m1", "revision": "1",
              "content_hash": "2" * 64, "origin_event_id": "e1", "episode_id": "p1", "actor_id": "synthetic-owner",
              "actor_kind": "owner", "occurred_at": NOW, "locator": {}, "scope": SCOPE, "availability": "available",
              "provenance": {"producer_id": None, "original_refs": [], "overseer_origin": False},
              "namespace": {"kind": "global", "project_id": None}}
    overseer.proposals.record({
        "schema_version": 1, "id": proposal, "extraction_run_id": "synthetic-extraction",
        "summary": "Add a synthetic note", "change_direction": "Add one preference file", "observed_fact": "Synthetic",
        "interpretation": "Synthetic", "scope": SCOPE, "target_refs": [], "origin_type": "direct_instruction",
        "sources": [{"ref": source, "role": "supporting"}], "created_at": NOW, "created_by": "test"}, "test-proposal")
    overseer.deltas.create({
        "schema_version": 1, "delta_id": delta, "revision": 1, "summary": "Add a synthetic note",
        "change_direction": "Add one preference file", "scope": SCOPE, "target_refs": [], "proposal_ids": [proposal],
        "support_summary": {"proposal_count": 1, "event_count": 1, "episode_count": 1, "event_refs": ["e1"],
                            "episode_refs": ["p1"]},
        "uncertainties": [], "ranking_reason": "Synthetic", "created_at": NOW, "created_by": "test"}, "test-delta")
    answer = respond(overseer, gateway, "review", "synthetic-review",
                     {"delta_id": delta, "delta_revision": 1, "application_id": None, "plan_revision": None})
    return prepare_application(layer, actor, answer["application_id"], {NOTE: TEXT})


def prepare_application(layer, actor, app, files):
    """One queued application brought to ``prepared`` with a draft that writes ``files`` (path to text, or None
    to delete the file)."""
    overseer, apps = layer.overseer, layer.overseer.applications
    gateway = Gateway(actor)
    gateway.arguments = {"application_id": app}
    delta = apps.get(app)["delta_id"]
    run = overseer.start_run("application", {"reference": {
        "provider": "synthetic", "kind": "owner_message", "id": app, "revision": "1"}},
        operation_id="test-run-" + app, gateway=gateway)["run_id"]
    base = layer.history.status()["head"]
    current = {path: layer._ctx.tree.digest(path).sha256 if layer._ctx.tree.kind(path) == "file" else None
               for path in files}
    changes = [{"kind": "file", "description": "Write the note", "path": path, "expected_sha256": current[path],
                "action": "delete" if files[path] is None else "edit" if current[path] else "create"} for path in files]
    plan = {"schema_version": 1, "delta_id": delta, "delta_revision": 1, "replaces_accepted_revision": None,
            "intended_outcome": "The note exists", "external_requirements": [], "changes": changes,
            "base": {"commit": base, "resource_hashes": {path: value for path, value in current.items() if value}},
            "checks": [{"id": "catalog", "phase": "post_merge", "kind": "catalog", "arguments": {}}]}
    revision = apps.get(app)["revision"]
    revision = apps.save_plan(app, plan, expected_revision=revision,
                              operation_id="test-plan-" + app)["application"]["revision"]
    respond(overseer, gateway, "plan", run, {"delta_id": delta, "delta_revision": 1, "application_id": app,
                                             "application_revision": revision, "plan_revision": 1})
    result = apps.prepare(app, expected_revision=apps.get(app)["revision"], operation_id="test-prepare-" + app)
    execution = result["execution"]
    draft = AgenticLayer.open(execution["worktree_path"], execution["state_path"])
    who = {"actor_id": actor, "actor_kind": "agent", "reason": "Synthetic change", "source_refs": ["delta:" + delta]}
    draft.authoring.apply(who, [{"op": change["action"], "path": change["path"],
                                 **({} if files[change["path"]] is None else {"content": files[change["path"]]}),
                                 **({"expected_sha256": change["expected_sha256"]} if change["expected_sha256"] else {})}
                                for change in changes])
    draft.history.commit("Synthetic draft", author={"name": "Test", "email": "test@example.invalid"})
    result = apps.prepare_merge(app, expected_revision=result["application"]["revision"],
                                operation_id="test-merge-" + app)
    return {"app": app, "revision": result["application"]["revision"], "base": base, "actor": actor,
            "candidate": result["execution"]["candidate_commit"], "who": who}


def publish(runtime, prepared, hook, fault):
    apps = runtime.agentic_layer.overseer.applications
    hooks = runtime.agentic_layer._ctx.hooks
    hooks[hook] = fault
    try:
        apps.publish(prepared["app"], expected_revision=prepared["revision"], operation_id="test-publish")
    finally:
        hooks.clear()


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class StoppedPublicationRecoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        commit = _commit()
        if commit is None or os.name != "posix":
            raise unittest.SkipTest("needs a Git checkout of the repository and a POSIX shell")
        temporary = Path(tempfile.mkdtemp()).resolve()
        cls.addClassCleanup(remove_tree, temporary)
        # Spaces, a quote and a letter outside ASCII: the printed command has to carry them.
        root = temporary / "Owner's Qorqbot ü"
        root.mkdir()
        from instance_template import seeded_instance
        cls.export = temporary / "export"
        cls.paths, created = seeded_instance(root / "instance", cls.export, repository=REPOSITORY, commit=commit)
        # An Overseer publishes in an installation that has run. A first start copies the extensions' parts into the
        # layer and commits them, which would move the head a change was prepared on. It runs in a process of its own:
        # one that has loaded the extensions of another export does not load these, and would copy nothing.
        first = subprocess.run([sys.executable, "-B", __file__, "first", str(cls.export), str(cls.paths.instance_root),
                                json.dumps({k: str(v) for k, v in cls.paths.components.items()})],
                               capture_output=True, text=True, timeout=300)
        if first.returncode:
            raise AssertionError(f"the first start failed: exit {first.returncode}\n{first.stderr[-6000:]}")
        runtime = build(cls.export, cls.paths)
        try:
            with runtime.owned_preparation():
                cls.prepared = prepare_publication(runtime, created["agents"]["learning-applier"])
        finally:
            close(runtime)
        cls.saved = temporary / "saved"
        shutil.copytree(cls.paths.instance_root, cls.saved, symlinks=True)
        cls.elsewhere = temporary / "elsewhere"
        # A package of the same name in the owner's current folder must not be the one that runs.
        (cls.elsewhere / "qorqut_agentic").mkdir(parents=True)
        (cls.elsewhere / "qorqut_agentic" / "__init__.py").write_text("raise SystemExit('the wrong package')\n")

    def setUp(self):
        shutil.rmtree(self.paths.instance_root)
        shutil.copytree(self.saved, self.paths.instance_root, symlinks=True)

    # ------------------------------------------------------------------ the instance
    @property
    def lock(self):
        return self.paths.runtime / "instance-lifetime.lock"

    def cut(self, point, how="crash"):
        runtime = build(self.export, self.paths)
        try:
            with runtime.owned_preparation():
                publish(runtime, self.prepared, point, interrupt if how == "crash" else disk_full)
        except (Interrupted, OSError):
            pass
        else:
            self.fail("the publication was not interrupted")
        finally:
            close(runtime)

    def refused(self):
        """The command a start refuses with."""
        with self.assertRaises(DomainError) as caught:
            close(build(self.export, self.paths))
        self.assertEqual(caught.exception.code, "agentic_installation_invalid")
        return self.command_in(str(caught.exception))

    def command_in(self, text):
        self.assertIn(REFUSED, text)
        self.assertNotIn("offline upgrade", text)
        line = text.split(REFUSED, 1)[1].split(AFTER, 1)[0]
        self.assertNotIn("\n", line)
        return line

    def starts(self):
        runtime = build(self.export, self.paths)
        runtime.start()
        try:
            self.assertFalse(runtime.agentic_layer.recovery_required)
            self.assertTrue(runtime.agentic_layer.catalog.validate()["valid"])
        finally:
            stop_runtime(runtime)
            close(runtime)

    # ------------------------------------------------------------------ the command
    def environment(self):
        return {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "LANG": "C.UTF-8"}

    def shell(self, line):
        done = subprocess.run(["/bin/sh", "-c", line], cwd=self.elsewhere, env=self.environment(),
                              capture_output=True, text=True, timeout=120)
        try:
            return json.loads(done.stdout)
        except ValueError:
            self.fail(f"the command gave no answer: exit {done.returncode} {done.stderr[-2000:]}")

    def words(self, line):
        """The options of a printed command, as the shell reads them."""
        words = shlex.split(line.split(" | ", 1)[1])
        return words[words.index("qorqut_agentic") + 1:]

    def line(self):
        from qorqut.agentic.recovery_command import recovery_command
        return recovery_command(self.paths)

    def portable(self, options, operation="lifecycle.recover"):
        done = subprocess.run([sys.executable, "-B", "-m", "qorqut_agentic", *options],
                              input=json.dumps({"operation": operation, "arguments": {}}), capture_output=True,
                              text=True, timeout=120)
        return json.loads(done.stdout)

    def with_option(self, options, name, value):
        options = list(options)
        if value is None:
            del options[options.index(name):options.index(name) + 2]
        else:
            options[options.index(name) + 1] = str(value)
        return options

    # ------------------------------------------------------------------ what is there
    def database(self):
        found = [f for f in self.paths.agentic_runtime.iterdir()
                 if f.is_file() and f.read_bytes().startswith(b"SQLite format 3")]
        self.assertEqual(len(found), 1)
        return found[0]

    def sql(self, statement, values=()):
        connection = sqlite3.connect(self.database())
        try:
            with connection:
                return connection.execute(statement, values).fetchall()
        finally:
            connection.close()

    def git(self, *arguments):
        return subprocess.run(["git", "-C", str(self.paths.agentic_root), *arguments], capture_output=True,
                              text=True, check=True).stdout.strip()

    def everything(self):
        """Every saved row, every authored file and every ref. The diagnostics of a refused recovery are left out."""
        connection = sqlite3.connect(self.database())
        try:
            rows = {}
            for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                columns = [c[1] for c in connection.execute(f'PRAGMA table_info("{table}")')
                           if c[1] != "observed_errors"]
                chosen = ",".join(f'"{c}"' for c in columns)
                rows[table] = sorted(repr(row) for row in connection.execute(f'SELECT {chosen} FROM "{table}"'))
        finally:
            connection.close()
        files = {str(f.relative_to(self.paths.agentic_root)): f.read_bytes()
                 for f in self.paths.agentic_root.rglob("*") if f.is_file() and ".git" not in f.parts}
        return rows, files, self.git("for-each-ref"), self.git("rev-parse", "HEAD")

    def assert_published_once(self):
        self.assertEqual(self.git("rev-list", "--count", f"{self.prepared['base']}..HEAD"), "1")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.prepared["candidate"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual((self.paths.agentic_root / NOTE).read_text(), TEXT)
        self.assertEqual(self.sql("SELECT stage FROM overseer_publications"), [("merged",)])
        self.assertEqual(self.sql("SELECT phase FROM delta_applications"), [("merged",)])
        events = self.sql("SELECT change_id, actor_id, actor_kind, trust FROM changes WHERE kind='overseer_publication'")
        self.assertEqual(len(events), 1)
        # Whose change it was, written by the command and not by the host.
        self.assertEqual(events[0][1:], (self.prepared["actor"], "agent", "caller_supplied"))
        # The record shows that a recovery finished it.
        self.assertEqual(self.sql("SELECT operation_id FROM overseer_operations WHERE operation_id LIKE "
                                  "'offline-recovery:%'"), [("offline-recovery:" + events[0][0],)])

    def assert_names_this_instance(self, options):
        """The printed command is complete: this installation's own paths and nothing to fill in."""
        given = dict(zip(options[::2], options[1::2]))
        given.pop("--git-executable", None)
        self.assertEqual(given, {
            "--root": str(self.paths.agentic_root), "--state": str(self.paths.agentic_runtime),
            "--instance-lock": str(self.lock),
            "--overseer-worktrees": str(self.paths.operations / ".agentic-worktrees"),
            "--overseer-states": str(self.paths.runtime / "agentic-worktrees")})

    # ------------------------------------------------------------------ the tests
    def test_direct_instruction_publishes_a_scoped_rule_and_records_its_commit(self):
        from qorqut.experience.instructions import Instructions

        runtime = build(self.export, self.paths)
        try:
            with runtime.owned_preparation():
                apps = runtime.agentic_layer.overseer.applications
                apps.publish(self.prepared["app"], expected_revision=self.prepared["revision"],
                             operation_id="test-publish-scoped-rule")
                app = apps.get(self.prepared["app"])
                evidence = Instructions(runtime.experience).publication(
                    {"subject_kind": "directive", "application_id": self.prepared["app"],
                     "revision": self.prepared["candidate"]}, {})
                self.assertEqual(evidence["change_id"], app["merge"]["change_id"])
                self.assertEqual(evidence["revision"], self.prepared["candidate"])
        finally:
            close(runtime)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.prepared["candidate"])
        self.assertEqual(self.git("show", "HEAD:" + NOTE), TEXT.strip())
        self.assertEqual((self.paths.agentic_root / NOTE).read_text(), TEXT)

    def check_point(self, point, how):
        self.cut(point, how)
        line = self.refused()
        options = self.words(line)
        self.assert_names_this_instance(options)
        status = self.portable(options, "lifecycle.recovery_status")["result"]
        self.assertTrue(status["required"] and status["resolvable"], status)
        [pending] = status["pending"]
        self.assertEqual((pending["kind"], pending["application_id"], pending["actor_id"], pending["stage"]),
                         ("overseer_publication", self.prepared["app"], self.prepared["actor"], "publishing"))

        first = self.shell(line)
        self.assertTrue(first["ok"], first)
        self.assertTrue(first["result"]["recovered"])
        self.assertEqual([c["kind"] for c in first["result"]["changes"]], ["overseer_publication"])
        self.assertEqual(first["result"]["message"], "Start Qorqbot again.")
        self.assert_published_once()

        after = self.everything()
        second = self.shell(line)
        self.assertEqual((second["ok"], second["result"]["recovered"], second["result"]["changes"]), (True, False, []))
        self.assertEqual(second["result"]["message"],
                         "Nothing needed to be finished; nothing was changed. Start Qorqbot again.")
        self.assertEqual(self.everything(), after)
        self.starts()
        self.assert_published_once()

    def test_cut_off_after_the_intent(self):
        self.check_point(INTENT, "crash")

    def test_cut_off_after_the_git_merge(self):
        self.check_point(GIT, "crash")

    def test_cut_off_before_the_final_record(self):
        self.check_point(FINALIZE, "crash")

    def test_an_error_after_the_intent_then_stopped(self):
        self.check_point(INTENT, "error")

    def test_an_error_after_the_git_merge_then_stopped(self):
        self.check_point(GIT, "error")

    def test_an_error_before_the_final_record_then_stopped(self):
        self.check_point(FINALIZE, "error")

    def cut_off_in_git(self, staged, locks):
        """The state a kill inside ``git merge`` leaves, prepared by hand: the file written, perhaps staged, and Git's locks."""
        self.cut(INTENT)
        if staged is not None:
            (self.paths.agentic_root / NOTE).parent.mkdir(parents=True, exist_ok=True)
            (self.paths.agentic_root / NOTE).write_text(TEXT)
            if staged:
                self.git("add", NOTE)
        made = [self.paths.agentic_root / ".git" / name for name in locks]
        for lock in made:
            lock.touch()
        return made

    def test_cut_off_inside_the_git_merge(self):
        branch = "refs/heads/agentic.lock"
        for name, staged, locks in (("while files are written", None, ["index.lock"]), ("with the file there", False, ["index.lock"]),
                                    ("after the index", True, []), ("during the branch", True, ["HEAD.lock", branch])):
            with self.subTest(name):
                self.setUp()
                made = self.cut_off_in_git(staged, locks)
                line, before = self.line(), self.everything()
                for moment in ([time.time(), time.time() + 3600] if made else []):    # too young, and from the future
                    for lock in made:
                        os.utime(lock, (moment, moment))
                    answer = self.shell(line)
                    self.assertFalse(answer["ok"], answer)
                    self.assertEqual(answer["message"], "Git is still finishing an earlier step. Nothing was changed. Wait 10 "
                                                        "minutes, then run this command again.")
                    self.assertEqual((self.everything(), [lock.exists() for lock in made]), (before, [True] * len(made)))
                for lock in made:
                    os.utime(lock, (time.time() - 700,) * 2)
                answer = self.shell(line)
                self.assertTrue(answer["ok"], answer)
                self.assertFalse(any(lock.exists() for lock in made))
                self.assert_published_once()
                self.starts()

    def test_cut_off_inside_the_git_merge_and_then_changed_by_somebody(self):
        for name, path, text in (("the file itself", NOTE, "Somebody"), ("another file", "user-preferences/other.md", "Somebody")):
            with self.subTest(name):
                self.setUp()
                lock, = self.cut_off_in_git(True, ["index.lock"])
                os.utime(lock, (time.time() - 700,) * 2)
                (self.paths.agentic_root / path).write_text(text)
                before = self.everything()
                answer = self.shell(self.line())
                self.assertEqual((answer["ok"], answer.get("message")), (False, UNFINISHED), answer)
                self.assertEqual((self.everything(), lock.exists()), (before, True))

    def test_the_running_service_library_call_does_not_touch_a_publication(self):
        self.cut(GIT)
        before = self.everything()
        layer = AgenticLayer.open(self.paths.agentic_root, self.paths.agentic_runtime,
                                  attribution_source="host_authenticated")
        layer.overseer.applications.configure_runtime(
            worktrees_root=self.paths.operations / ".agentic-worktrees",
            states_root=self.paths.runtime / "agentic-worktrees", external_task_gateway=None)
        answer = cli.dispatch(layer, {"operation": "lifecycle.recover", "arguments": {}})
        self.assertFalse(answer["recovered"])
        self.assertEqual(cli.dispatch(layer, {"operation": "lifecycle.recovery_status", "arguments": {}})["pending"], [])
        self.assertEqual(self.everything(), before)

    def test_refused_with_nothing_changed(self):
        self.cut(INTENT)
        options = self.words(self.line())
        before = self.everything()

        def refused(changed, code):
            answer = self.portable(changed)
            self.assertFalse(answer["ok"], answer)
            self.assertEqual(answer["error"]["code"], code, answer)
            self.assertEqual("message" in answer, code == "publication_recovery_required")    # only when the recovery itself failed
            self.assertEqual(self.everything(), before)
            return answer["error"]

        names = ["--overseer-worktrees", "--overseer-states", "--instance-lock"]
        bare = options
        for name in names:
            bare = self.with_option(bare, name, None)
        error = refused(bare, "invalid_request")
        self.assertEqual(error["details"]["missing_options"], names)
        for name in names:
            self.assertIn(name, error["message"])
            self.assertIn(name, refused(self.with_option(options, name, None), "invalid_request")["message"])

        for name in names[:2]:
            refused(self.with_option(options, name, self.elsewhere / "no such folder"), "invalid_request")
            refused(self.with_option(options, name, self.elsewhere), "publication_recovery_required")

        link = self.elsewhere / "link.lock"
        link.symlink_to(self.lock)
        self.addCleanup(link.unlink)
        for wrong in (self.elsewhere / "no.lock", str(self.lock) + ".", self.elsewhere, link,
                      self.elsewhere / "no folder" / "x.lock"):
            error = refused(self.with_option(options, "--instance-lock", wrong), "invalid_request")
            self.assertIn("--instance-lock", error["message"])
        self.assertFalse(os.path.lexists(self.elsewhere / "no.lock"))
        self.assertFalse(os.path.lexists(str(self.lock) + "."))

    def test_refused_when_the_saved_publication_or_a_file_changed(self):
        for point in (INTENT, GIT):
            for what in ("file_hashes", "candidate_commit", "file"):
                with self.subTest(point=point, what=what):
                    self.setUp()
                    self.cut(point)
                    if what == "file":
                        (self.paths.agentic_root / NOTE).parent.mkdir(parents=True, exist_ok=True)
                        (self.paths.agentic_root / NOTE).write_text("Someone else's text.\n")
                    elif what == "candidate_commit":
                        self.sql("UPDATE overseer_publications SET candidate_commit=?", (self.prepared["base"],))
                    else:
                        [(saved,)] = self.sql("SELECT file_hashes FROM overseer_publications")
                        files = json.loads(saved)
                        files[0]["after_sha256"] = "f" * 64
                        self.sql("UPDATE overseer_publications SET file_hashes=?", (json.dumps(files),))
                    before = self.everything()
                    answer = self.shell(self.line())
                    self.assertFalse(answer["ok"], answer)
                    self.assertEqual(answer["error"]["code"], "publication_recovery_required", answer)
                    self.assertEqual(answer["error"]["details"]["application_id"], self.prepared["app"])
                    self.assertEqual((list(answer), answer["message"]), (["ok", "error", "message"], UNFINISHED))
                    self.assertEqual(self.everything(), before)

    def helper(self, *arguments, errors=subprocess.PIPE):
        process = subprocess.Popen([sys.executable, "-B", __file__, *map(str, arguments)], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=errors, text=True)

        def end():
            if process.poll() is None:
                process.kill()
            if process.stdin.closed:
                process.stdin = None    # communicate() would flush it
            process.communicate()
        self.addCleanup(end)
        return process

    def test_the_command_killed_halfway_leaves_the_lock_free_and_a_second_run_finishes(self):
        for point in (GIT, FINALIZE):
            with self.subTest(point=point):
                self.setUp()
                self.cut(INTENT)
                line = self.line()
                process = self.helper("die", point, *self.words(line))
                process.communicate(json.dumps({"operation": "lifecycle.recover", "arguments": {}}), timeout=120)
                self.assertEqual(process.returncode, 77)
                self.assertEqual(self.git("rev-parse", "HEAD"), self.prepared["candidate"])
                answer = self.shell(line)
                self.assertTrue(answer["ok"] and answer["result"]["recovered"], answer)
                self.assert_published_once()
                self.starts()

    def test_refused_while_qorqbot_runs(self):
        # A service logs more than a pipe nobody reads can hold.
        errors = tempfile.TemporaryFile("w+")
        self.addCleanup(errors.close)
        process = self.helper("serve", self.export, self.paths.instance_root, json.dumps(self.prepared),
                              json.dumps({k: str(v) for k, v in self.paths.components.items()}), errors=errors)
        if process.stdout.readline().strip() != "READY":
            process.wait(timeout=120)
            errors.seek(0)
            self.fail(f"the service did not start: exit {process.returncode}\n{errors.read()[-6000:]}")
        before = self.everything()
        answer = self.shell(self.line())
        self.assertEqual((answer["ok"], answer["error"]["code"]), (False, "instance_in_use"), answer)
        self.assertNotIn("message", answer)                           # Qorqbot runs; nothing has failed
        self.assertEqual(self.everything(), before)
        # A second start beside the running one is refused with the same words.
        self.refused()
        process.communicate("stop\n", timeout=120)
        self.assertEqual(process.returncode, 0)
        self.assertTrue(self.shell(self.line())["ok"])
        self.assert_published_once()

    def held_command(self, place):
        """The printed command's options, running and paused at ``place`` until it is signalled."""
        process = self.helper("hold", place, *self.words(self.line()))
        process.stdin.write(json.dumps({"operation": "lifecycle.recover", "arguments": {}}) + "\n")
        process.stdin.close()
        self.assertEqual(process.stderr.readline().strip(), "HELD")
        return process

    def assert_start_refused_as_in_use(self):
        runtime = None
        with self.assertRaises(DomainError) as caught:
            runtime = build(self.export, self.paths)
            runtime.start()
        if runtime is not None:
            close(runtime)
        self.assertEqual(caught.exception.code, "instance_in_use")

    def finish(self, process):
        process.send_signal(signal.SIGUSR1)
        self.assertTrue(json.loads(process.stdout.readline())["ok"])
        process.wait(timeout=120)
        self.assert_published_once()
        self.starts()

    def test_a_start_while_the_command_works_is_refused_as_in_use(self):
        self.cut(INTENT)
        process = self.held_command(FINALIZE)
        before = self.everything()
        self.assert_start_refused_as_in_use()
        self.assertEqual(self.everything(), before)
        self.finish(process)

    def test_the_command_keeps_the_lock_until_it_has_answered(self):
        self.cut(INTENT)
        process = self.held_command("answer")
        self.assert_start_refused_as_in_use()
        self.finish(process)

    def test_a_busy_authoring_lock_without_a_running_qorqbot_is_refused_as_before(self):
        from qorqut_agentic.store import Store
        with Store(self.paths.agentic_runtime).lock(exclusive=True):
            holder = self.helper("start", self.export, self.paths.instance_root,
                                 json.dumps({k: str(v) for k, v in self.paths.components.items()}))
            output, _ = holder.communicate(timeout=120)
        self.assertEqual(output.split()[0], "agentic_installation_invalid", output)
        self.assertIn("offline upgrade", output)

    def test_a_refused_start_leaves_the_lock_file(self):
        self.cut(INTENT)
        inode = self.lock.stat().st_ino
        self.refused()
        self.assertEqual(self.lock.stat().st_ino, inode)

    def test_a_reader_of_the_installation_makes_no_lock_file(self):
        from qorqut.agentic.installation import open_installation
        self.cut(INTENT)
        self.lock.unlink()
        with self.assertRaises(DomainError):
            open_installation(self.paths, ())
        self.assertFalse(os.path.lexists(self.lock))

    # ------------------------------------------------------------------ the real service
    def service(self, log):
        config = Path(log).parent / "extensions.json"
        config.write_text(json.dumps({"extensions": []}))
        port = free_port()
        arguments = [sys.executable, "-B", "-m", "qorqut.service", "--workspace", str(self.export),
                     "--instance-root", str(self.paths.instance_root), "--extensions-config", str(config),
                     "--host", "127.0.0.1", "--port", str(port)]
        for name, location in self.paths.components.items():
            arguments += ["--component", f"{name}={location}"]
        with open(log, "wb") as stream:
            process = subprocess.Popen(arguments, stdout=stream, stderr=subprocess.STDOUT)

        def end():
            if process.poll() is None:
                process.kill()
                process.wait()
        self.addCleanup(end)
        return process, port

    def test_the_line_of_a_refused_service_start_repairs_an_instance_that_lacks_the_lock_file(self):
        self.cut(GIT)
        self.lock.unlink()
        folder = self.elsewhere.parent
        process, _ = self.service(folder / "refused.log")
        self.assertEqual(process.wait(timeout=180), 1)
        line = self.command_in((folder / "refused.log").read_text())
        self.assertTrue(self.lock.is_file())
        answer = self.shell(line)
        self.assertTrue(answer["ok"] and answer["result"]["recovered"], answer)
        self.assert_published_once()
        process, port = self.service(folder / "started.log")
        deadline = time.monotonic() + 180
        while True:
            self.assertIsNone(process.poll(), (folder / "started.log").read_text()[-3000:])
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                self.assertLess(time.monotonic(), deadline, "the service did not open its port")
                time.sleep(0.2)
        process.terminate()
        process.wait(timeout=60)

    # ------------------------------------------------------------------ both kinds
    def both_pending(self):
        """A cut-off publication and a cut-off authoring change at once. The product cannot reach this: publishing and
        authoring each refuse while the other is pending. The publication is hidden while the change is made."""
        self.cut(INTENT)
        self.sql("UPDATE overseer_publications SET stage='superseded'")
        layer = AgenticLayer.open(self.paths.agentic_root, self.paths.agentic_runtime)
        layer._ctx.hooks["after_journal"] = interrupt
        with self.assertRaises(Interrupted):
            layer.authoring.apply(self.prepared["who"], [
                {"op": "create", "path": "user-preferences/control.md", "content": "Control.\n"}])
        self.sql("UPDATE overseer_publications SET stage='publishing'")

    def test_both_kinds_are_finished_publication_first(self):
        self.both_pending()
        options = self.words(self.line())
        status = self.portable(options, "lifecycle.recovery_status")["result"]
        self.assertEqual([p["kind"] for p in status["pending"]], ["overseer_publication", "apply"])
        answer = self.portable(options)
        self.assertEqual([c["kind"] for c in answer["result"]["changes"]], ["overseer_publication", "apply"])
        self.assertEqual((self.paths.agentic_root / NOTE).read_text(), TEXT)
        self.assertEqual((self.paths.agentic_root / "user-preferences/control.md").read_text(), "Control.\n")
        self.starts()

    def test_a_change_that_cannot_be_completed_stops_both(self):
        self.both_pending()
        (self.paths.agentic_root / "user-preferences/control.md").write_text("Someone else's text.\n")
        before = self.everything()
        answer = self.portable(self.words(self.line()))
        self.assertEqual((answer["error"]["code"], answer["message"]), ("recovery_conflict", UNFINISHED), answer)
        self.assertEqual(self.everything(), before)

    def test_a_change_that_fails_after_the_publication_says_what_is_done(self):
        from qorqut_agentic.authoring import Authoring
        self.both_pending()
        line = self.refused()
        options = self.words(line)
        roots = dict(zip(options[::2], options[1::2]))
        with mock.patch.object(Authoring, "recover", side_effect=OSError(28, "Synthetic: no space left on device")):
            with self.assertRaises(cli.AgenticError) as caught:
                cli.execute({"operation": "lifecycle.recover", "arguments": {}}, root=roots["--root"],
                            state=roots["--state"], overseer_worktrees=roots["--overseer-worktrees"],
                            overseer_states=roots["--overseer-states"], instance_lock=roots["--instance-lock"])
        self.assertIn("publication is finished", str(caught.exception))
        self.assertEqual(len(caught.exception.details["finished_change_ids"]), 1)
        self.assertEqual(self.sql("SELECT stage FROM overseer_publications"), [("merged",)])
        self.assertEqual(self.sql("SELECT count(*) FROM pending_changes"), [(1,)])
        # The next start names the same command, and the same line finishes the rest.
        self.assertEqual(self.refused(), line)
        self.assertTrue(self.shell(line)["result"]["recovered"])
        self.starts()


class CutOffMergeTest(unittest.TestCase):
    """Every mixture of old and new approved files that a cut-off fast-forward can leave, on a small repository."""
    OLD = {"user-preferences/edited.md": "old\n", "user-preferences/removed.md": "old\n", "user-preferences/run.sh": "same\n",
           "user-preferences/kept.md": "kept\n"}
    NEW = {"user-preferences/edited.md": "new\n", "user-preferences/added.md": "new\n", "user-preferences/run.sh": "same\n",
           "user-preferences/kept.md": "kept\n"}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "authored"
        self.root.mkdir()
        self.git = GitRunner(shutil.which("git"), self.root, folder.name)
        self.git.run(["init", "-q", "-b", "agentic"])
        for name in ("user.name", "user.email"):
            self.git.run(["config", name, "test@example.invalid"])
        (self.root / "user-preferences").mkdir()
        self.write(self.OLD)
        self.base = self.commit()
        self.write(self.NEW)
        (self.root / "user-preferences/run.sh").chmod(0o755)
        self.candidate = self.commit()
        self.work = PublicationExecutor.__new__(PublicationExecutor)
        self.work.ctx = SimpleNamespace(tree=SafeTree(self.root))
        self.files = PublicationExecutor._publication_files(self.work, self.git, self.base, self.candidate)

    def write(self, texts, names=None):
        for name in names or {*self.OLD, *self.NEW}:
            path = self.root / name
            path.unlink(missing_ok=True)
            if name in texts:
                path.write_text(texts[name])

    def commit(self):
        self.git.run(["add", "-A"])
        self.git.run(["commit", "-q", "-m", "Synthetic"])
        return self.git.text(["rev-parse", "HEAD"]).strip()

    def state(self):
        files = {path.name: (path.read_text(), path.stat().st_mode & 0o777) for path in (self.root / "user-preferences").iterdir()}
        return files, self.git.text(["rev-parse", "HEAD"]), self.git.text(["ls-files", "-s"]), \
            sorted(path.name for path in (self.root / ".git").rglob("*.lock"))

    def cut_off(self, written, staged):
        """HEAD at the base, these files already new, and the index old or new."""
        self.git.run(["reset", "-q", "--hard", self.base])
        self.write(self.NEW, written)
        if "user-preferences/run.sh" in written:
            (self.root / "user-preferences/run.sh").chmod(0o755)
        if staged:
            self.git.run(["read-tree", self.candidate])

    def finish(self):
        PublicationExecutor._finish_cut_off_merge(self.work, self.git, self.base, self.candidate, self.files)

    def test_every_mixture_is_finished(self):
        names = [item["path"] for item in self.files]
        self.assertEqual(len(names), 4)
        for chosen in range(2 ** len(names)):
            written = [name for number, name in enumerate(names) if chosen >> number & 1]
            for staged in (False, True):
                if not written and not staged:
                    continue
                with self.subTest(written=written, staged=staged):
                    self.cut_off(written, staged)
                    self.finish()
                    self.assertEqual(self.git.text(["rev-parse", "HEAD"]).strip(), self.candidate)
                    self.assertEqual(self.git.text(["status", "--porcelain"]), "")
                    self.assertEqual((self.root / "user-preferences/edited.md").read_text(), "new\n")

    def test_a_lock_left_after_the_branch_moved_is_removed(self):
        self.git.run(["reset", "-q", "--hard", self.candidate])
        (self.root / "user-preferences/kept.md").write_text("Somebody\n")      # not part of the publication
        lock = self.root / ".git/HEAD.lock"
        lock.touch()
        os.utime(lock, (time.time() - 700,) * 2)
        self.finish()
        self.assertFalse(lock.exists())
        self.assertEqual((self.root / "user-preferences/kept.md").read_text(), "Somebody\n")

    def test_anything_else_is_refused_with_nothing_changed(self):
        def write(name, text="Somebody\n"):
            return lambda: (self.root / "user-preferences" / name).write_text(text)

        def stage(name):
            def act():
                write(name)()
                self.git.run(["add", "user-preferences/" + name])
                (self.root / "user-preferences" / name).write_text(self.NEW.get("user-preferences/" + name, ""))
            return act
        cases = {"a half-written new file": write("edited.md", "ne"), "a changed old file": write("removed.md"),
                 "another file changed": write("kept.md"), "another file added": write("more.md"),
                 "other content staged": stage("edited.md"), "another file staged": stage("kept.md"),
                 "another mode": lambda: (self.root / "user-preferences/edited.md").chmod(0o755),
                 "a folder in its place": lambda: ((self.root / "user-preferences/added.md").unlink(),
                                                   (self.root / "user-preferences/added.md").mkdir())}
        for name, act in cases.items():
            with self.subTest(name):
                folder = self.root / "user-preferences/added.md"
                if folder.is_dir():
                    folder.rmdir()
                (self.root / "user-preferences/more.md").unlink(missing_ok=True)
                self.cut_off(["user-preferences/edited.md", "user-preferences/added.md"], False)
                act()
                lock = self.root / ".git/index.lock"
                lock.touch()
                os.utime(lock, (time.time() - 700,) * 2)
                if folder.is_dir():
                    self.assertRaises(AgenticError, self.finish)
                    self.assertTrue(lock.exists() and folder.is_dir())
                else:
                    before = self.state()
                    with self.assertRaises(AgenticError) as caught:
                        self.finish()
                    self.assertEqual((caught.exception.code, self.state()), ("publication_recovery_required", before))
                lock.unlink()


# ---------------------------------------------------------------------- helper processes
def first(export, instance, components):
    """The first start of an installation, and its stop."""
    from qorqut.instance_paths import InstancePaths
    runtime = build(Path(export), InstancePaths(Path(instance), json.loads(components)))
    try:
        runtime.start()
        stop_runtime(runtime)
    finally:
        close(runtime)
    return 0


def serve(export, instance, prepared, components):
    """A real running Qorqbot whose publication failed: the lifetime the service takes is held until told to stop."""
    from qorqut.instance_paths import InstancePaths
    runtime = build(Path(export), InstancePaths(Path(instance), json.loads(components)))
    runtime.start()
    try:
        try:
            publish(runtime, json.loads(prepared), GIT, disk_full)
        except OSError:
            print("READY", flush=True)
        sys.stdin.readline()
    finally:
        stop_runtime(runtime)
        close(runtime)
    return 0


def die(point, *options):
    """The portable command, killed where ``point`` stands."""
    from qorqut_agentic.core import LayerContext
    made = LayerContext.__init__

    def with_hook(self, *args, **kwargs):
        made(self, *args, **kwargs)
        self.hooks[point] = lambda **_: os._exit(77)
    LayerContext.__init__ = with_hook
    return cli.main(list(options))


def start(export, instance, components):
    """A start that is expected to be refused; prints the code and the text."""
    from qorqut.instance_paths import InstancePaths
    try:
        close(build(Path(export), InstancePaths(Path(instance), json.loads(components))))
    except DomainError as error:
        print(error.code, error)
    return 0


def hold(place, *options):
    """The portable command, paused at a hook, or after its work and before it writes the answer (``answer``)."""
    from qorqut_agentic.core import LayerContext
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})

    def wait():
        print("HELD", file=sys.stderr, flush=True)
        signal.sigwait({signal.SIGUSR1})

    if place == "answer":
        execute = cli.execute

        def then_wait(*args, **kwargs):
            result = execute(*args, **kwargs)
            wait()
            return result
        cli.execute = then_wait
    else:
        made = LayerContext.__init__

        def with_hook(self, *args, **kwargs):
            made(self, *args, **kwargs)
            self.hooks[place] = lambda **_: wait()
        LayerContext.__init__ = with_hook
    return cli.main(list(options))


if __name__ == "__main__":
    if sys.argv[1:2] and sys.argv[1] in ("first", "serve", "die", "hold", "start"):
        sys.exit({"first": first, "serve": serve, "die": die, "hold": hold, "start": start}[sys.argv[1]](*sys.argv[2:]))
    unittest.main()
