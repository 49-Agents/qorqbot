"""Prepared skill for operational cleanup and the coordinator's scheduled reviews."""

from qorqut_agentic.behavior.sources import seed_bytes

import yaml

from qorqut.agentic.text import read_resource
from qorqut.catalog.packages import files_digest


SKILL_NAME = "qorqut-cleanup"
SKILL_DIRECTORIES = (".claude/skills/qorqut-cleanup", ".agents/skills/qorqut-cleanup")


def skill_files(*, agentic_view=None):
    if agentic_view is None:
        return {"SKILL.md": seed_bytes("host", "app/qorqut/agents/skills/cleanup/SKILL.md")}
    body = read_resource(agentic_view, "host", "app/qorqut/agents/skills/cleanup/SKILL.md")["content"]
    return {"SKILL.md": body.encode("utf-8")}


def skill_metadata(*, agentic_view=None):
    content = skill_files(agentic_view=agentic_view)
    metadata = yaml.safe_load(content["SKILL.md"].decode().split("---", 2)[1])
    digest = files_digest(content)
    return {"id": SKILL_NAME, "name": SKILL_NAME, "description": metadata["description"],
            "read_for": metadata.get("read_for"),
            "source_path": "qorqut-core:cleanup", "materialization_hash": digest,
            "owner": {"kind": "core", "id": "cleanup-workflow"}, "version": "1",
            "digest": digest, "generated_path": SKILL_DIRECTORIES[0] + "/SKILL.md",
            "expected_discoverability": "project_skill_after_preparation"}


def fingerprint(*, agentic_view=None):
    return {"skill": files_digest(skill_files(agentic_view=agentic_view))}
