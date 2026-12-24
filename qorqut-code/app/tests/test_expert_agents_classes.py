"""Expert agent classes: a whole class is read, each broken folder is refused alone, and install replaces a folder whole."""
import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest

import yaml

from qorqut.expert_agents import classes
from qorqut_operations.errors import DomainError

DEFINITION = {
    "id": "business-planner",
    "title": "Business planner",
    "description": "Plans operational work with you and writes the work items for Ordubashy.",
    "tools": {"operational": "read", "context": "read", "web": "full", "groups": [], "add": [], "remove": []},
}


class Case(unittest.TestCase):
    def setUp(self):
        self.fresh_root()

    def fresh_root(self):
        """A new installation root, so a test that tries several broken folders keeps each one apart."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.loaded = self.root / "loaded-classes"
        self.loaded.mkdir()
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()

    def make(self, parent=None, name="business-planner", definition=None, class_id=None, instructions="# Who you are\n",
             message_hook="Update the summary.\n"):
        folder = (parent or self.loaded) / name
        folder.mkdir(parents=True)
        data = dict(DEFINITION if definition is None else definition)
        data["id"] = name if class_id is None else class_id
        (folder / "class.yaml").write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        if instructions is not None:
            (folder / "instructions.md").write_text(instructions, encoding="utf-8")
        if message_hook is not None:
            (folder / "message-hook.md").write_text(message_hook, encoding="utf-8")
        return folder

    def only_refusal(self):
        found, refused = classes.load(self.root)
        self.assertEqual(found, [])
        self.assertEqual(len(refused), 1)
        return refused[0]

    def revision(self):
        found, refused = classes.load(self.root)
        self.assertEqual(refused, [])
        self.assertEqual(len(found), 1)
        return found[0].revision


class LoadTest(Case):
    def test_a_whole_class_is_read(self):
        self.make(instructions="# Who you are\n\nYou are a business planner.\n")
        found, refused = classes.load(self.root)
        self.assertEqual(refused, [])
        self.assertEqual(len(found), 1)
        class_def = found[0]
        self.assertEqual(class_def.id, "business-planner")
        self.assertEqual(class_def.title, "Business planner")
        self.assertEqual(class_def.description, DEFINITION["description"])
        self.assertEqual(class_def.tools, classes.ToolGrant("read", "read", "full", (), (), ()))
        self.assertEqual(class_def.instructions, "# Who you are\n\nYou are a business planner.\n")
        self.assertEqual(class_def.message_hook, "Update the summary.\n")
        self.assertIsNone(class_def.skills_dir)
        self.assertRegex(class_def.revision, "^[0-9a-f]{64}$")

    def test_a_class_with_skills_names_its_folder(self):
        folder = self.make()
        (folder / "skills" / "planning").mkdir(parents=True)
        (folder / "skills" / "planning" / "SKILL.md").write_text("# Planning\n", encoding="utf-8")
        found, refused = classes.load(self.root)
        self.assertEqual(refused, [])
        self.assertEqual(found[0].skills_dir, folder / "skills")

    def test_the_named_tools_are_kept(self):
        tools = {**DEFINITION["tools"], "groups": ["mail"], "add": ["tasks_get"], "remove": ["tasks_list"]}
        self.make(definition={**DEFINITION, "tools": tools})
        found, refused = classes.load(self.root)
        self.assertEqual(refused, [])
        self.assertEqual(found[0].tools.groups, ("mail",))
        self.assertEqual(found[0].tools.add, ("tasks_get",))
        self.assertEqual(found[0].tools.remove, ("tasks_list",))

    def test_an_installation_without_loaded_classes_has_no_classes(self):
        self.assertEqual(classes.load(self.root / "nothing"), ([], []))

    def test_a_refused_class_does_not_stop_the_others(self):
        self.make()
        self.make(name="empty-planner", instructions=None)
        found, refused = classes.load(self.root)
        self.assertEqual([class_def.id for class_def in found], ["business-planner"])
        self.assertEqual([item["folder"] for item in refused], ["empty-planner"])
        self.assertEqual(refused[0]["reason"], "instructions.md is missing.")


class RefusalTest(Case):
    def test_an_id_outside_the_pattern_is_refused(self):
        self.make(name="Business-Planner")
        item = self.only_refusal()
        self.assertEqual(item["folder"], "Business-Planner")
        self.assertIn("lowercase letters, digits and hyphens", item["reason"])

    def test_an_id_that_is_not_the_folder_name_is_refused(self):
        self.make(name="planner", class_id="business-planner")
        self.assertIn("does not equal the id", self.only_refusal()["reason"])

    def test_a_layer_switch_outside_none_and_read_is_refused(self):
        for key in ("operational", "context"):
            with self.subTest(key=key):
                self.fresh_root()
                self.make(definition={**DEFINITION, "tools": {**DEFINITION["tools"], key: "all"}})
                self.assertIn(f"tools.{key}", self.only_refusal()["reason"])

    def test_a_web_switch_outside_none_and_full_is_refused(self):
        self.make(definition={**DEFINITION, "tools": {**DEFINITION["tools"], "web": "read"}})
        self.assertIn("tools.web", self.only_refusal()["reason"])

    def test_tool_lists_must_be_lists_of_names(self):
        for value in ("tasks_list", [1], {"name": "tasks_list"}):
            with self.subTest(value=value):
                self.fresh_root()
                self.make(definition={**DEFINITION, "tools": {**DEFINITION["tools"], "add": value}})
                self.assertIn("tools.add must be a list of names", self.only_refusal()["reason"])

    def test_missing_instruction_files_are_refused(self):
        for keyword, name in (("instructions", "instructions.md"), ("message_hook", "message-hook.md")):
            with self.subTest(name=name):
                self.fresh_root()
                self.make(**{keyword: None})
                self.assertEqual(self.only_refusal()["reason"], f"{name} is missing.")

    def test_a_folder_without_class_yaml_is_refused(self):
        (self.loaded / "empty").mkdir()
        self.assertEqual(self.only_refusal()["reason"], "class.yaml is missing.")

    def test_class_yaml_that_is_not_a_mapping_is_refused(self):
        folder = self.loaded / "empty"
        folder.mkdir()
        (folder / "class.yaml").write_text("- business-planner\n", encoding="utf-8")
        self.assertIn("must be a mapping", self.only_refusal()["reason"])

    def test_class_yaml_that_is_not_yaml_is_refused(self):
        folder = self.loaded / "broken"
        folder.mkdir()
        (folder / "class.yaml").write_text("id: [\n", encoding="utf-8")
        self.assertIn("is not valid YAML", self.only_refusal()["reason"])

    def test_a_missing_title_or_description_is_refused(self):
        for key in ("title", "description"):
            with self.subTest(key=key):
                self.fresh_root()
                self.make(definition={name: value for name, value in DEFINITION.items() if name != key})
                self.assertIn(f"needs the field {key!r}", self.only_refusal()["reason"])

    def test_an_unknown_field_is_refused(self):
        self.make(definition={**DEFINITION, "extra": True})
        self.assertEqual(self.only_refusal()["reason"], "class.yaml has the unknown field 'extra'.")

    def test_an_unknown_tool_field_is_refused(self):
        self.make(definition={**DEFINITION, "tools": {**DEFINITION["tools"], "extra": []}})
        self.assertEqual(self.only_refusal()["reason"], "'tools' has the unknown field 'extra'.")


class GetTest(Case):
    def test_the_loaded_class_is_returned(self):
        self.make()
        self.assertEqual(classes.get(self.root, "business-planner").id, "business-planner")

    def test_a_class_that_is_not_there_is_not_found(self):
        with self.assertRaises(DomainError) as caught:
            classes.get(self.root, "unknown")
        self.assertEqual(caught.exception.code, "not_found")

    def test_a_broken_class_is_not_found(self):
        self.make(instructions=None)
        with self.assertRaises(DomainError) as caught:
            classes.get(self.root, "business-planner")
        self.assertEqual(caught.exception.code, "not_found")


class RevisionTest(Case):
    def test_a_changed_file_changes_the_revision(self):
        folder = self.make()
        first = self.revision()
        (folder / "message-hook.md").write_text("Update the summary first.\n", encoding="utf-8")
        self.assertNotEqual(first, self.revision())

    def test_a_changed_skill_file_changes_the_revision(self):
        folder = self.make()
        (folder / "skills").mkdir()
        (folder / "skills" / "planning.md").write_text("One\n", encoding="utf-8")
        first = self.revision()
        (folder / "skills" / "planning.md").write_text("Two\n", encoding="utf-8")
        self.assertNotEqual(first, self.revision())

    def test_a_renamed_file_changes_the_revision(self):
        folder = self.make()
        (folder / "skills").mkdir()
        (folder / "skills" / "one.md").write_text("Same\n", encoding="utf-8")
        first = self.revision()
        (folder / "skills" / "one.md").rename(folder / "skills" / "two.md")
        self.assertNotEqual(first, self.revision())

    def test_a_new_time_alone_keeps_the_revision(self):
        folder = self.make()
        first = self.revision()
        os.utime(folder / "instructions.md", (0, 0))
        self.assertEqual(first, self.revision())


class InstallTest(Case):
    def test_each_class_folder_is_copied(self):
        self.make(self.checkout)
        self.make(self.checkout, name="researcher")
        self.assertEqual(classes.install(self.checkout, self.root), ["business-planner", "researcher"])
        self.assertTrue((self.loaded / "business-planner" / "instructions.md").is_file())
        self.assertTrue((self.loaded / "researcher" / "message-hook.md").is_file())
        self.assertEqual(sorted(class_def.id for class_def in classes.load(self.root)[0]),
                         ["business-planner", "researcher"])

    def test_a_class_is_replaced_whole(self):
        self.make(self.checkout, instructions="# Second\n")
        stale = self.loaded / "business-planner"
        stale.mkdir()
        (stale / "gone.md").write_text("old\n", encoding="utf-8")
        (stale / "class.yaml").write_text("id: old\n", encoding="utf-8")
        classes.install(self.checkout, self.root)
        self.assertFalse((stale / "gone.md").exists())
        self.assertEqual((stale / "instructions.md").read_text(encoding="utf-8"), "# Second\n")
        self.assertEqual((stale / "class.yaml").read_text(encoding="utf-8"),
                         (self.checkout / "business-planner" / "class.yaml").read_text(encoding="utf-8"))

    def test_other_folders_are_left_alone(self):
        other = self.loaded / "other"
        other.mkdir()
        (other / "keep.md").write_text("keep\n", encoding="utf-8")
        self.make(self.checkout)
        classes.install(self.checkout, self.root)
        self.assertEqual((other / "keep.md").read_text(encoding="utf-8"), "keep\n")

    def test_what_is_not_a_class_folder_is_left_out(self):
        self.make(self.checkout)
        (self.checkout / "README.md").write_text("# Classes\n", encoding="utf-8")
        (self.checkout / ".git").mkdir()
        (self.checkout / "notes").mkdir()
        self.assertEqual(classes.install(self.checkout, self.root), ["business-planner"])
        self.assertEqual(sorted(path.name for path in self.loaded.iterdir()), ["business-planner"])

    def test_loaded_classes_is_created(self):
        self.make(self.checkout)
        fresh = self.root / "fresh"
        self.assertEqual(classes.install(self.checkout, fresh), ["business-planner"])
        self.assertTrue((fresh / "loaded-classes" / "business-planner" / "class.yaml").is_file())

    def test_a_broken_class_is_copied_for_the_loader_to_refuse(self):
        self.make(self.checkout, definition={**DEFINITION, "tools": {**DEFINITION["tools"], "web": "read"}})
        self.assertEqual(classes.install(self.checkout, self.root), ["business-planner"])
        found, refused = classes.load(self.root)
        self.assertEqual(found, [])
        self.assertEqual([item["folder"] for item in refused], ["business-planner"])

    def test_a_checkout_that_is_not_a_folder_is_refused(self):
        with self.assertRaises(DomainError) as caught:
            classes.install(self.root / "nowhere", self.root)
        self.assertEqual(caught.exception.code, "not_found")


class CommandLineTest(Case):
    def run_main(self, arguments):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = classes.main(arguments)
        return code, out.getvalue(), err.getvalue()

    def test_install_into_an_installation(self):
        self.make(self.checkout)
        instance = self.root / "instance"
        instance.mkdir()
        code, out, err = self.run_main(["install", str(self.checkout), "--instance-root", str(instance)])
        self.assertEqual(code, 0)
        self.assertEqual(out.split(), ["business-planner"])
        self.assertEqual(err, "")
        self.assertTrue((instance / "operations" / "expert-agents" / "loaded-classes" / "business-planner"
                         / "class.yaml").is_file())

    def test_a_refused_class_is_reported(self):
        self.make(self.checkout, instructions=None)
        instance = self.root / "instance"
        instance.mkdir()
        code, out, err = self.run_main(["install", str(self.checkout), "--instance-root", str(instance)])
        self.assertEqual(code, 1)
        self.assertEqual(out.split(), ["business-planner"])
        self.assertIn("instructions.md is missing", err)

    def test_a_checkout_that_is_not_a_folder_is_reported(self):
        instance = self.root / "instance"
        instance.mkdir()
        code, out, err = self.run_main(["install", str(self.root / "nowhere"), "--instance-root", str(instance)])
        self.assertEqual(code, 2)
        self.assertIn("is not a folder", err)

    def test_an_instance_root_that_is_not_a_folder_is_reported(self):
        self.make(self.checkout)
        code, out, err = self.run_main(["install", str(self.checkout), "--instance-root", str(self.root / "nowhere")])
        self.assertEqual(code, 2)
        self.assertIn("is not a folder", err)
        self.assertFalse((self.root / "nowhere").exists())

    def test_a_checkout_without_a_class_folder_is_reported(self):
        (self.checkout / "README.md").write_text("# Classes\n", encoding="utf-8")
        instance = self.root / "instance"
        instance.mkdir()
        code, out, err = self.run_main(["install", str(self.checkout), "--instance-root", str(instance)])
        self.assertEqual(code, 1)
        self.assertIn("No class folder was found", err)


if __name__ == "__main__":
    unittest.main()