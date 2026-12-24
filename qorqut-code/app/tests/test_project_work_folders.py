"""The project ``work`` folder a service start ensures: one idempotent mkdir per registered project.

Creation makes the folder for a new project (``test_project_folder_layout``); this step gives it to the projects a
store already held. A second run changes nothing, a project whose folder is missing is skipped rather than repaired,
and neither a ``work`` entry that is a file or a symbolic link nor a project folder that is a link is ever adopted. A
project whose folder cannot be made is skipped with a warning, the others get theirs and the service starts."""
import isolated_cli_environment

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from qorqut.composition.assembly import host_assembly
from qorqut.instance_paths import InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut.service.lifetime import LifetimeState, ServiceLifetime, ServiceStep
from qorqut.storage.project_folders import ensure_work_folders
from qorqut_operations.storage.database import Database


class WorkFolders(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="project work ")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.paths = InstancePaths(self.root, {})
        self.database = Database(self.root / "state.sqlite", assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.database.close)
        self.projects = self.root / "operations" / "projects"

    def register(self, slug, *, folder=None):
        """Insert a project row and make its folder, returning the folder's path."""
        with self.database.transaction() as uow:
            uow.repository("projects").insert({"id": "p-" + slug, "slug": slug, "name": slug,
                "workspace": str(self.projects / (folder or slug)),
                **({"parent_id": "p-parent", "folder": folder} if folder else {})})
        location = self.projects / (folder or slug)
        location.mkdir(parents=True, exist_ok=True)
        return location

    def test_a_registered_project_gets_a_work_folder(self):
        folder = self.register("alpha")
        result = ensure_work_folders(self.database, self.paths)
        self.assertTrue((folder / "work").is_dir())
        self.assertEqual(result, {"projects": 1, "created": 1})

    def test_a_second_run_changes_nothing_and_leaves_the_folder_as_it_is(self):
        folder = self.register("alpha")
        (folder / "work").mkdir()
        (folder / "work" / "build.txt").write_text("kept", encoding="utf-8")
        result = ensure_work_folders(self.database, self.paths)
        self.assertEqual(result, {"projects": 1, "created": 0})
        self.assertEqual((folder / "work" / "build.txt").read_text(encoding="utf-8"), "kept")

    def test_a_subproject_gets_its_work_folder_inside_its_own(self):
        parent = self.register("parent")
        child = self.register("child", folder="parent/subprojects/child")
        self.assertEqual(child, parent / "subprojects" / "child")
        ensure_work_folders(self.database, self.paths)
        self.assertTrue((parent / "work").is_dir())
        self.assertTrue((child / "work").is_dir())

    def test_a_project_whose_folder_is_missing_is_skipped_not_repaired(self):
        with self.database.transaction() as uow:
            uow.repository("projects").insert({"id": "p-gone", "slug": "gone", "name": "gone",
                "workspace": str(self.projects / "gone")})
        result = ensure_work_folders(self.database, self.paths)
        self.assertEqual(result, {"projects": 1, "created": 0})
        self.assertFalse(self.projects.exists())

    def skipped(self, folder, reason="symbolic link"):
        """One run that skips project alpha at ``folder``, serves the one after it and logs a single warning."""
        other = self.register("beta")
        with self.assertLogs("qorqut.storage.project_folders", "WARNING") as logged:
            result = ensure_work_folders(self.database, self.paths)
        self.assertEqual(result, {"projects": 2, "created": 1})
        self.assertTrue((other / "work").is_dir())
        self.assertEqual(len(logged.output), 1)
        for part in ("project alpha ", str(folder / "work"), reason):
            self.assertIn(part, logged.output[0])

    def test_a_work_entry_that_is_a_file_is_left_alone_and_its_project_skipped(self):
        folder = self.register("alpha")
        (folder / "work").write_text("not a folder", encoding="utf-8")
        self.skipped(folder)
        self.assertEqual((folder / "work").read_text(encoding="utf-8"), "not a folder")

    def test_a_work_entry_that_is_a_link_is_not_followed_and_its_project_skipped(self):
        folder = self.register("alpha")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, folder / "work")
        self.skipped(folder)
        self.assertEqual(os.readlink(folder / "work"), str(elsewhere))
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_a_work_link_to_nothing_makes_no_folder_at_its_target(self):
        folder = self.register("alpha")
        os.symlink(self.root / "nowhere", folder / "work")
        self.skipped(folder)
        self.assertEqual(os.readlink(folder / "work"), str(self.root / "nowhere"))
        self.assertFalse((self.root / "nowhere").exists())

    def test_a_project_folder_that_is_a_link_is_not_followed_and_its_project_skipped(self):
        folder = self.register("alpha")
        elsewhere = self.root / "elsewhere"
        folder.rename(elsewhere)
        os.symlink(elsewhere, folder)
        self.skipped(folder, "through a symlink")
        self.assertEqual(os.readlink(folder), str(elsewhere))
        self.assertEqual(list(elsewhere.iterdir()), [])

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "folder permissions do not bind this user")
    def test_a_project_folder_without_write_permission_is_skipped(self):
        folder = self.register("alpha")
        folder.chmod(0o500)
        self.addCleanup(folder.chmod, 0o700)
        self.skipped(folder, "Permission denied")
        self.assertEqual(list(folder.iterdir()), [])

    def test_the_service_starts_beside_a_work_entry_that_is_not_a_folder(self):
        folder = self.register("alpha")
        (folder / "work").write_text("not a folder", encoding="utf-8")
        started = []
        state = LifetimeState(ownership=SimpleNamespace(acquire=lambda: None, verify=lambda: None))
        after = ServiceStep("after", object(), start=lambda: started.append("after"))
        folders = lambda: ensure_work_folders(self.database, self.paths)
        lifetime = ServiceLifetime(self.database, None, lambda: None, (folders,), (after,), ("after",), state)
        with self.assertLogs("qorqut.storage.project_folders", "WARNING"):
            lifetime.start()
        self.assertEqual((state.phase, started), ("running", ["after"]))


if __name__ == "__main__":
    unittest.main()
