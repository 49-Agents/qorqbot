"""Regression coverage for the shipped owner handoff, not a synthetic role skill."""
import base64
from pathlib import Path
import unittest

from qorqut.agentic import inventory_sources
from qorqut.agentic.support import read_yaml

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
        skill = next(e for e in authored["entries"] if e["path"] == "native/skills/owner-brief/SKILL.md")
        self.assertEqual(skill["kind"], "skill")
        role = next(b for b in catalog["bindings"] if b["kind"] == "role" and b["native_id"] == "ordubashy")
        self.assertIn({"native_skill_id": "owner-brief", "canonical_entry": f"{package['id']}/{skill['id']}"},
                      role["skills"])
