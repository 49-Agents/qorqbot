"""The pane's record-list workspace types that installed extensions declare (docs/EXTENSION-CONTRACT.md section 6).

A type exists while its extension is ready and in effect for at least one agent, exactly as that extension's record types
do; its lists are answered by ``workspace_types`` and drawn by the dashboard's own ``record_lists`` renderer. An extension
without the key gives no type, and the code-declared workspace types are unchanged.
"""
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest

from test_extension_registry import ORDUBASHY, StoreCase
from qorqut.extension_workspaces import HostWorkspaceTypes
from qorqut.workspaces import WorkspaceService
from qorqut_operations.contracts import plain

CONTENT = Path(__file__).resolve().parent / "fixtures" / "extension-contract" / "content"
LISTS = [
    {"id": "pieces", "label": "Pieces of content", "icon": "pencil",
     "record_types": ["content_piece", "content_blob"]},
    {"id": "posts", "label": "Posts", "icon": "newspaper", "record_types": ["content_posting", "content_post"]},
]


class WorkspaceTypeTests(StoreCase):
    def content(self):
        """The example extension that declares one pane tab of its own record types."""
        return shutil.copytree(CONTENT, self.downloaded / "content")

    def types(self, found):
        with self.database.read() as uow:
            return HostWorkspaceTypes(found).types(connection=uow.connection)

    def test_a_ready_extension_in_effect_gives_one_type_with_its_lists(self):
        self.content()
        found = self.start()
        [item] = self.types(found)
        self.assertEqual(item.key, "ext_content")
        self.assertEqual(item.supported_roles, frozenset({"ordubashy"}))
        self.assertEqual(plain(item.view()), {
            "key": "ext_content", "display_name": "Content", "supported_roles": ["ordubashy"],
            "renderer": "record_lists", "presentation_actions": [], "description": "", "lists": LISTS})

    def test_the_type_follows_the_extension_being_ready_and_on(self):
        folder = self.content()
        # Ready and on for nobody: no tab until somebody switches it on, and none again once switched off.
        self.manifest(folder, lambda data: data["agents"].pop("on_after_setup"))
        found = self.start()
        self.assertEqual(self.types(found), ())
        self.write(lambda uow: found.switch("content", ORDUBASHY, True, uow=uow))
        self.assertEqual([item.key for item in self.types(found)], ["ext_content"])
        self.write(lambda uow: found.switch("content", ORDUBASHY, False, uow=uow))
        self.assertEqual(self.types(found), ())
        # A switch made before the extension is ready is kept, and the tab appears only once it is ready.
        found = self.start()
        self.write(lambda uow: found.set_status("content", "setting_up", "Waiting for the token.", uow=uow))
        self.write(lambda uow: found.switch("content", ORDUBASHY, True, uow=uow))
        self.assertEqual(self.types(found), ())
        self.write(lambda uow: found.set_status("content", "ready", uow=uow))
        self.assertEqual([item.key for item in self.types(found)], ["ext_content"])
        self.write(lambda uow: found.set_status("content", "needs_attention", "The token was refused.", uow=uow))
        self.assertEqual(self.types(found), ())

    def test_an_extension_without_the_key_gives_no_type(self):
        self.place()  # network: record types, but no workspace declaration
        found = self.start()
        self.assertEqual(self.types(found), ())
        self.content()
        found = self.start()
        self.assertEqual([item.key for item in self.types(found)], ["ext_content"])

    def test_the_workspace_types_read_carries_the_lists_and_the_roles(self):
        self.content()
        found = self.start()
        service = WorkspaceService(SimpleNamespace(), hosted=HostWorkspaceTypes(found))
        with self.database.read() as uow:
            answer = service.read_types(None, {}, uow)
        self.assertEqual([item["key"] for item in answer["types"]], ["focus", "ext_content"])
        self.assertEqual(answer["types"][-1]["lists"], LISTS)
        # The code-declared Focus type keeps the shape it always had: no lists.
        self.assertNotIn("lists", answer["types"][0])
        with self.database.read() as uow:
            self.assertEqual([item["key"] for item in service.read_types(None, {"role_id": "ordubashy"}, uow)["types"]],
                             ["focus", "ext_content"])
            self.assertEqual([item["key"] for item in service.read_types(None, {"role_id": "global-worker"}, uow)["types"]],
                             ["focus"])
            self.assertEqual(service.read_types(None, {"role_id": "learning-applier"}, uow)["types"], [])

    def test_a_service_without_the_provider_answers_the_types_it_always_did(self):
        service = WorkspaceService(SimpleNamespace())
        with self.database.read() as uow:
            self.assertEqual([item["key"] for item in service.read_types(None, {}, uow)["types"]], ["focus"])


if __name__ == "__main__":
    unittest.main()