from __future__ import annotations

import json
import os
from itertools import combinations
from pathlib import Path

from ..errors import NotFoundError
from ..files import split_path
from ..layout import require_editable
from ..util import check_operation_id, ensure, loads
from .appstate import (ApplicationState, application_row, events, is_held, is_settled, last_run, live_delta, plan_row,
                       uncertain_precheck, unresolved_need)
from .checks import CheckExecutor, requirements_met
from .publication import PublicationExecutor
from .records import array, canonical, is_reserved, must, mutate, number, obj, one, saved_record, text, uuid, valid
from .repository import git_for, is_at, is_real
from .satisfaction import SatisfactionExecutor
from .support import request_keys


def _not_executable(ok, message, **details):
    must(ok, "owner_input_required", message, reason="plan_not_executable", **details)


class Applications(SatisfactionExecutor, CheckExecutor, PublicationExecutor, ApplicationState):
    def __init__(self, ctx):
        super().__init__(ctx)
        self._worktrees_root = self._states_root = self._external_task_gateway = None

    def configure_runtime(self, *, worktrees_root, states_root, external_task_gateway, satisfaction_gateway=None):
        """The gateways are the host's; either may be ``None``."""
        self.ctx.require_no_check_mutation()
        roots = []
        for name, given in (("worktrees_root", worktrees_root), ("states_root", states_root)):
            valid(isinstance(given, (str, os.PathLike)) and os.path.isabs(given), name, "must be an absolute path")
            roots.append(Path(os.path.abspath(given)))
            valid(is_real(roots[-1]), name, "must not contain symlinks")
        valid(not any(first == second or first in second.parents or second in first.parents for first, second in combinations(
            [*roots, self.ctx.root, self.ctx.store.state_dir.resolve()], 2)), "runtime roots", "must be disjoint")
        self._worktrees_root, self._states_root = roots
        self._external_task_gateway = external_task_gateway
        self.ctx.satisfaction_gateway = satisfaction_gateway
        return self

    def _configured(self):
        must(self._worktrees_root and self._states_root, "owner_input_required", "application runtime is not configured")
        must(is_real(self._worktrees_root, self._states_root), "invalid_state_path", "runtime root contains a symlink")

    def _current(self, conn, application_id, expected_revision):
        """The application and its agreed plan, refused unless both and the run behind them stand."""
        uuid(application_id, "application_id")
        number(expected_revision, "expected_revision")
        app = application_row(conn, application_id)
        must(app["revision"] == expected_revision, "stale_revision", "application revision changed")
        delta = live_delta(conn, app)
        must(delta and delta["current_revision"] == app["accepted_revision"], "owner_input_required",
             "current accepted application and running admitted workflow required")
        plan = plan_row(conn, application_id, app["plan_revision"])
        must(plan and app["agreement_ref"], "owner_input_required", "agreed plan required")
        plan = json.loads(plan["record"])
        must(plan["delta_revision"] == app["accepted_revision"], "stale_revision", "plan is stale")
        return app, plan

    def _draft(self, application_id, revision):
        plan = f"plan-{revision}"
        return {"worktree_path": str(self._worktrees_root / application_id / plan / "worktree"),
                "state_path": str(self._states_root / application_id / plan), "branch": f"overseer/{application_id}/{plan}"}

    def _validate_execution(self, execution):
        uuid(execution["application_id"], "application_id")
        number(execution["plan_revision"], "plan_revision")
        draft = self._draft(execution["application_id"], execution["plan_revision"])
        must(all(execution[name] == value for name, value in draft.items())
             and is_real(Path(draft["worktree_path"]), Path(draft["state_path"])), "publication_recovery_required",
             "draft ownership does not match runtime configuration")

    @staticmethod
    def _executable_plan(plan):
        changes = plan["changes"]
        require_editable(change["path"] for change in changes if change.get("path"))
        seen = set()
        for change in changes:
            path = change.get("path")
            _not_executable(path, "plan has unresolved local targets")
            split_path(path)
            _not_executable(path not in seen, "plan repeats a local path", path=path)
            seen.add(path)
            _not_executable(change["action"] == "create" or plan["base"]["resource_hashes"].get(path) == change[
                "expected_sha256"], "plan lacks the agreed base hash", path=path)
        _not_executable(not changes or any(check["phase"] == "post_merge" for check in plan["checks"]),
                        "local changes require a post-merge check")

    def publication_checks_passed(self, application_id, change_id):
        with self.ctx.store.reader() as conn:
            app = one(conn, "SELECT * FROM delta_applications WHERE id=? AND json_extract(merge, '$.change_id')=?",
                      application_id, change_id)
            plan = app and plan_row(conn, application_id, app["plan_revision"])
            return bool(plan and self._passed_post_merge(conn, app, json.loads(plan["record"])))

    @staticmethod
    def _passed_post_merge(conn, app, plan):
        """Whether the newest checks of the merged commit passed, judged by the saved records alone."""
        def is_own(run):  # a check run counts only under its own event ID
            return (saved_record(conn, "overseer_application_events", run.get("id")) or {}).get("check_run") == run

        merge = loads(app["merge"])
        expected = [[check["id"], check["kind"]] for check in plan["checks"] if check["phase"] == "post_merge"]
        if not merge or not expected:
            return False
        commit = merge.get("merged_commit")
        publication = one(conn, "SELECT candidate_tree FROM overseer_publications WHERE application_id=? AND change_id=? AND "
                          "candidate_commit=? AND stage IN ('merged','complete')", app["id"], merge.get("change_id"), commit)
        wanted = {"phase": "post_merge", "plan_revision": app["plan_revision"], "checked_commit": commit}
        history = events(conn, app["id"])
        run = last_run(history, **wanted)
        if not publication or not run or not is_own(run) or run.get("checked_tree") != publication["candidate_tree"]:
            return False
        if run.get("state") == "uncertain":
            run = next((event["check_run"] for event in reversed(history) if event.get("type") == "check_run_reconciliation"
                        and event.get("reconciles_check_run_id") == run["id"] and is_own(event["check_run"])), {})
        receipts = run.get("receipts")
        wanted |= {"state": "passed", "checked_tree": publication["candidate_tree"]}
        return (all(run.get(name) == value for name, value in wanted.items()) and isinstance(receipts, list)
                and all(isinstance(receipt, dict) and receipt.get("outcome") == "passed"
                        and receipt.get("finished_at") is not None for receipt in receipts)
                and sorted(([receipt.get("check_id"), receipt.get("kind")] for receipt in receipts), key=str)
                == sorted(expected, key=str))

    def prepare(self, application_id, *, expected_revision, operation_id):
        """Makes the draft: a worktree with a branch and a layer of its own. A plan without local changes needs none."""
        check_operation_id(operation_id)
        valid(not is_reserved(operation_id), "operation_id")
        self._configured()
        name = "applications.prepare"
        payload = {"application_id": application_id, "expected_revision": expected_revision}

        def ready(conn):
            app, plan = self._current(conn, application_id, expected_revision)
            must(app["phase"] == "planning", "invalid_transition", "application is not planning")
            must(not is_held(conn, app), "owner_input_required", "application has an unresolved owner input")
            return app, plan

        def start_external(conn):
            app, plan = ready(conn)
            _not_executable(any(item["required_for_completion"] for item in plan["external_requirements"]),
                            "owner-confirmed satisfied closure required")
            self._update(conn, application_id, "phase='working'")
            self._event(conn, application_id, {"type": "external_work_started", "plan_revision": app["plan_revision"]})
            return self._standing(conn, app)

        with self._claim(name, payload, operation_id, any_state=True) as saved:
            if saved and saved.get("_state") != "prepare_reserved":
                return self._replay(saved)
            with self.ctx.store.reader() as conn:
                _, plan = self._current(conn, application_id, expected_revision)
            if not plan["changes"]:
                return mutate(self.ctx, operation_id, name, payload, start_external)
            self._executable_plan(plan)
            self.ctx.require_no_recovery()
            git = git_for(self.ctx)
            with self.ctx.store.reader() as conn:
                app, plan = ready(conn)
            if not saved:
                saved = {"_state": "prepare_reserved", "execution": self._plan_draft(git, app, plan)}
                with self.ctx.store.transaction() as conn:
                    self._current(conn, application_id, expected_revision)
                    self._reserve(conn, name, payload, operation_id, saved)
                    self._event(conn, application_id, {
                        "type": "prepare_intent", "operation_id": operation_id, "execution": saved["execution"]})
            execution = saved["execution"]

            def unchanged():
                must(is_at(git, execution["base_commit"]), "active_tree_changed",
                     "active tree changed during draft preparation")

            unchanged()
            self._validate_execution(execution)
            self._make_draft(git, application_id, execution)
            unchanged()
            with self.ctx.store.transaction() as conn:
                app, _ = self._current(conn, application_id, expected_revision)
                must(app["phase"] == "planning", "stale_revision", "application changed while preparing")
                execution["stage"] = "working"
                self._update(conn, application_id, "phase='working'")
                self._event(conn, application_id, {"type": "prepared_draft", "execution": execution})
                return self._save(conn, operation_id, self._result(conn, application_id, execution))

    def _plan_draft(self, git, app, plan):
        base = plan["base"]["commit"]
        must(is_at(git, base), "active_tree_changed", "active tree is dirty or no longer at the agreed base")
        for change in plan["changes"]:
            must(self._digest(change["path"]) == change["expected_sha256"], "active_tree_changed", "agreed file changed",
                 path=change["path"])
        draft = self._draft(app["id"], app["plan_revision"])
        branch = git.run(["show-ref", "--verify", "--quiet", "refs/heads/" + draft["branch"]], check=False)
        must(not os.path.exists(draft["worktree_path"]) and not os.path.exists(draft["state_path"]) and branch.returncode,
             "operation_conflict", "draft paths or branch already exist")
        return {"application_id": app["id"], "plan_revision": app["plan_revision"], **draft, "base_commit": base,
                "integration_base": None, "candidate_commit": None, "candidate_tree": None, "change_id": None,
                "stage": "creating"}

    def _make_draft(self, git, application_id, execution):
        """Continues where an earlier call was cut off."""
        worktree, state = Path(execution["worktree_path"]), Path(execution["state_path"])
        for path in (worktree, state):
            path.parent.mkdir(parents=True, exist_ok=True)
        if not worktree.exists():
            git.run(["worktree", "add", "-b", execution["branch"], str(worktree), execution["base_commit"]])
            self.ctx.hook("overseer_after_worktree_add", application_id=application_id)
        draft = git_for(self.ctx, worktree, state)
        must(draft.text(["symbolic-ref", "--short", "HEAD"]).strip() == execution["branch"]
             and is_at(draft, execution["base_commit"]), "publication_recovery_required", "draft worktree ownership changed")
        self._open_layer(worktree, state)
        self.ctx.hook("overseer_after_draft_initialize", application_id=application_id)

    def replan(self, application_id, *, reason, expected_revision, operation_id):
        uuid(application_id, "application_id")
        valid(isinstance(reason, str) and reason.strip() and len(reason) <= 2000, "reason")
        name = "applications.replan"
        payload = {"application_id": application_id, "reason": reason, "expected_revision": expected_revision}

        def write(conn):
            app = application_row(conn, application_id)
            must(type(expected_revision) is int and app["revision"] == expected_revision, "stale_revision",
                 "application revision changed")
            must(app["phase"] in ("planning", "working", "prepared") and app["merge"] is None and live_delta(conn, app),
                 "invalid_transition", "application cannot replan in current state")
            must(not is_held(conn, app), "owner_input_required", "application has an unresolved owner input")
            must(not uncertain_precheck(conn, application_id), "invalid_transition",
                 "pre-merge check effects remain uncertain")
            self._refuse_running_check(conn, application_id)
            history = events(conn, application_id)
            run = last_run(history, phase="pre_merge", plan_revision=app["plan_revision"])
            must(not run or run["state"] == "passed" or is_settled(history, run["id"]), "owner_input_required",
                 "owner repair response is required before replanning")
            self._event(conn, application_id, {
                "type": "replan", "reason": reason, "previous_phase": app["phase"], "plan_revision": app["plan_revision"],
                "agreement_ref": loads(app["agreement_ref"]), "prior_execution_and_checks": [
                    event for event in history if event.get("type") in ("prepared_draft", "candidate", "check_run")]})
            self._update(conn, application_id, "phase='planning', agreement_ref=NULL")
            return self._result(conn, application_id)

        with self._claim(name, payload, operation_id) as saved:
            return saved or mutate(self.ctx, operation_id, name, payload, write)

    def _associate(self, operation, payload, operation_id, prepare):
        """``prepare()`` checks the request and gives the function that writes, as ``mutate`` takes it."""
        self._configured()
        name = "applications." + operation
        with self._claim(name, payload, operation_id) as saved:
            if saved:
                return saved
            with self.ctx.store.reader() as conn:
                self._refuse_running_check(conn, payload["application_id"])
            return mutate(self.ctx, operation_id, name, payload, prepare())

    def _standing(self, conn, app):
        return self._result(conn, app["id"], self._last_execution(conn, app["id"], app["plan_revision"]))

    def _settled(self, conn, application_id, expected_revision):
        app, plan = self._current(conn, application_id, expected_revision)
        must(not unresolved_need(conn, application_id), "owner_input_required", "application has an unresolved owner input")
        return app, plan

    def link_external_task(self, application_id, requirement_id, task_ref, *, expected_revision, operation_id):
        def write(conn):
            app, plan = self._settled(conn, application_id, expected_revision)
            must(app["phase"] in ("planning", "working", "prepared", "merged"), "invalid_transition",
                 "application cannot link a task")
            must(requirement_id in {item["id"] for item in plan["external_requirements"]}, "invalid_transition",
                 "requirement not in agreed plan")
            tasks = json.loads(app["external_tasks"])
            linked = next((task for task in tasks if task["requirement_id"] == requirement_id), None)
            if linked and linked["linked_plan_revision"] == app["plan_revision"]:
                must(linked["task_ref"] == task_ref, "operation_conflict", "task association cannot be repointed")
            else:
                task = {"requirement_id": requirement_id, "task_ref": task_ref, "observation": None,
                        "linked_plan_revision": app["plan_revision"]}
                tasks = [item for item in tasks if item is not linked] + [task]
                self._update(conn, application_id, "external_tasks=?", canonical(tasks))
                self._event(conn, application_id, {"type": "external_task_linked", "task": task})
            return self._standing(conn, app)

        def prepare():
            text(requirement_id, "requirement_id")
            valid(isinstance(task_ref, dict) and task_ref, "task_ref")
            return write
        return self._associate("link_external_task", {
            "application_id": application_id, "requirement_id": requirement_id, "task_ref": task_ref,
            "expected_revision": expected_revision}, operation_id, prepare)

    def _observe(self, task_ref):
        """The state of an external task as its gateway gives it, or ``unavailable`` with a diagnostic."""
        field = "task observation"
        try:
            found = self._external_task_gateway.resolve_task(task_ref)
            obj(found, field, ("reference", "state", "result_refs", "completion_summary", "observed_at"))
            valid(found["state"] in ("open", "working", "waiting", "done", "cancelled"), field + ".state")
            valid(isinstance(found["reference"], dict) and found["reference"], field + ".reference")
            array(found["result_refs"], field + ".result_refs")
            valid(all(isinstance(ref, dict) and ref for ref in found["result_refs"]), field + ".result_refs")
            valid(all(found["reference"].get(key) == task_ref[key] for key in ("provider", "kind", "id", "namespace")
                      if key in task_ref), field + ".reference", "does not identify the linked task")
            text(found["observed_at"], field + ".observed_at")
            valid(isinstance(found["completion_summary"], str | None), field + ".completion_summary")
            return found
        except Exception as exc:
            return {"reference": task_ref, "state": "unavailable", "result_refs": [], "completion_summary": None,
                    "observed_at": self.ctx.now(), "diagnostic": f"{type(exc).__name__}: {exc}"[:1000]}

    def reconcile_external_tasks(self, application_id, *, expected_revision, operation_id):
        def prepare():
            must(self._external_task_gateway is not None, "owner_input_required", "external task gateway required")
            with self.ctx.store.reader() as conn:
                before, agreed = self._settled(conn, application_id, expected_revision)
            tasks = [{**task, "observation": self._observe(task["task_ref"])} for task in json.loads(before["external_tasks"])]

            def write(conn):
                app, plan = self._current(conn, application_id, expected_revision)
                must(plan == agreed and app["external_tasks"] == before["external_tasks"], "stale_revision",
                     "application changed")
                phase, outcome = app["phase"], app["outcome"]
                if (any(item["required_for_completion"] for item in plan["external_requirements"])
                        and requirements_met(plan, tasks, app["plan_revision"], str.strip)):
                    if phase == "working" and not plan["changes"]:
                        phase, outcome = "complete", "external_completed"
                    elif phase == "merged" and self._passed_post_merge(conn, app, plan):
                        phase, outcome = "complete", "implemented"
                self._update(conn, application_id, "external_tasks=?, phase=?, outcome=?", canonical(tasks), phase, outcome)
                self._event(conn, application_id, {"type": "external_tasks_observed", "tasks": tasks})
                return self._standing(conn, app)
            return write
        return self._associate("reconcile_external_tasks", {
            "application_id": application_id, "expected_revision": expected_revision}, operation_id, prepare)

    def attach_input(self, application_id, binding_id, *, expected_revision, operation_id):
        def write(conn):
            app, _ = self._current(conn, application_id, expected_revision)
            binding = saved_record(conn, "overseer_inputs", binding_id)
            ensure(binding, "binding not found", NotFoundError)
            need = unresolved_need(conn, application_id)
            must(need and need["request_key"] in request_keys(conn, binding) and binding["purpose"] == need["purpose"],
                 "invalid_transition", "binding does not match the required input")
            must(need["purpose"] != "failure" or binding.get("failure_evidence") == need["failure_evidence"],
                 "stale_revision", "binding failure evidence changed")
            targets = {"application_id": application_id, "delta_id": app["delta_id"], "delta_revision": app["accepted_revision"],
                       "plan_revision": app["plan_revision"], "application_revision": expected_revision}
            must(binding["request_ref"] and all(binding["targets"].get(name) == value for name, value in targets.items()),
                 "stale_revision", "binding does not match application")
            reference = {"binding_id": binding_id, "request_ref": binding["request_ref"]}
            waiting = loads(app["waiting_input_ref"])
            if waiting != reference:
                must(not waiting or one(conn, "SELECT 1 FROM overseer_input_resolutions WHERE input_id=?",
                                        waiting["binding_id"]), "owner_input_required", "application already awaits input")
                # The revision stays, because the binding names it.
                conn.execute("UPDATE delta_applications SET waiting_input_ref=?, updated_at=? WHERE id=?",
                             (canonical(reference), self.ctx.now(), application_id))
                self._event(conn, application_id, {"type": "input_attached", "input": reference})
            return self._standing(conn, app)

        def prepare():
            uuid(binding_id, "binding_id")
            return write
        return self._associate("attach_input", {
            "application_id": application_id, "binding_id": binding_id, "expected_revision": expected_revision},
            operation_id, prepare)
