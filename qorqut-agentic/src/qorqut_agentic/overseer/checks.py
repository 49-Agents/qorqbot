import json
import os
import subprocess
import time
from uuid import uuid4

from qorqut_system import processes as _processes

from ..core import check_effects_scope
from ..errors import NotFoundError
from ..runtime import _kill_group
from ..tools import _process_token
from ..util import ensure, is_int
from .appstate import PHASES, events, is_waiting, last_run
from .records import canonical, digest, must, one, text, uuid
from .repository import commit_of, git_for, is_dirty, is_real
from .runs import admitted_run


def _command(argv, cwd, env, timeout, maximum):
    """``(exit code, at most maximum characters of output, what went wrong or None)``; ``timeout`` is in seconds."""
    try:
        process = _processes.start_in_background(argv, cwd=cwd, env=env, shell=False, stdin=subprocess.DEVNULL,
                                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as exc:
        return None, "", f"could not start command: {exc}"
    waiter = _processes.output_waiter(process.stdout)  # on Windows select takes no pipes
    output = bytearray()
    diagnostic = exited_at = None
    open_output = True
    deadline = time.monotonic() + timeout
    try:
        while open_output or process.poll() is None:
            now = time.monotonic()
            if now >= deadline:
                diagnostic = "command timed out"
                break
            if exited_at is None and process.poll() is not None:
                exited_at = now
                _kill_group(process.pid)  # what the command left behind would hold the output open
            if exited_at is not None and now - exited_at > 1:
                diagnostic = "command output streams did not close"
                break
            wait = min(0.05, max(deadline - now, 0.001))
            if not open_output:
                time.sleep(wait)
            elif waiter.wait(wait):
                chunk = os.read(process.stdout.fileno(), 65536)
                open_output = bool(chunk)
                room = maximum * 4 - len(output)
                output += chunk[:room]
                if len(chunk) > room:
                    diagnostic = "command output exceeded bound"
                    break
    finally:
        if diagnostic or process.poll() is None:
            _kill_group(process.pid)
        waiter.close()
        process.stdout.close()
        process.wait(timeout=5)
    return process.returncode, output.decode("utf-8", "replace")[:maximum], diagnostic


def _explain(exc):
    return f"{type(exc).__name__}: {exc}"[:2000]


def _invocation(run, position):
    """The invocation ID of the tool behind the check run's receipt at ``position``, counted from 1."""
    return f"overseer-check-{run['id'].replace('-', '')}-{position}"


def requirements_met(plan, tasks, plan_revision, is_summary):
    """Whether every external requirement that completion needs has a task that is done, with results and a summary."""
    ready = {task["requirement_id"] for task in tasks if task["linked_plan_revision"] == plan_revision
             and (seen := task.get("observation") or {}).get("state") == "done" and seen.get("result_refs")
             and is_summary(seen.get("completion_summary") or "")}
    return all(item["id"] in ready for item in plan["external_requirements"] if item["required_for_completion"])


class CheckExecutor:
    def get_check_receipt(self, reference):
        must(isinstance(reference, dict) and reference.keys() == {
            "provider", "kind", "application_id", "check_run_id", "check_id"} and reference["provider"] == "qorqut_agentic"
             and reference["kind"] == "check_receipt", "invalid_request", "invalid check receipt reference")
        application_id, run_id, check_id = (reference[name] for name in ("application_id", "check_run_id", "check_id"))
        uuid(application_id, "application_id")
        uuid(run_id, "check_run_id")
        text(check_id, "check_id")
        with self.ctx.store.reader() as conn:
            row = one(conn, "SELECT record FROM overseer_application_events WHERE id=? AND application_id=?", run_id,
                      application_id)
        ensure(row, "check attempt not found", NotFoundError)
        event = json.loads(row["record"])

        def available(ok, message):
            must(ok, "evidence_unavailable", message)

        available(event.get("type") in ("check_run", "check_run_reconciliation"), "check attempt is incomplete")
        run = event.get("check_run", {})
        receipts = run.get("receipts")
        available(run.get("id") == run_id and isinstance(receipts, list) and len(receipts) <= 101
                  and run.get("state") in ("passed", "failed", "uncertain") and run.get("phase") in PHASES
                  and all(isinstance(item, dict) for item in receipts), "invalid saved check attempt")
        ids = [item.get("check_id") for item in receipts]
        available(all(isinstance(item, str) and item for item in ids) and len(ids) == len(set(ids)),
                  "duplicate or invalid check receipt IDs")
        ensure(check_id in ids, "check receipt not found", NotFoundError)
        receipt = receipts[ids.index(check_id)]
        fields = ("check_id", "kind", "outcome", "started_at", "finished_at", "exit_code", "tool_receipt_ref", "output_ref",
                  "diagnostic")
        of_run = ("plan_revision", "checked_commit", "checked_tree")
        available(receipt.keys() >= set(fields) and run.keys() >= set(of_run), "saved check receipt is incomplete")
        record = {"schema_version": 1, "application_id": application_id, "check_run_id": run_id, "phase": run["phase"],
                  **{name: run[name] for name in of_run}, "run_state": run["state"],
                  "receipt": {name: receipt[name] for name in fields}}
        return {"reference": reference, "content_hash": digest(record), "record": record}

    def _check_layer(self, execution, phase):
        """The active layer after the merge; before it, one on a detached worktree of the candidate."""
        if phase == "post_merge":
            return self._open_layer(self.ctx.root, self.ctx.store.state_dir)
        candidate, plan = execution["candidate_commit"], f"plan-{execution['plan_revision']}"
        root = self._worktrees_root / execution["application_id"] / plan / f"candidate-{candidate}"
        state = self._states_root / execution["application_id"] / f"{plan}-candidate-{candidate}"
        must(is_real(root, state), "publication_recovery_required", "candidate check paths contain symlinks")
        if not root.exists():
            root.parent.mkdir(parents=True, exist_ok=True)
            git_for(self.ctx).run(["worktree", "add", "--detach", str(root), candidate])
        must(commit_of(git_for(self.ctx, root, state)) == candidate, "publication_recovery_required",
             "candidate check worktree changed")
        return self._open_layer(root, state)

    def _check_clean(self, layer, commit, tree):
        git = git_for(self.ctx, layer.root, layer._ctx.store.state_dir)
        must(commit_of(git) == commit and commit_of(git, "HEAD^{tree}") == tree and not is_dirty(git), "active_tree_changed",
             "checked tree changed")
        return git

    def record_checks(self, application_id, *, phase, expected_revision, operation_id):
        self._configured()
        name = "applications.record_checks"
        payload = {"application_id": application_id, "phase": phase, "expected_revision": expected_revision}
        with self._claim(name, payload, operation_id, any_state=True) as saved:
            if saved and saved.get("_state") != "check_running":
                return self._replay(saved)
            must(phase in PHASES, "invalid_request", "invalid check phase")
            self.ctx.require_no_recovery()
            with check_effects_scope():
                with self.ctx.store.transaction() as conn:
                    app, plan = self._current(conn, application_id, expected_revision)
                    interrupted = saved is not None
                    if not interrupted:
                        saved = self._begin_checks(conn, app, phase)
                        self._reserve(conn, name, payload, operation_id, saved)
                checks = [check for check in plan["checks"] if check["phase"] == phase]
                reconciled = []
                if interrupted:
                    self._reconcile_checks(app, saved, checks, reconciled)
                else:
                    self._run_checks(app, saved, checks, operation_id)
                return self._conclude_checks(app, plan, saved, reconciled, operation_id)

    def _begin_checks(self, conn, app, phase):
        application_id, plan_revision = app["id"], app["plan_revision"]
        must(app["phase"] == ("prepared" if phase == "pre_merge" else "merged"), "invalid_transition",
             "checks are not allowed in this state")
        must(not is_waiting(conn, app), "owner_input_required", "application has an unresolved owner input")
        execution = self._last_execution(conn, application_id, plan_revision)
        must(execution and execution.get("candidate_commit"), "invalid_transition", "candidate is missing")
        history = events(conn, application_id)
        previous = last_run(history, phase=phase, plan_revision=plan_revision, checked_commit=execution["candidate_commit"])
        must(not previous or previous["state"] != "passed", "invalid_transition",
             "these checks already passed for this candidate")
        run = {"id": str(uuid4()), "phase": phase, "plan_revision": plan_revision,
               "checked_commit": execution["candidate_commit"], "checked_tree": execution["candidate_tree"],
               "state": "uncertain", "receipts": []}
        if previous:
            retry = next((event for event in reversed(history) if event.get("type") == "owner_authorized_retry"
                          and event["check_run_id"] == previous["id"]), None)
            must(retry and not any(event.get("type") == "retry_consumed" and event["response_key"] == retry["response_key"]
                                   for event in history), "owner_input_required", "an unused owner retry response is required")
        self._refuse_running_check(conn, application_id, "another check attempt is unresolved")
        if previous:
            self._event(conn, application_id, {"type": "retry_consumed", "response_key": retry["response_key"],
                                               "previous_check_run_id": previous["id"], "check_run_id": run["id"]})
        self._event(conn, application_id, {"type": "check_intent", "check_run": run})
        return {"_state": "check_running", "runner": _process_token(), "application_id": application_id,
                "execution": execution, "check_run": run}

    def _receipt(self, check, outcome, **known):
        return {"check_id": check["id"], "kind": check["kind"], "outcome": outcome, "started_at": self.ctx.now(),
                "finished_at": None, "exit_code": None, "tool_receipt_ref": None, "output_ref": None, "diagnostic": None,
                **known}

    def _clean_layer(self, saved):
        run = saved["check_run"]
        layer = self._check_layer(saved["execution"], run["phase"])
        self._check_clean(layer, run["checked_commit"], run["checked_tree"])
        return layer

    def _executor(self, app):
        with self.ctx.store.reader() as conn:
            return admitted_run(conn, app["run_id"], "application")["invocation"]["executor"]

    def _reconcile_checks(self, app, saved, checks, reconciled):
        """Closes the receipts of a run that was cut off, and collects the tools whose own receipts show that they passed."""
        run = saved["check_run"]
        for receipt in run["receipts"]:
            if receipt["outcome"] == "uncertain":
                receipt["diagnostic"] = "Check execution was interrupted; effects are unknown."
        begun = {receipt["check_id"] for receipt in run["receipts"]}
        run["receipts"] += [self._receipt(check, "unavailable", diagnostic="Check was not started before the attempt ended.")
                            for check in checks if check["id"] not in begun]
        refs = {check["id"]: check.get("tool_ref") for check in checks}
        try:
            layer = self._clean_layer(saved)
            actor = self._executor(app)
            for position, receipt in enumerate(run["receipts"], 1):
                if receipt["kind"] != "tool" or receipt["outcome"] != "uncertain":
                    continue
                invocation_id, ref = _invocation(run, position), refs[receipt["check_id"]]
                found = layer.tools.receipt(invocation_id, actor=actor)["receipt"]
                entry = layer.catalog.read_entry(ref)["entry"]
                if [found[key] for key in ("status", "effect_state", "tool_ref", "definition_revision", "code_revision")] == [
                        "succeeded", "completed", ref, entry["revision"], entry["code_revision"]]:
                    reconciled.append({"check_id": receipt["check_id"], "invocation_id": invocation_id, "receipt": found,
                                       "outcome": "passed"})
        except Exception:  # without proof the receipts stay uncertain
            pass

    def _run_checks(self, app, saved, checks, operation_id):
        """Whatever goes wrong ends up in the receipts."""
        run, application_id = saved["check_run"], app["id"]
        try:
            layer = self._clean_layer(saved)
            baseline = layer._ctx.tree.inventory()
            actor = self._executor(app)

            def unchanged(message):
                self._check_clean(layer, run["checked_commit"], run["checked_tree"])
                must(layer._ctx.tree.inventory() == baseline, "active_tree_changed", message)

            for check in checks:
                receipt = self._receipt(check, "uncertain")
                run["receipts"].append(receipt)
                with self.ctx.store.transaction() as conn:
                    self._save(conn, operation_id, saved)
                    self._event(conn, application_id, {
                        "type": "check_started", "check_run_id": run["id"], "receipt": receipt})
                self.ctx.hook("overseer_before_check", application_id=application_id, check_id=check["id"])
                try:
                    unchanged("checked files changed before check")
                    if check["kind"] == "tool":
                        invocation_id = _invocation(run, len(run["receipts"]))
                        result = layer.tools.invoke(check["tool_ref"], check["arguments"], invocation_id, actor)["receipt"]
                        self.ctx.hook("overseer_after_check_effect", application_id=application_id, check_id=check["id"])
                        receipt["tool_receipt_ref"] = {"invocation_id": invocation_id, "receipt": result}
                        passed = result.get("status") == "succeeded"
                    elif check["kind"] == "catalog":
                        verdict = layer.catalog.validate(**check["arguments"])
                        passed = verdict["valid"]
                        receipt["diagnostic"] = None if passed else str(verdict["issues"])[:2000]
                    else:
                        passed = self._run_command(layer, check, receipt, application_id)
                    receipt["outcome"] = "passed" if passed else "failed"
                    unchanged("check changed authored files")
                except Exception as exc:
                    receipt.update(outcome="unavailable", diagnostic=_explain(exc))
                receipt["finished_at"] = self.ctx.now()
                with self.ctx.store.transaction() as conn:
                    self._save(conn, operation_id, saved)
                self.ctx.hook("overseer_after_check", application_id=application_id, check_id=check["id"])
            unchanged("checked files changed before receipt finalization")
        except Exception as exc:
            receipt = self._receipt({"id": "environment", "kind": "catalog"}, "unavailable", diagnostic=_explain(exc))
            run["receipts"].append({**receipt, "finished_at": self.ctx.now()})

    def _run_command(self, layer, check, receipt, application_id):
        limits = {"timeout_seconds": 30, "max_output_chars": 16000, **check["arguments"]}
        timeout, maximum = limits["timeout_seconds"], limits["max_output_chars"]
        must(len(limits) == 2 and type(timeout) in (int, float) and 1 <= timeout <= 60 and is_int(maximum, 1, 64000),
             "invalid_request", "invalid command check limits")
        env = git_for(self.ctx, layer.root, layer._ctx.store.state_dir).env()
        receipt["exit_code"], output, receipt["diagnostic"] = _command(check["argv"], layer.root, env, timeout, maximum)
        with self.ctx.store.transaction() as conn:
            event_id = self._event(conn, application_id, {"type": "check_output", "output": output})
        receipt["output_ref"] = {"provider": "agentic", "kind": "application_event", "id": event_id}
        return receipt["exit_code"] == 0 and not receipt["diagnostic"]

    def _conclude_checks(self, app, plan, saved, reconciled, operation_id):
        run, application_id, phase = saved["check_run"], app["id"], saved["check_run"]["phase"]
        outcomes = {receipt["outcome"] for receipt in run["receipts"]}
        run["state"] = "passed" if outcomes <= {"passed"} else "uncertain" if "uncertain" in outcomes else "failed"
        proven = {item["check_id"]: item for item in reconciled}
        passed = all(receipt["outcome"] == "passed" or receipt["outcome"] == "uncertain" and receipt["check_id"] in proven
                     for receipt in run["receipts"])
        need = None
        with self.ctx.store.transaction() as conn:
            self._current(conn, application_id, app["revision"])
            complete = passed and phase == "post_merge" and requirements_met(
                plan, json.loads(app["external_tasks"]), app["plan_revision"], bool)
            self._update(conn, application_id, "checks=?, phase=?, outcome=?", canonical({
                "state": "passed" if passed else "failed", "phase": phase, "receipts": run["receipts"]}),
                "complete" if complete else app["phase"], "implemented" if complete else app["outcome"])
            if not passed:
                need = {"purpose": "failure", "request_key": f"failure:{application_id}:{run['id']}",
                        "application_id": application_id, "application_revision": app["revision"] + 1,
                        "plan_revision": app["plan_revision"], "reason": f"{phase}_checks_failed",
                        "evidence_refs": [{"provider": "agentic", "kind": "check_run", "id": run["id"]}],
                        "failure_evidence": {"check_run_id": run["id"], "phase": phase,
                                             "uncertain": run["state"] == "uncertain"}}
            self._event(conn, application_id, {"type": "check_run", "check_run": run, "required_input": need}, run["id"])
            if reconciled:
                self._event(conn, application_id, {
                    "type": "check_receipts_reconciled", "check_run_id": run["id"], "plan_revision": run["plan_revision"],
                    "checked_commit": run["checked_commit"], "receipts": reconciled, "effective_passed": passed})
            if reconciled and passed:
                receipts = [receipt if (fact := proven.get(receipt["check_id"])) is None else {
                    **receipt, "outcome": "passed", "finished_at": fact["receipt"]["ended_at"], "diagnostic": None,
                    "tool_receipt_ref": {"invocation_id": fact["invocation_id"], "receipt": fact["receipt"]}}
                    for receipt in run["receipts"]]
                snapshot = {**run, "id": str(uuid4()), "state": "passed", "receipts": receipts}
                self._event(conn, application_id, {"type": "check_run_reconciliation", "check_run": snapshot,
                                                   "reconciles_check_run_id": run["id"]}, snapshot["id"])
            return self._save(conn, operation_id, self._result(conn, application_id, saved["execution"], run, need))
