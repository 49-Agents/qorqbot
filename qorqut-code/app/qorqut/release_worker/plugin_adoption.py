"""Receipt-backed plugin publication, pin adoption and preparation recipe.

Invoked by release-worker after deployment. Selection, profile revisions and
capability additions are frozen in the release plan. No terminal is restarted.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil

from qorqut_system import private_files
from qorqut.release_worker.adapters import tree_digest
from qorqut.release_worker.errors import refuse
from qorqut.release_worker.io import atomic_json
from qorqut.release_worker.manifest import load_plan

_RATIONALE = "Owner-approved plugin release"
# What prepare_agent rewrites in an agent's workspace.
_PROJECTIONS = (".qorqut/registration.json", ".claude/settings.json", ".mcp.json", "CLAUDE.md", "AGENTS.md",
                ".codex/config.toml")


def supported_cli_version(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"codex-cli \d+\.\d+\.\d+", value.strip()) is not None


def plugin_changes(profile, artifact):
    pins = profile.get("plugins", [])
    refuse(sum(pin["id"] == artifact["id"] for pin in pins) != 1, "selected agent must already have exactly one plugin pin")
    return {"plugins": [{**pin, **artifact} if pin["id"] == artifact["id"] else pin for pin in pins]}


def _row(uow, query, key):
    return uow.connection.execute(query, (key,)).fetchone()


def _preflight(uow, agent_id, expected, journaled, artifact, root):
    """Everything the adoption of one agent needs, read and checked before any agent is changed."""
    row = _row(uow, "SELECT * FROM agent_profiles WHERE agent_id=?", agent_id)
    refuse(row is None or row["status"] != "active", "selected agent is absent or inactive")
    profile = json.loads(row["profile_json"])
    refuse(sum(pin["id"] == artifact["id"] for pin in profile.get("plugins", [])) != 1,
           "selected agent no longer has the plugin")
    registration = _row(uow, "SELECT * FROM machine_registrations WHERE principal_id=?", row["principal_id"])
    refuse(registration is None or registration["service_url"] != expected["service_url"],
           "selected agent registration changed")
    resumed = journaled.get("status") in {"updated", "prepared"}
    refuse(row["revision"] != (journaled if resumed else expected)["revision"],
           "selected profile revision changed; reconcile before continuing")
    workspace = root / row["workspace"]
    capture = json.loads((workspace / _PROJECTIONS[0]).read_text()).get("capture_transcripts")
    refuse(type(capture) is not bool, "transcript capture setting must be explicit")
    return {"row": dict(row), "profile": profile, "changes": plugin_changes(profile, artifact), "workspace": workspace,
            "capture": capture, "endpoint": registration["service_url"]}


def _back_up(folder, profile, workspace):
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_json(folder / "profile.json", profile)
    for relative in _PROJECTIONS:
        source, copy = workspace / relative, folder / relative
        if source.is_file() and not source.is_symlink():
            copy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copy2(source, copy)
            private_files.set_private(copy)


def adopt(plan_path, component_id, artifact_path, runtime_path, receipt_path):
    from qorqut.bootstrap.preparation import installed_versions, prepare_agent
    from qorqut.catalog.packages import load_package
    from qorqut.catalog.sources import load_sources
    from qorqut.release_worker.adoption_runtime import resolve
    from qorqut.service.runtime import build_runtime
    from qorqut.transport.auth import Authentication
    from qorqut_operations.contracts import InvocationOptions, Principal

    plan = load_plan(plan_path)
    plan_digest = plan["plan_digest"]
    approvals = json.loads(plan_path.with_name("record.json").read_text()).get("approvals", {})
    refuse(approvals.get("adopt", {}).get("plan_digest") != plan_digest,
           "plugin adoption requires the frozen plan's recorded authorization")
    component = next(item for item in plan["components"] if item["id"] == component_id)
    refuse(component["category"] != "plugin", "this recipe only adopts plugins")
    selected, recipe = component["adoption"]["agents"], component["adoption_recipe"]
    refuse(sorted(selected) != sorted(recipe["profiles"]), "frozen profile selection does not match selected agents")
    workspace, interpreter = resolve(plan, recipe, runtime_path)
    root = Path(recipe["projects_root"])
    runtime = build_runtime(root, workspace, worker_profiles=[])
    package = load_package(artifact_path, component["manifest"], "plugin", runtime.registry)
    kind, source, manifest = load_sources(workspace)[component_id]
    refuse(package.id != component_id or package.ref != load_package(source, manifest, kind, runtime.registry).ref,
           "live publication source does not match the transferred plugin artifact")
    versions = installed_versions()

    journal_path = receipt_path.with_suffix(".journal.json")
    journal = {"plan_digest": plan_digest, "component": component_id, "agents": {}}
    if journal_path.exists():
        earlier = json.loads(journal_path.read_text())
        refuse(any(earlier.get(key) != journal[key] for key in ("plan_digest", "component")),
               "adoption journal belongs to another release")
        journal = earlier
    done = journal["agents"]
    receipt_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with runtime.database.read() as uow:
        owner = Authentication(runtime.database, root).installation_owner(connection=uow.connection)[0]
        context = runtime.policy.context_for(owner.id, project_id=None, review_project_id=None, uow=uow)
        agents = {agent_id: _preflight(uow, agent_id, recipe["profiles"][agent_id], done.get(agent_id) or {}, package.ref, root)
                  for agent_id in selected}
    atomic_json(journal_path, journal)

    experiences = backup = None
    if component.get("experience_binding"):
        from qorqut.release_worker.experience_binding import bind_experiences
        experiences = bind_experiences(plan, component, artifact_path)
    if plan["installation"].get("session_backup"):
        from qorqut.release_worker.session_backup import bind_backup
        backup = bind_backup(plan)

    key = f"{plan['release_id']}:plugin:{component_id}"
    published = runtime.application.invoke_or_raise(
        context, "plugins_publish", {"source_id": component_id, "rationale": _RATIONALE},
        InvocationOptions(idempotency_key=f"{key}:publish"))
    refuse(published.status != "ok" or published.data["artifact"] != package.ref,
           "canonical plugin publication did not return the exact artifact")
    journal["published"] = package.ref
    atomic_json(journal_path, journal)

    def journaled(agent_id, status, revision):
        done[agent_id] = {"status": status, "revision": revision}
        atomic_json(journal_path, journal)

    for agent_id, agent in agents.items():
        status, row = done.get(agent_id, {}).get("status"), agent["row"]
        if status == "prepared":
            continue
        if status != "updated":
            _back_up(receipt_path.parent / "profile-backups" / agent_id, agent["profile"], agent["workspace"])
            updated = runtime.application.invoke_or_raise(
                context, "agents_update", {"agent_id": agent_id, "changes": agent["changes"], "rationale": _RATIONALE},
                InvocationOptions(expected_revision=row["revision"], idempotency_key=f"{key}:{agent_id}"))
            refuse(updated.status != "ok", "canonical agent update did not apply")
            with runtime.database.read() as uow:
                revision = _row(uow, "SELECT revision FROM agent_profiles WHERE agent_id=?", agent_id)[0]
            journaled(agent_id, "updated", revision)
        prepare_agent(runtime.resolver, Principal(agent_id, "agent"), endpoint=agent["endpoint"], versions=versions,
                      interpreter=interpreter, capture_transcripts=agent["capture"])
        with runtime.database.read() as uow:
            after = _row(uow, "SELECT revision,profile_json FROM agent_profiles WHERE agent_id=?", agent_id)
            registration = _row(uow, "SELECT profile_revision FROM machine_registrations WHERE principal_id=?", row["principal_id"])
        adopted = any(package.ref.items() <= pin.items() for pin in json.loads(after["profile_json"])["plugins"])
        refuse(not adopted or registration[0] != after["revision"], "prepared registration does not match adopted plugin")
        journaled(agent_id, "prepared", after["revision"])
    atomic_json(receipt_path, {
        "schema_version": 1, "operation": "adopt", "outcome": "succeeded", "release_id": plan["release_id"],
        "plan_digest": plan_digest, "component": component_id, "source_commit": component["source_commit"],
        "release": str(artifact_path), "artifact_digest": tree_digest(artifact_path), "agents": sorted(selected),
        "plugin": package.ref, "journal": str(journal_path), "experience_binding": experiences, "session_backup": backup})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "artifact", "runtime", "receipt"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--component", required=True)
    args = parser.parse_args()
    adopt(args.plan, args.component, args.artifact, args.runtime, args.receipt)


if __name__ == "__main__":
    main()
