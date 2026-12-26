from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
from typing import Any

from .adapters import (AdapterContext, adapter_for, destination_for, executor_for_component, executor_for_installation,
                       observed_run)
from .errors import ReconciliationRequired, ReleaseError, UncertainRemoteEffect, UnsupportedAdapter, refuse
from .gitops import cleanup_component, merge_component, prepare_cleanup, prepare_merge, reconcile_cleanup, reconcile_merge
from .io import InstallationLock, RecordStore, digest, redact
from .manifest import dependency_order, load_manifest, load_plan, plan_manifest

SCOPES = ("merge", "deploy", "adopt", "recover", "cleanup")
_TESTED = ("check", "build")
_PREREQUISITES = {"build": (), "merge": _TESTED, "stage": _TESTED,
                  "deploy": (*_TESTED, "stage", "merge"), "adopt": (*_TESTED, "stage", "merge")}


def _steps(record):
    return record.get("steps", {})


def _effect_unknown(step):
    status = step.get("status")
    return status == "running" or status == "failed" and step.get("after", {}).get("external_effect") == "unknown"


class ReleaseWorker:
    def __init__(self, plan: dict[str, Any], *, records_root: Path, installation_config: dict[str, Any] | None = None,
                 executor: Any=None):
        migration, frozen = plan.get("migration"), plan.get("installation", {})
        refuse(isinstance(migration, dict) and migration.get("required"),
               "required migrations are not supported by release-worker; "
               "execute a separately reviewed migration lifecycle before deployment", UnsupportedAdapter)
        refuse(plan.get("installation_digest") != digest(frozen),
               "plan is missing a valid frozen installation configuration digest")
        refuse(installation_config is not None and digest(installation_config) != digest(frozen),
               "installation configuration override does not match the frozen plan")
        self.plan = plan
        self.records_root = records_root
        self.store = RecordStore(records_root, plan["release_id"])
        self.installation_config = frozen
        self._executor_override = executor
        self.executor = executor or executor_for_installation(frozen)
        self.artifact_root = self.store.directory / "artifacts"

    @classmethod
    def from_plan_path(cls, path: Path, **kwargs: Any) -> "ReleaseWorker":
        return cls(load_plan(path), **kwargs)

    @classmethod
    def from_manifest_path(cls, path: Path, *, records_root: Path, **kwargs: Any) -> "ReleaseWorker":
        return cls(plan_manifest(load_manifest(path)), records_root=records_root, **kwargs)

    def initialize(self) -> dict[str, Any]:
        return self.store.create(self.plan)

    def _lock(self, configuration, executor):
        return InstallationLock(configuration, self.plan["installation"]["id"], executor=executor)

    def _executor(self, component, action):
        return self._executor_override or executor_for_component(
            component, self.installation_config, self.executor, action=action)

    @contextmanager
    def _locked(self, actions):
        """Hold one lock per destination; yields the installation's own and a lookup by component and action."""
        primary = self._lock(self.installation_config, self.executor)
        locks = {}

        def shared(lock):
            return locks.setdefault((getattr(lock.executor, "host", None) or "localhost", str(lock.path)), lock)

        shared(primary)
        by_step = {(component["id"], action): shared(self._lock(
                       destination_for(component, self.installation_config, action), self._executor(component, action)))
                   for component in self.plan["components"] for action in sorted(actions)}
        with ExitStack() as held:
            for _, lock in sorted(locks.items(), key=lambda item: item[0]):  # one order for all workers: no deadlock
                held.enter_context(lock)
            primary.assert_owned()
            yield primary, lambda component, action: by_step.get((component["id"], action), primary)

    def _context(self, executor):
        return AdapterContext(self.plan, self.artifact_root, self.installation_config, executor)

    def _step_context(self, record, components, action, lock):
        def evidence(name):
            return {item["id"]: _steps(record).get(f"{name}:{item['id']}", {}).get("after", {})
                    for item in self.plan["components"]}

        context = self._context(lock.guarded(self._executor(components[0], action)))
        context.components = tuple(components)
        context.stage_evidence, context.build_evidence = evidence("stage"), evidence("build")
        return context

    def _check_approval(self, scope, confirm):
        approval = self.store.load().get("approvals", {}).get(scope)
        refuse(not confirm, f"{scope} requires explicit confirmation after recorded owner authorization")
        refuse(not approval or approval.get("plan_digest") != self.plan["plan_digest"],
               f"no current recorded {scope} authorization is bound to this plan")

    def _units(self, action):
        """The steps of an action, each with the components it covers; the first one names it."""
        components = self.plan["components"]
        if action == "deploy":
            components = dependency_order(components, "deployment-unit dependency cycle after runtime grouping")
        groups = {}
        for component in components:
            key = component["id"]
            if action in {"merge", "cleanup"}:
                key = str(Path(component["repository"]).resolve())
            if action == "merge":
                key = key, component["source_commit"], component.get("base_commit", ""), component["target_branch"]
            groups.setdefault(key, []).append(component)
        return [(f"{action}:{group[0]['id']}", group) for group in groups.values()]

    def _check_prerequisites(self, action, components):
        if action not in _PREREQUISITES:
            return
        steps, plan_digest = _steps(self.store.load()), self.plan["plan_digest"]

        def bound(step):
            return step.get("status") == "succeeded" and step.get("before", {}).get("plan_digest") == plan_digest

        def proves(step_id, step, required, component):
            before, identifier = step.get("before", {}), component["id"]
            covered = step_id == f"{required}:{identifier}" or (
                step_id.startswith(required + ":") and identifier in before.get("component_ids", []))
            commit = before.get("source_commits", {}).get(identifier, before.get("source_commit"))
            return covered and bound(step) and commit == component["source_commit"]

        declared = self.plan.get("checks") or self.plan.get("configuration_requirements")
        refuse(declared and not bound(steps.get("check:release", {})),
               "release-level checks and configuration requirements must succeed before advancing")
        # A deployment can change what every component runs with, so it needs the evidence of all of them.
        for component in self.plan["components"] if action == "deploy" else components:
            for required in _PREREQUISITES[action]:
                refuse(not any(proves(step_id, step, required, component) for step_id, step in steps.items()),
                       f"{required} evidence is required for exact component input {component['id']} before advancing")

    def _run_release_checks(self, executor):
        step_id = "check:release"
        if _steps(self.store.load()).get(step_id, {}).get("status") == "succeeded":
            return
        declared = {key: self.plan.get(key, []) for key in ("checks", "configuration_requirements")}
        self.store.step_started(step_id, before={"plan_digest": self.plan["plan_digest"],
                                                 "declarations_digest": digest(declared)})
        try:
            observed = {
                "notes": [item["note"] for item in declared["checks"] if "note" in item],
                "checks": [observed_run(executor, item["command"]) for item in declared["checks"] if "note" not in item],
                "configuration_requirements": [{"name": item["name"], **observed_run(executor, item["check"])}
                                               for item in declared["configuration_requirements"]],
            }
        except Exception as exc:
            self.store.step_failed(step_id, error=str(exc), after={"external_effect": False})
            raise
        self.store.step_finished(step_id, after=observed)

    def authorize(self, scope: str, evidence_path: Path) -> dict[str, Any]:
        refuse(scope not in SCOPES, f"unsupported authorization scope: {scope}")
        evidence = json.loads(evidence_path.read_text())
        with self._lock(self.installation_config, self.executor) as lock, lock.hold_scope("authorize:" + scope):
            return self.store.authorize(scope, evidence)

    def _run(self, action, effect=None, confirm=False):
        """Without an effect the adapter's method of that name does the work."""
        with self._locked({action}) as (primary, lock_of):
            self.initialize()
            if action in SCOPES:
                self._check_approval(action, confirm)
            if action == "check":
                with primary.hold_scope("check:release"):
                    self._run_release_checks(primary.guarded(self.executor))
            results = {}
            for step_id, components in self._units(action):
                self._check_prerequisites(action, components)
                record = self.store.load()
                step = _steps(record).get(step_id, {})
                if step.get("status") == "succeeded":
                    after = step.get("after")
                else:
                    refuse(_effect_unknown(step), f"{step_id}: reconcile the uncertain external effect with resume "
                                                  "before retrying", ReconciliationRequired)
                    context = self._step_context(record, components, action, lock_of(components[0], action))
                    after = self._run_step(step_id, action, effect, step, context, confirm)
                results.update((item["id"], after) for item in components)
            return {"release_id": self.plan["release_id"], "action": action, "results": results}

    def _run_step(self, step_id, action, effect, earlier, context, confirm):
        component, lock = context.components[0], context.executor.lock
        adapter = adapter_for(component)
        effect = effect or getattr(adapter, action)
        before = {"component_ids": [item["id"] for item in context.components],
                  "source_commits": {item["id"]: item["source_commit"] for item in context.components},
                  "source_commit": component["source_commit"], "plan_digest": self.plan["plan_digest"]}
        prepare = {"merge": prepare_merge, "cleanup": prepare_cleanup}.get(action)
        if prepare:
            # A retry keeps the recorded intent, so that it can only repeat what was approved.
            key = action + "_intent"
            context.operation_intent = earlier.get("before", {}).get(key) or prepare(component, confirm=confirm)
            before[key] = context.operation_intent
        if action == "cleanup":
            context.phase_callback = lambda name, result: self.store.append(
                "cleanup_phase", step_id=step_id, phase=name,
                record_patch={"steps": {step_id: {"cleanup_phases": {name: result}}}})
        try:
            with lock.hold_scope(f"{action}:{step_id}"):
                self.store.step_started(step_id, before=before)
                after = redact(effect(component, context))
                lock.assert_owned()
                self.store.step_finished(step_id, after=after)
                return after
        except Exception as exc:
            unknown = isinstance(exc, UncertainRemoteEffect) or action in SCOPES and action != "cleanup"
            try:
                lock.assert_owned()
                self.store.step_failed(step_id, error=str(exc), after={"external_effect": "unknown" if unknown else False})
            except ReleaseError:
                pass  # without the lock the record belongs to another worker
            raise

    def inspect(self) -> dict[str, Any]:
        return {component["id"]: adapter_for(component).inspect(component, self._context(self._executor(component, "inspect")))
                for component in self.plan["components"]}

    def check(self) -> dict[str, Any]:
        return self._run("check")

    def build(self) -> dict[str, Any]:
        return self._run("build")

    def stage(self) -> dict[str, Any]:
        return self._run("stage")

    def merge(self, *, confirm: bool) -> dict[str, Any]:
        return self._run("merge", lambda component, context: merge_component(
            component, confirm=confirm, intent=context.operation_intent), confirm=confirm)

    def deploy(self, *, confirm: bool) -> dict[str, Any]:
        def effect(component, context):
            adapter = adapter_for(component)
            if adapter.runtime:
                return adapter.deploy_group(list(context.components), context)
            return {"deployed": False, "reason": "no runtime deployment"}

        return self._run("deploy", effect, confirm=confirm)

    def adopt(self, *, confirm: bool) -> dict[str, Any]:
        selected = {item.get("component") for item in self.plan.get("adoption", []) if isinstance(item, dict)}

        def effect(component, context):
            if component["id"] in selected:
                return adapter_for(component).adopt(component, context)
            return {"adopted": False, "reason": "not explicitly selected in frozen plan"}

        return self._run("adopt", effect, confirm=confirm)

    def recover(self, *, confirm: bool) -> dict[str, Any]:
        return self._run("recover", confirm=confirm)

    def cleanup(self, *, confirm: bool) -> dict[str, Any]:
        return self._run("cleanup", lambda component, context: cleanup_component(
            component, confirm=confirm, intent=context.operation_intent, phase_callback=context.phase_callback),
            confirm=confirm)

    def status(self) -> dict[str, Any]:
        return self.store.load()

    def _unsettled(self):
        """The record and (step id, action, step) of each interrupted step."""
        record = self.store.load()
        return record, [(step_id, step_id.split(":", 1)[0], step)
                        for step_id, step in _steps(record).items() if _effect_unknown(step)]

    def _step_components(self, step_id, before):
        by_id = {component["id"]: component for component in self.plan["components"]}
        identifiers = before.get("component_ids") or [step_id.split(":", 1)[1]]
        refuse(not by_id.keys() >= set(identifiers),
               f"{step_id}: step names a component not present in the frozen plan", ReconciliationRequired)
        return [by_id[identifier] for identifier in identifiers]

    def _observe(self, step_id, action, before, context):
        component = context.components[0]
        if action not in {"merge", "cleanup"}:
            return adapter_for(component).reconcile(component, context, action, before)
        intent = (before or {}).get(action + "_intent")
        place, reconcile = (("the remote target", reconcile_merge) if action == "merge"
                            else ("cleanup state", reconcile_cleanup))
        refuse(not isinstance(intent, dict),
               f"{step_id}: {action} intent is missing; inspect {place} before retrying", ReconciliationRequired)
        try:
            return reconcile(component, intent)
        except ReleaseError as exc:
            return {"safe_to_retry": False, "reason": f"{action} reconciliation failed: {exc}"}

    def resume(self, *, confirm: bool = False) -> dict[str, Any]:
        """Only observes: a step that is safe to retry runs again with its own command."""
        _, waiting = self._unsettled()
        with self._locked({action for _, action, _ in waiting} or {"check"}) as (_, lock_of):
            record, waiting = self._unsettled()
            for step_id, action, step in waiting:
                components = self._step_components(step_id, step.get("before", {}))
                lock = lock_of(components[0], action)
                context = self._step_context(record, components, action, lock)
                with lock.hold_scope("resume:" + step_id):
                    observed = self._observe(step_id, action, step.get("before"), context)
                    settled = observed.get("already_succeeded")
                    refuse(not settled and not observed.get("safe_to_retry"),
                           f"{step_id}: {observed.get('reason', 'external state is uncertain')}", ReconciliationRequired)
                    lock.assert_owned()
                    if settled:
                        self.store.step_finished(step_id, after=observed)
                    else:
                        self.store.append("reconciled", step_id=step_id, record_patch={
                            "steps": {step_id: {"status": "reconciled", "reconciliation": observed}}})
            return self.status()
