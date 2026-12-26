"""Regression coverage for the shipped role's skill inventory."""
import base64
import json
from pathlib import Path
import unittest

from qorqut.agentic import inventory_sources
from qorqut.agentic.support import read_yaml
from qorqut_agentic.behavior.instructions import from_catalog

DEFAULTS = Path(__file__).resolve().parents[3] / "qorqut-agentic/src/qorqut_agentic/resources/defaults"


class OwnerBriefPackagingTests(unittest.TestCase):
    def test_canonical_role_inventory_matches_authored_catalog(self):
        # Exercise the offline source-inventory path. Only the roles supplier is the subject
        # of this check; host/email omissions and local Git cleanliness are not role defects.
        catalog = inventory_sources({"roles": str(DEFAULTS)}, [])
        package = next(p for p in catalog["packages"] if p["id"] == "imported-role-skills")
        source = "operations/imported-role-skills/agentic.yaml"
        self.assertFalse([d for d in catalog["diagnostics"] if d.get("path") == source], catalog["diagnostics"])
        authored = read_yaml(base64.b64decode(package["manifest_file"]["content_base64"]))
        entries = {entry["path"]: entry for entry in authored["entries"]}
        self.assertNotIn("native/skills/owner-brief/SKILL.md", entries)
        self.assertFalse((DEFAULTS / "operations/imported-role-skills/native/skills/owner-brief").exists())
        role = next(b for b in catalog["bindings"] if b["kind"] == "role" and b["native_id"] == "ordubashy")
        self.assertNotIn("owner-brief", {skill["native_skill_id"] for skill in role["skills"]})
        role_manifest = read_yaml((DEFAULTS / "roles/imported-roles/native/roles/ordubashy/role.yaml").read_bytes())
        self.assertNotIn("brief_submit", role_manifest["default_tool_policy"])
        self.assertEqual(role_manifest["default_tool_policy"]["signoffs_input_create"], "allow")
        for name, asset in (("owner-input", "asset-e7fd82311103ade31a44"),
                            ("session-management", "asset-3a63607f0c1c8b76732c")):
            skill = entries[f"native/skills/{name}/SKILL.md"]
            self.assertEqual((skill["id"], skill["kind"]), (asset, "skill"))
            self.assertIn({"native_skill_id": name, "canonical_entry": f"{package['id']}/{asset}"}, role["skills"])

    def test_runtime_manifest_and_index_match_the_readable_messages(self):
        runtime = DEFAULTS / "operations/runtime-instructions"
        manifest = json.loads((runtime / "agentic.yaml").read_text())
        index = json.loads((runtime / "index.json").read_text())
        self.assertEqual({(entry["id"], entry["path"]) for entry in manifest["entries"]},
                         {(entry["id"], entry["path"]) for entry in index["entries"]})
        instructions = from_catalog(lambda path: (runtime / path).read_text())
        self.assertNotIn("workspace-worker-delegation", instructions.document["messages"])
