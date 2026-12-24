"""An instruction update sealed while the role skill existed still re-derives exactly as sealed.

The role skill is retired: a new inventory does not carry it. A retained update that was sealed with it is
re-derived from its witnessed files by today's composition code and compared with the stored inventory, so the
replay must still know the skill's alias and the host module's contract that reads it.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from qorqut.agentic import inventory
from qorqut.agentic.inventory import Inventory, _compose_inventory
from qorqut.agentic.managed_witness import _WitnessInventory
from qorqut.agentic.support import Source, digest
from qorqut_agentic.behavior import sources as shipped

HOST_PACKAGES = ("qorqut", "bazarlyk")
MODULE = "app/{}/agents/role_workflow.py"
SKILL = "app/{}/agents/skills/role/SKILL.md"
MODULE_TEXT = (b"def skill_files(*, agentic_view):\n"
               b"    return {'SKILL.md': read_resource(agentic_view, 'host', '%s')}\n\n\n"
               b"def skill_metadata(*, agentic_view):\n"
               b"    return {}\n")
SKILL_TEXT = b"---\nname: role\ndescription: Start or resume work as this agent.\n---\nRole text.\n"
COMPONENT = dict(commit="a" * 40, tree="b" * 40, snapshot_sha256="c" * 64)


class SealedWithRoleSkill(Inventory):
    """How an update was composed while the role skill existed: the alias was active, and the role module's
    reading of its skill was recorded as a composition contract, like the cleanup module's."""

    def builtin_skill_composition(self, source, package, path, tree):
        super().builtin_skill_composition(source, package, path, tree)
        if path == MODULE.format(self.host_package):
            self.composition.setdefault((source.id, path), []).append(dict(
                asset_path=SKILL.format(self.host_package), parameters=[], source_site=path + ":skill_files",
                lines=[2], source_sha256=digest(self.read(source, path))))


class RetiredRoleSkill(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()

    def folders(self, host_package):
        host, roles = self.base / "host", self.base / "roles"
        module, skill = MODULE.format(host_package), SKILL.format(host_package)
        for root, name, body in ((host, module, MODULE_TEXT % skill.encode()),
                                 (roles, shipped.ROOT + "/host/" + skill, SKILL_TEXT)):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(body)
        return host, roles

    def compose(self, inv, host_package):
        host, roles = self.folders(host_package)
        inv.sources = {key: Source(key, root, key, True, inv.diagnostics, export_component=COMPONENT, manifest_digest="d" * 64)
                       for key, root in (("host", host), ("roles", roles))}
        return _compose_inventory(inv, set(), (), None)

    def sealed(self, host_package):
        key = ("host", SKILL.format("qorqut"))
        # The index as it stood then, as far as this update uses it: the role skill's alias, active.
        with (patch.object(inventory.instruction_sources, "locations", return_value={key: shipped.ROOT + "/host/" + key[1]}),
              patch.object(inventory.instruction_sources, "retired", return_value=frozenset())):
            return self.compose(SealedWithRoleSkill(host_package=host_package), host_package)

    def test_the_sealed_inventory_carries_the_role_skill(self):
        for host_package in HOST_PACKAGES:
            with self.subTest(host_package=host_package):
                standard = self.sealed(host_package)
                files = next(p for p in standard["packages"] if p["id"] == "imported-host-builtins")["files"]
                self.assertIn("native/" + SKILL.format(host_package), files)
                self.assertIn("native/extracted/" + MODULE.format(host_package) + "/composition.json", files)

    def test_replay_re_derives_the_sealed_inventory(self):
        for host_package in HOST_PACKAGES:
            with self.subTest(host_package=host_package):
                standard = self.sealed(host_package)
                self.assertEqual(self.compose(_WitnessInventory(host_package=host_package), host_package), standard)

    def test_a_new_inventory_does_not_carry_the_role_skill(self):
        for host_package in HOST_PACKAGES:
            with self.subTest(host_package=host_package):
                files = next(p for p in self.compose(Inventory(host_package=host_package), host_package)["packages"]
                             if p["id"] == "imported-host-builtins")["files"]
                self.assertNotIn("native/" + SKILL.format(host_package), files)
                self.assertNotIn("native/extracted/" + MODULE.format(host_package) + "/composition.json", files)


class RoleSkillAlias(unittest.TestCase):
    """The shipped alias index never loses the role skill's entry: it is retired, not deleted."""
    key = ("host", SKILL.format("qorqut"))
    assets = "app/qorqut/agents/skills"

    def test_the_alias_still_resolves_but_supplies_nothing_new(self):
        self.assertIn(self.key, shipped.retired())
        self.assertEqual(shipped.location(*self.key), shipped.ROOT + "/host/" + self.key[1])
        self.assertNotIn(self.key[1], shipped.paths("host", self.assets))
        self.assertIn(self.key[1], shipped.paths("host", self.assets, include_retired=True))


if __name__ == "__main__":
    unittest.main()
