import json
import os
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from qorqut_system import platform as _platform

from .. import layer as layers
from ..changes import EXTERNAL_ATTRIBUTION, Changes, entries_touching, insert_event
from ..errors import AgenticError
from ..files import split_path
from ..layout import require_editable
from ..store import UNFINISHED_PUBLICATION, Store
from ..util import check_operation_id, new_id, sha256_hex
from .appstate import application_dict, application_row, events, is_reconciled, is_waiting, last_run, uncertain_precheck
from .records import canonical, digest, is_reserved, must, one, saved_result, uuid
from .repository import (changed_paths, commit_of, committed, descends, git_for, is_at, is_built_on, is_candidate, is_dirty,
                         ref_commit)
from .runs import admitted_run

# Seconds after which a Git lock file is taken as left behind. Age is no proof: Git may outlive the host that started it.
GIT_LOCK_AGE = 600
GIT_AT_WORK = "Git is still finishing an earlier step. Nothing was changed. Wait 10 minutes, then run this command again."


def _publishable(ok, message, **details):
    must(ok, "publication_recovery_required", message, **details)


class PublicationExecutor:
    @contextmanager
    def _claim(self, operation, payload, operation_id, any_state=False):
        """Holds the exclusive lock and yields what the operation ID has given so far, or ``None``.

        That is the result, or a dict with ``_state`` when the operation was cut off. Work that is still to do is refused
        while a check runs and, unless ``any_state``, while something needs recovery."""
        check_operation_id(operation_id)
        must(not is_reserved(operation_id), "invalid_request", "reserved operation ID")
        with self.ctx.store.lock(exclusive=True):
            with self.ctx.store.reader() as conn:
                saved = saved_result(conn, operation_id, digest({"operation": operation, "payload": payload}))
            if not saved or saved.get("_state") in ("prepare_reserved", "candidate_reserved", "check_running"):
                self.ctx.require_no_check_mutation()
                if not any_state:
                    self.ctx.require_no_recovery()
            yield saved

    def _replay(self, saved):
        if saved.get("execution"):
            self._validate_execution(saved["execution"])
        return saved

    def _reserve(self, conn, operation, payload, operation_id, state):
        conn.execute("INSERT INTO overseer_operations VALUES (?,?,?,?)", (
            operation_id, digest({"operation": operation, "payload": payload}), canonical(state), self.ctx.now()))

    @staticmethod
    def _save(conn, operation_id, result):
        conn.execute("UPDATE overseer_operations SET result=? WHERE operation_id=?", (canonical(result), operation_id))
        return result

    def _event(self, conn, application_id, record, event_id=None):
        event_id = event_id or str(uuid4())
        conn.execute("INSERT INTO overseer_application_events VALUES (?,?,?,?)",
                     (event_id, application_id, canonical(record), self.ctx.now()))
        return event_id

    def _update(self, conn, application_id, changes, *values):
        conn.execute(f"UPDATE delta_applications SET {changes}, revision=revision+1, updated_at=? WHERE id=?",
                     (*values, self.ctx.now(), application_id))

    def _result(self, conn, application_id, execution=None, check_run=None, required_input=None):
        return {"application": application_dict(application_row(conn, application_id)), "execution": execution,
                "check_run": check_run, "required_input": required_input}

    def _last_execution(self, conn, application_id, plan_revision):
        for event in reversed(events(conn, application_id)):
            execution = event.get("execution")
            if execution and execution["plan_revision"] == plan_revision:
                self._validate_execution(execution)
                return execution
        return None

    def _digest(self, path):
        """The SHA-256 of an authored file, ``None`` where there is nothing and ``False`` for anything else."""
        kind = self.ctx.tree.kind(path)
        return self.ctx.tree.digest(path).sha256 if kind == "file" else None if kind == "missing" else False

    @staticmethod
    def _refuse_running_check(conn, application_id, message="a check has unresolved effects"):
        must(not one(conn, "SELECT 1 FROM overseer_operations WHERE json_extract(result, '$._state')='check_running' AND "
                     "json_extract(result, '$.application_id')=?", application_id), "invalid_transition", message)

    def _refuse_open_checks(self, conn, application_id):
        self._refuse_running_check(conn, application_id)
        must(not uncertain_precheck(conn, application_id), "invalid_transition", "pre-merge check effects remain uncertain")

    def _open_layer(self, root, state):
        factory = layers.AgenticLayer.open if Store(state).exists() else layers.AgenticLayer.initialize
        ctx = self.ctx
        return factory(root, state, git_executable=ctx.git_executable, runtimes=ctx.runtimes, clock=ctx.clock,
                       attribution_source=ctx.attribution_source)

    def prepare_merge(self, application_id, *, expected_revision, operation_id):
        self._configured()
        name = "applications.prepare_merge"
        payload = {"application_id": application_id, "expected_revision": expected_revision}
        with self._claim(name, payload, operation_id) as saved:
            if saved and saved.get("_state") != "candidate_reserved":
                return self._replay(saved)
            with self.ctx.store.transaction() as conn:
                app, plan = self._current(conn, application_id, expected_revision)
                must(app["phase"] in ("working", "prepared") and not is_waiting(conn, app), "invalid_transition",
                     "application is not ready to prepare a candidate")
                self._executable_plan(plan)
                self._refuse_open_checks(conn, application_id)
                execution = self._last_execution(conn, application_id, app["plan_revision"])
                must(execution, "invalid_transition", "owned draft is missing")
                if not saved:
                    saved = {"_state": "candidate_reserved", "application_id": application_id, "execution": execution}
                    self._reserve(conn, name, payload, operation_id, saved)
                    self._event(conn, application_id, {
                        "type": "candidate_intent", "operation_id": operation_id, "execution": execution})
            root, state = execution["worktree_path"], execution["state_path"]
            layer = layers.AgenticLayer.open(root, state, git_executable=self.ctx.git_executable)
            with layer._ctx.store.lock(exclusive=True):
                layer._ctx.require_no_recovery()
                return self._integrate(app, plan, execution, saved, operation_id, git_for(self.ctx),
                                       git_for(self.ctx, root, state))

    def _integrate(self, app, plan, execution, saved, operation_id, active, draft):
        """Makes one commit of the draft on the active head and puts the candidate branch on it."""
        application_id, expected_revision = app["id"], app["revision"]
        must(not is_dirty(active), "active_tree_changed", "active index or worktree is dirty")
        base = commit_of(active)
        must(not is_dirty(draft), "invalid_transition", "draft has uncommitted changes")
        _publishable(draft.text(["symbolic-ref", "--short", "HEAD"]).strip() == execution["branch"], "draft branch changed")
        head = commit_of(draft)
        must(descends(draft, execution["base_commit"], head), "invalid_transition",
             "draft no longer descends from its agreed base")
        must(descends(active, execution["base_commit"], base), "active_tree_changed",
             "active history no longer descends from agreed base")
        inputs = {"draft_head": head, "integration_base": base}
        if "draft_head" in saved:
            must({name: saved[name] for name in inputs} == inputs, "operation_conflict",
                 "candidate inputs changed after reservation")
        else:
            with self.ctx.store.transaction() as conn:
                self._current(conn, application_id, expected_revision)
                self._save(conn, operation_id, {**saved, **inputs})
        merge = active.run(["merge-tree", "--write-tree", base, head], check=False)
        if merge.returncode != 0:
            need = {"purpose": "clarify", "request_key": f"integration:{application_id}:{operation_id}",
                    "application_id": application_id, "application_revision": expected_revision,
                    "plan_revision": app["plan_revision"], "reason": "integration_conflict", "evidence_refs": []}
            with self.ctx.store.transaction() as conn:
                self._current(conn, application_id, expected_revision)
                self._event(conn, application_id, {"type": "integration_conflict", "required_input": need,
                                                   "diagnostic": merge.stdout.decode("utf-8", "replace")[:2000]})
                return self._save(conn, operation_id, self._result(conn, application_id, execution, required_input=need))
        tree = merge.stdout.decode().splitlines()[0].strip()
        observed = changed_paths(active, base, tree)
        require_editable(observed)
        expected = {change["path"]: {"create": "A", "edit": "M", "delete": "D"}[change["action"]] for change in plan["changes"]}
        must(observed == expected, "owner_input_required", "candidate changes do not match the agreed paths and actions",
             reason="plan_not_executable", expected=expected, observed=observed)
        candidate = self._commit_candidate(active, app, base, tree, operation_id)
        must(is_at(active, base), "active_tree_changed", "active tree changed during integration")
        must(is_at(draft, head), "active_tree_changed", "draft changed during integration")
        execution.update(integration_base=base, candidate_commit=candidate, candidate_tree=tree, stage="prepared")
        with self.ctx.store.transaction() as conn:
            self._current(conn, application_id, expected_revision)
            self._update(conn, application_id, "phase='prepared'")
            self._event(conn, application_id, {"type": "candidate", "execution": execution, "draft_head": head})
            return self._save(conn, operation_id, self._result(conn, application_id, execution))

    def _commit_candidate(self, git, app, base, tree, operation_id):
        application_id, delta_id, plan = app["id"], app["delta_id"], f"plan-{app['plan_revision']}"
        ref = f"refs/heads/overseer-candidate/{application_id}/{plan}"
        # The archive ref lets a retry of the operation find the commit that it has already made.
        archive = f"refs/overseer/candidates/{application_id}/{plan}/{sha256_hex(operation_id.encode())}"
        old, candidate = ref_commit(git, ref), ref_commit(git, archive)
        if candidate:
            _publishable(is_candidate(git, delta_id, candidate, base, tree), "candidate retry no longer matches")
        else:
            if old:
                with self.ctx.store.reader() as conn:
                    prior = self._last_execution(conn, application_id, app["plan_revision"])
                must(prior and prior.get("candidate_commit") == old, "operation_conflict", "candidate branch already exists")
            message = f"Apply accepted Overseer delta\n\nDelta-ID: {delta_id}\n"
            candidate = git.text(["commit-tree", tree, "-p", base], input=message.encode()).strip()
            git.run(["update-ref", archive, candidate, "0" * len(candidate)])
            self.ctx.hook("overseer_after_candidate_archive", application_id=application_id)
        git.run(["update-ref", ref, candidate, old or "0" * len(candidate)])
        self.ctx.hook("overseer_after_candidate_ref", application_id=application_id)
        return candidate

    def _publication_files(self, git, base, candidate):
        files = []
        for path, status in changed_paths(git, base, candidate).items():
            split_path(path)
            before, after = (committed(git, revision, path, "unsafe_path", "publication includes a non-regular file")
                             for revision in (base, candidate))
            files.append({"path": path, "action": {"A": "create", "M": "edit", "D": "delete"}[status],
                          "before_sha256": None if before is None else sha256_hex(before),
                          "after_sha256": None if after is None else sha256_hex(after), "size": len(after or b"")})
        require_editable(item["path"] for item in files)
        return files

    def publish(self, application_id, *, expected_revision, operation_id):
        self._configured()
        name = "applications.publish"
        payload = {"application_id": application_id, "expected_revision": expected_revision}
        with self._claim(name, payload, operation_id) as saved:
            if saved:
                _publishable(saved.get("_state") != "publication_reserved", "publication requires recovery")
                return self._replay(saved)
            with self.ctx.store.reader() as conn:
                app, plan = self._current(conn, application_id, expected_revision)
                must(app["phase"] == "prepared" and not is_waiting(conn, app), "invalid_transition",
                     "application is not prepared for publication")
                execution = self._last_execution(conn, application_id, app["plan_revision"])
                must(execution and execution.get("candidate_commit"), "invalid_transition", "candidate missing")
                self._refuse_open_checks(conn, application_id)
                must(self._passed_pre_merge(conn, app, plan, execution), "invalid_transition",
                     "candidate has not passed its pre-merge checks")
            git = git_for(self.ctx)
            candidate, base, tree = (execution[key] for key in ("candidate_commit", "integration_base", "candidate_tree"))
            must(is_at(git, base), "active_tree_changed", "active head or worktree changed")
            ref = f"refs/heads/overseer-candidate/{application_id}/plan-{app['plan_revision']}"
            _publishable(ref_commit(git, ref) == candidate and is_candidate(git, app["delta_id"], candidate, base, tree),
                         "candidate changed")
            files = self._publication_files(git, base, candidate)
            Changes(self.ctx).scan_locked(EXTERNAL_ATTRIBUTION)
            before_entries = entries_touching(self.ctx.load_catalog_locked(), {item["path"] for item in files})
            execution.update(change_id=new_id("chg"), stage="publishing")
            with self.ctx.store.transaction() as conn:
                self._current(conn, application_id, expected_revision)
                conn.execute("INSERT INTO overseer_publications VALUES (?,?,?,?,?,?,?,?,?,?,'publishing','[]')", (
                    application_id, operation_id, execution["change_id"], base, candidate, tree, execution["branch"],
                    execution["worktree_path"], execution["state_path"], canonical(files)))
                self._reserve(conn, name, payload, operation_id, {
                    "_state": "publication_reserved", "application_id": application_id, "execution": execution})
                self._event(conn, application_id, {
                    "type": "publication_intent", "execution": execution, "before_entries": before_entries})
            self.ctx.hook("overseer_after_publication_intent", application_id=application_id)
            return self._finish_publication(payload, operation_id, execution, files)

    @staticmethod
    def _passed_pre_merge(conn, app, plan, execution):
        wanted = {check["id"] for check in plan["checks"] if check["phase"] == "pre_merge"}
        if not wanted:
            return True
        history = events(conn, app["id"])
        run = last_run(history, phase="pre_merge", plan_revision=app["plan_revision"],
                       checked_commit=execution["candidate_commit"])
        return (run and (run["state"] == "passed" or is_reconciled(history, run["id"]))
                and {receipt["check_id"] for receipt in run["receipts"]} == wanted)

    def _finish_publication(self, payload, operation_id, execution, files, recovery_id=None):
        """Moves the active branch to the candidate and records the change. ``recovery_id`` is the operation that finishes a
        publication ``operation_id`` which was cut off."""
        try:
            head, dirty = self._fast_forward(payload["application_id"], execution, files, recovery_id is not None)
            self.ctx.hook("overseer_before_publication_finalize", application_id=payload["application_id"])
            with self.ctx.store.transaction() as conn:
                result = self._record_publication(conn, payload, operation_id, execution, files)
                if recovery_id:
                    self._reserve(conn, "applications.recover", payload, recovery_id, result)
            self.ctx.hook("overseer_after_publication_finalize", application_id=payload["application_id"])
            if dirty or head != execution["candidate_commit"]:
                Changes(self.ctx).scan_locked(EXTERNAL_ATTRIBUTION)
            return result
        except Exception as exc:
            with self.ctx.store.transaction() as conn:
                row = one(conn, "SELECT observed_errors FROM overseer_publications WHERE operation_id=?", operation_id)
                if row:
                    errors = [*json.loads(row[0]), {"at": self.ctx.now(), "error": f"{type(exc).__name__}: {exc}"[:1000]}]
                    conn.execute("UPDATE overseer_publications SET observed_errors=? WHERE operation_id=?",
                                 (canonical(errors[-20:]), operation_id))
            raise

    def _fast_forward(self, application_id, execution, files, recovering):
        require_editable(item["path"] for item in files)
        git = git_for(self.ctx)
        base, candidate = execution["integration_base"], execution["candidate_commit"]
        if recovering:
            self._finish_cut_off_merge(git, base, candidate, files)
        head = commit_of(git)
        if head == base:
            _publishable(not is_dirty(git), "active worktree changed before publication")
            try:
                git.run(["merge", "--ff-only", "--no-edit", "--no-overwrite-ignore", candidate])
            except AgenticError as exc:
                raise AgenticError("fast-forward was interrupted or refused; inspect publication recovery",
                                   code="publication_recovery_required", details={"cause": str(exc)[:1000]}) from exc
            self.ctx.hook("overseer_after_publication_git", application_id=application_id)
            head = commit_of(git)
        _publishable(descends(git, candidate, head), "active history does not contain recorded candidate")
        dirty = is_dirty(git)
        staged = git.run(["diff", "--cached", "--name-only", "-z", "--no-renames"]).stdout.decode("utf-8", "strict").split("\0")
        for item in files:
            path = item["path"]
            _publishable(path not in staged, "affected active file is staged", path=path)
            content = committed(git, head, path, "publication_recovery_required",
                                "affected active path is no longer a regular file", path=path)
            _publishable(self._digest(path) == (None if content is None else sha256_hex(content)),
                         "affected active file has unrecorded edits", path=path)
        return head, dirty

    def _record_publication(self, conn, payload, operation_id, execution, files):
        application_id, change_id = payload["application_id"], execution["change_id"]
        candidate = execution["candidate_commit"]
        app, _ = self._current(conn, application_id, payload["expected_revision"])
        _publishable(app["phase"] == "prepared", "application changed during publication")
        if not one(conn, "SELECT 1 FROM changes WHERE change_id=?", change_id):
            before = next((event.get("before_entries", []) for event in reversed(events(conn, application_id))
                           if event.get("type") == "publication_intent" and event["execution"].get("change_id") == change_id), [])
            after = entries_touching(self.ctx.load_catalog_locked(), {item["path"] for item in files})
            actor = admitted_run(conn, app["run_id"], "application")["invocation"]["executor"]
            insert_event(conn, change_id=change_id, created_at=self.ctx.now(), kind="overseer_publication", files=files,
                         attribution={"actor_id": actor["actor_id"], "actor_kind": actor["actor_kind"],
                                      "reason": "Apply accepted Overseer delta", "source_refs": [f"delta:{app['delta_id']}"],
                                      "trust": self.ctx.attribution_source},
                         entry_refs=sorted({*before, *after}),
                         details={"application_id": application_id, "delta_id": app["delta_id"], "candidate_commit": candidate})
            conn.execute("UPDATE change_files SET commit_id=? WHERE change_id=?", (candidate, change_id))
        execution["stage"] = "merged"
        self._update(conn, application_id, "phase='merged', merge=?", canonical({
            "base": execution["integration_base"], "candidate": candidate, "merged_commit": candidate, "change_id": change_id}))
        conn.execute("UPDATE overseer_publications SET stage='merged' WHERE operation_id=?", (operation_id,))
        self._event(conn, application_id, {"type": "publication_merged", "execution": execution})
        return self._save(conn, operation_id, self._result(conn, application_id, execution))

    @staticmethod
    def _git_locks(git):
        """The lock files of a fast-forward that exist, each with its ``lstat``."""
        folder = Path(git.text(["rev-parse", "--absolute-git-dir"]).rstrip("\n"))
        branch = git.text(["symbolic-ref", "--quiet", "HEAD"], check=False).strip()
        found = {}
        for name in ("index", "HEAD", *([branch] if branch.startswith("refs/heads/") else [])):
            path = folder / (name + ".lock")
            try:
                found[path] = os.lstat(path)
            except FileNotFoundError:
                pass
        return found

    def _finish_cut_off_merge(self, git, base, candidate, files):
        """Finishes a fast-forward that ended inside Git, or refuses with nothing changed.

        It goes on only while every file and the index hold the old or the new approved version. That stays so after each
        step, so this can itself be cut off and run again."""
        def need(ok, reason, **details):
            _publishable(ok, f"active worktree changed before publication: {reason}", **details)

        def fields(*arguments):
            return git.run([*arguments]).stdout.decode("utf-8", "surrogateescape").split("\0")[:-1]

        locks, head = self._git_locks(git), commit_of(git)
        status = fields("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all")
        if head not in (base, candidate) or not locks and (head != base or not status):
            return
        now = time.time()
        for path, info in locks.items():
            need(stat.S_ISREG(info.st_mode), "a Git lock is not a plain file", lock=path.name)
            if now - info.st_mtime < GIT_LOCK_AGE:  # so is one from the future
                error = AgenticError("a Git lock file is too young to be taken as left behind",
                                     code="publication_recovery_required", details={"lock": path.name})
                error.owner_message = GIT_AT_WORK
                raise error

        paths = [item["path"] for item in files]
        others = sorted({entry[3:] for entry in status} - set(paths))
        need(head != base or not others, "another file differs", paths=others[:20])

        def versions(revision):
            """``{path: (mode, object)}``"""
            records = (record.partition("\t") for record in fields("ls-tree", "-r", "-z", revision, "--", *paths))
            return {path: tuple(meta.split(" ")[::2]) for meta, _, path in records}

        new, old = versions(candidate), versions(base)
        modes = _platform.family() != "windows" and git.text(["config", "--type=bool", "--get", "core.fileMode"],
                                                              check=False).strip() != "false"
        pending = {}
        for item in files:
            path = item["path"]
            content = self._digest(path)
            need(content is not False, "a file is of another kind", path=path)
            runs = content is not None and bool(self.ctx.tree.mode(path) & 0o100)

            def holds(version, sha):
                return sha == content and (content is None or not modes or runs == (version[path][0] == "100755"))

            if not holds(new, item["after_sha256"]):
                need(holds(old, item["before_sha256"]), "a file holds neither the old nor the new version", path=path)
                pending[path] = content
        staged = fields("diff-index", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z", head)
        for meta, path in zip(staged[::2], staged[1::2]):
            _, mode, _, oid, _ = meta.split(" ")
            version = None if mode == "000000" else (mode, oid)
            need(version == new.get(path) if path in paths else head != base, "the index holds another version", path=path)

        for path, seen in locks.items():
            info = os.lstat(path)
            need((info.st_ino, info.st_mtime_ns, info.st_size) == (seen.st_ino, seen.st_mtime_ns, seen.st_size),
                 "a Git lock changed meanwhile", lock=path.name)
            os.unlink(path)
        if head == candidate:
            return
        for path, seen in pending.items():
            need(self._digest(path) == seen, "a file changed meanwhile", path=path)
            if path in new:
                mode, oid = new[path]
                self.ctx.tree.write_atomic(path, git.run(["cat-file", "blob", oid]).stdout,
                                           mode=0o755 if mode == "100755" else 0o644)
            else:
                self.ctx.tree.delete(path)
        git.run(["read-tree", "-m", "-i", candidate])  # the index alone, whatever the files are
        git.run(["update-ref", "-m", "publication finished by recovery", "HEAD", candidate, base])

    def recovery_status(self, application_id):
        uuid(application_id, "application_id")
        self._configured()
        with self.ctx.store.reader() as conn:
            app = application_row(conn, application_id)
            row = one(conn, f"SELECT *, {UNFINISHED_PUBLICATION} AS unfinished FROM overseer_publications WHERE "
                      "application_id=? ORDER BY rowid DESC LIMIT 1", application_id)
            pending = bool(row and row["unfinished"])
            if pending:
                execution = self._reserved_execution(conn, row)
            else:
                execution = self._last_execution(conn, application_id, app["plan_revision"])
            return {"application_id": application_id, "recovery_required": pending,
                    "stage": row["stage"] if pending else execution["stage"] if execution else app["phase"],
                    "execution": execution, "diagnostics": json.loads(row["observed_errors"]) if pending else [],
                    "allowed_actions": ["recover"] if pending else []}

    def _reserved_execution(self, conn, publication):
        row = one(conn, "SELECT result FROM overseer_operations WHERE operation_id=?", publication["operation_id"])
        if row is None:
            return None
        execution = json.loads(row[0])["execution"]
        self._validate_execution(execution)
        return execution

    def pending_publications(self):
        """The interrupted publications of all applications. Needs no ``configure_runtime``."""
        result = []
        with self.ctx.store.reader() as conn:
            for row in conn.execute(
                    "SELECT p.*, a.delta_id, a.run_id, a.revision FROM overseer_publications p JOIN delta_applications a ON "
                    f"a.id=p.application_id WHERE p.{UNFINISHED_PUBLICATION} ORDER BY p.operation_id"):
                admission = admitted_run(conn, row["run_id"], "application")
                files = []
                for item in json.loads(row["file_hashes"]):
                    current = self._digest(item["path"])
                    known = {item["before_sha256"]: "pending", item["after_sha256"]: "applied"}
                    files.append({"path": item["path"], "action": item["action"], "state": known.get(current, "conflict"),
                                  "current_sha256": current or None, "before_sha256": item["before_sha256"],
                                  "after_sha256": item["after_sha256"]})
                result.append({"change_id": row["change_id"], "kind": "overseer_publication",
                               "actor_id": admission and admission["invocation"]["executor"]["actor_id"],
                               "application_id": row["application_id"], "application_revision": row["revision"],
                               "delta_id": row["delta_id"], "stage": row["stage"], "files": files,
                               "diagnostics": json.loads(row["observed_errors"])})
        return result

    def recover_pending(self):
        finished = []
        for item in self.pending_publications():
            try:
                # The same ID for the same change, so that a call that was cut off is continued by the next one.
                self.recover(item["application_id"], expected_revision=item["application_revision"],
                             operation_id="offline-recovery:" + item["change_id"])
            except Exception as exc:
                error = AgenticError(
                    f"the interrupted publication {item['change_id']} could not be finished and stays pending: {exc}",
                    code=getattr(exc, "code", "internal_error"),
                    details={**getattr(exc, "details", {}), "application_id": item["application_id"],
                             "change_id": item["change_id"], "finished_change_ids": [done["change_id"] for done in finished]})
                error.owner_message = getattr(exc, "owner_message", None)
                raise error from exc
            finished.append(item)
        return finished

    def recover(self, application_id, *, expected_revision, operation_id):
        self._configured()
        payload = {"application_id": application_id, "expected_revision": expected_revision}
        with self._claim("applications.recover", payload, operation_id, any_state=True) as saved:
            if saved:
                return self._replay(saved)
            with self.ctx.store.reader() as conn:
                self._current(conn, application_id, expected_revision)
                row = one(conn, f"SELECT * FROM overseer_publications WHERE application_id=? AND {UNFINISHED_PUBLICATION} "
                          "ORDER BY rowid DESC LIMIT 1", application_id)
                must(row, "invalid_transition", "no interrupted publication for application")
                execution = self._reserved_execution(conn, row)
            _publishable(execution, "publication intent is missing")
            files = json.loads(row["file_hashes"])
            require_editable(item["path"] for item in files)
            columns = {"change_id": "change_id", "expected_base": "integration_base", "candidate_commit": "candidate_commit",
                       "candidate_tree": "candidate_tree", "branch_ref": "branch", "worktree_ref": "worktree_path",
                       "state_ref": "state_path"}
            _publishable(all(row[column] == execution[key] for column, key in columns.items()),
                         "publication intent does not match execution")
            git, base, candidate = git_for(self.ctx), execution["integration_base"], execution["candidate_commit"]
            _publishable(is_built_on(git, candidate, base, execution["candidate_tree"])
                         and self._publication_files(git, base, candidate) == files,
                         "publication candidate or file hashes changed")
            return self._finish_publication(payload, row["operation_id"], execution, files, operation_id)
