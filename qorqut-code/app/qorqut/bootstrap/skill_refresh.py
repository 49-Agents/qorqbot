from __future__ import annotations

import hashlib
from pathlib import Path

from qorqut.catalog.packages import content_hash, files_digest, relative_path
from qorqut_operations.storage import safe_io
from .client import path_has_symlink
from .tool_permissions import repair, replace

REPAIRABLE = {"selected_skills_changed", "tool_configuration_changed"}


def refresh(resolver, principal, config, registration_id, runtime):
    """Rewrite intact managed skill files when only their instructions changed."""
    from .preparation import managed_skill_file, skill_projection

    data = config.to_dict()
    status = data["preparation"].get("runtimes", {}).get(runtime, {})
    drift = set(status.get("projection_drift", ()))
    if ("selected_skills_changed" not in drift or drift - REPAIRABLE
            or not status.get("compatibility", {}).get("supported")):
        return False
    with repair(resolver, principal, data, registration_id, "skill") as (registrations, registration, changes):
        projection = registration["projection_json"]
        files, selected = skill_projection(resolver, data)
        # Another skill set can change other generated files: that needs a full preparation.
        if set(selected) != set(projection.get("selected_skills", {})):
            return False
        workspace = Path(data["workspace"])
        recorded = projection.get("files", {})
        previous = {name for name in recorded if managed_skill_file(name)}
        before = {}
        for name in previous | set(files):
            path = workspace / relative_path(name)
            if path_has_symlink(path):
                return False
            if name in recorded:
                if not path.is_file() or content_hash(safe_io.read_bytes(path)) != recorded[name]:
                    return False
                before[name] = safe_io.read_bytes(path)
            elif path.exists():
                return False
        for name in sorted(files):
            if recorded.get(name) != content_hash(files[name]):
                replace(changes, workspace / relative_path(name), before.get(name), files[name])
        for name in sorted(previous - set(files)):
            path = workspace / relative_path(name)
            changes.append((path, before[name], None))
            safe_io.unlink(path, expected_hash=hashlib.sha256(before[name]).hexdigest())
        hashes = {name: digest for name, digest in recorded.items() if name not in previous}
        hashes.update({name: content_hash(body) for name, body in files.items()})
        skills = {name: body for name, body in files.items() if name.startswith(".claude/skills/")}
        projection = {**projection, "files": dict(sorted(hashes.items())), "selected_skills": selected,
                      "skills_digest": files_digest(skills)}
        resolver.check_agentic_revision(data["agentic_catalog_revision"])
        registrations.update(registration_id, {"projection_json": projection,
            "skills_digest": projection["skills_digest"]}, expected_revision=registration["revision"])
    return True
