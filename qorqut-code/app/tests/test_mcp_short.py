"""Ordubashy's tool forms leave out what its standing instructions state once, and nothing else.

Run on a seeded instance with every shipped extension, so the forms are the real ones. It is made from an export of this
checkout's last commit; without a Git checkout the tests are skipped."""
import copy
import logging
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import InvocationOptions, Principal, new_id

from qorqut.transport import mcp, mcp_presentation, mcp_short

from test_extension_runtime import REPOSITORY, _commit, remove_tree

EXTENSIONS = REPOSITORY / "qorqut-code" / "extensions"
SECTION = "## Shared Field Rules"


def rebuilt(description, schema, instructions):
    """The whole form again, as a reader of the short one and the guide gets it."""
    for mark, paragraph in mcp_short.PARAGRAPHS:
        description = description.replace(mark, instructions.description(paragraph).strip())
    no_rule = instructions.description(mcp_short.NO_RULE)

    def whole(name, value):
        if name in (*mcp_short.ID_FIELDS, *mcp_short.FIELD_TEXTS) and value.get("description") == no_rule:
            return {key: item for key, item in value.items() if key != "description"}
        if name in mcp_short.ID_FIELDS and value == {"type": "string"}:
            return mcp_short.ID_RULE
        if name in mcp_short.FIELD_TEXTS and "description" not in value:
            return {**value, "description": instructions.description(mcp_short.FIELD_TEXTS[name])}
        return value

    result, fields = dict(schema), schema.get("properties", {})
    if "properties" in schema:
        result["properties"] = {name: whole(name, value) for name, value in fields.items()}
    for keyword in ("oneOf", "anyOf", "allOf"):
        if keyword in schema:
            result[keyword] = [branch if "properties" not in branch else {**branch, "properties": {
                name: whole(name, value) if name in mcp_short.BRANCH_FIELDS and value == fields.get(name) else value
                for name, value in branch["properties"].items()}} for branch in schema[keyword]]
    return description, result


class SeededInstanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        commit = _commit()
        if commit is None:
            raise unittest.SkipTest("needs a Git checkout of the repository")
        # The start loads the export's copy of each extension, so this checkout's folders and modules are out of the way.
        path, own = list(sys.path), [code for code in EXTENSIONS.glob("*/code")]
        packages = {child.name for code in own for child in code.iterdir() if child.is_dir()}
        modules = {name: module for name, module in sys.modules.items() if name.split(".")[0] in packages}

        def restore():
            sys.path[:] = path
            for name in [name for name in sys.modules if name.split(".")[0] in packages]:
                del sys.modules[name]
            sys.modules.update(modules)
        cls.addClassCleanup(restore)
        sys.path[:] = [entry for entry in path if Path(entry).resolve() not in {code.resolve() for code in own}]
        for name in modules:
            del sys.modules[name]
        root = Path(tempfile.mkdtemp()).resolve()
        cls.addClassCleanup(remove_tree, root)
        logging.disable(logging.WARNING)
        cls.addClassCleanup(logging.disable, logging.NOTSET)

        from instance_template import seeded_instance
        from qorqut.service.runtime import build_runtime
        paths, cls.created = seeded_instance(root / "instance", root / "export", repository=REPOSITORY, commit=commit)
        cls.runtime = build_runtime(root / "export", paths=paths, make_tables=True)
        cls.addClassCleanup(cls.runtime.database.close)
        with cls.runtime.database.read() as uow:
            agents = dict(uow.connection.execute("SELECT name, agent_id FROM agent_profiles"))
        cls.ordubashy, cls.other = agents["ordubashy"], agents["learning-applier"]
        view = cls.runtime.resolver.require_agentic_view()
        with view.read_snapshot():
            cls.instructions = view.tool_instructions()

    def full_forms(self):
        """Every tool form any caller can be given: each operation and alias, with and without what a waiting call adds."""
        registry = self.runtime.registry
        for descriptor in registry.installed():
            for name in (descriptor.name, *descriptor.aliases):
                for asks_owner in ((False, True) if descriptor.supports_signoff else (False,)):
                    for shows_cards in (False, True):
                        yield name, (
                            self.instructions.description((descriptor.description or name.replace("_", " "))
                                                          + mcp_presentation.description(descriptor.name)),
                            self.instructions.metadata(mcp.tool_schema(
                                registry, name, asks_owner=asks_owner, shows_cards=shows_cards)))

    def test_every_operation_is_rebuilt_exactly_from_the_short_form_and_the_guide(self):
        guide = mcp_short.guide(self.instructions)
        for part in (*mcp_short.ID_FIELDS, mcp_short.ID_RULE["anyOf"][1]["pattern"],
                     *mcp_short.FIELD_TEXTS, *mcp_short.FIELD_TEXTS.values(),
                     *(mark for mark, _ in mcp_short.PARAGRAPHS),
                     *(paragraph.strip() for _, paragraph in mcp_short.PARAGRAPHS)):
            self.assertIn(part, guide)
        count = shortened = 0
        for name, (description, schema) in self.full_forms():
            short = mcp_short.shortened(description, schema, self.instructions)
            self.assertEqual(rebuilt(*short, self.instructions), (description, schema), name)
            count, shortened = count + 1, shortened + (short != (description, schema))
        self.assertGreater(count, 500)
        self.assertGreater(shortened, count // 2)

    def test_a_named_field_that_never_had_the_rule_is_marked(self):
        # No tool has a listed id as a plain string today; one that does must not look like a shortened one.
        properties = {"project_id": {"type": "string"}, "table_id": dict(mcp_short.ID_RULE), "summary": {"type": "string"}}
        short = mcp_short.shortened("", {"type": "object", "properties": properties}, self.instructions)[1]
        marked = {"type": "string", "description": "no shared rule"}
        self.assertEqual(short["properties"],
                         {"project_id": marked, "table_id": {"type": "string"}, "summary": marked})
        self.assertIn('"no shared rule"', mcp_short.guide(self.instructions))

    def test_an_edited_installed_text_is_dropped_from_the_form_and_stated_in_the_guide_as_edited(self):
        edited = copy.deepcopy(self.instructions)
        for key in ("mcp-presentation-compact-receipt-index-by-default-platform-defaults",
                    "operations-manage-tasks-in-the-selected-project-or-use"):
            edited.messages[key] = "Edited: " + edited.messages[key]
        description, schema = mcp_short.shortened(
            edited.description(self.runtime.registry.get("tasks_get").description),
            edited.metadata(mcp.tool_schema(self.runtime.registry, "tasks_get")), edited)
        self.assertIn("[Task scope]", description)
        self.assertNotIn("Edited: ", description + str(schema))
        self.assertEqual(mcp_short.guide(edited).count("Edited: "), 2)

    def test_ordubashy_gets_the_short_forms_and_the_section_that_states_them_another_agent_neither(self):
        transport = mcp.MCPTransport(self.runtime, None, None)
        forms, instructions = {}, {}
        for who, agent in (("ordubashy", self.ordubashy), ("other", self.other)):
            forms[who] = {tool.name: tool for tool in transport._discover_tools(NS(principal=Principal(agent, "agent")))}
            instructions[who] = self.runtime.resolver.resolve_agent_config(
                Principal(agent, "agent"), include_preparation=False).data["mandatory_context"]["instructions"]
        self.assertEqual(forms["ordubashy"]["tasks_get"].inputSchema["properties"]["project_id"], {"type": "string"})
        self.assertIn("[Task scope]", forms["ordubashy"]["tasks_get"].description)
        self.assertEqual(forms["other"]["tasks_get"].inputSchema["properties"]["project_id"], mcp_short.ID_RULE)
        self.assertNotIn("[Task scope]", forms["other"]["tasks_get"].description)
        self.assertEqual(instructions["ordubashy"].count(SECTION), 1)
        self.assertIn(mcp_short.guide(self.instructions), instructions["ordubashy"])
        self.assertNotIn(SECTION, instructions["other"])

    def test_a_wrong_id_is_still_refused_with_the_format_in_the_error(self):
        from qorqut.bootstrap.initialize import owner_context
        refused = self.runtime.application.invoke(
            owner_context(self.created["owner_principal_id"]), "tables_get", {"scope": "global", "table_id": "abcdefgh"},
            InvocationOptions(idempotency_key=new_id()))
        self.assertEqual((refused.status, refused.error["code"]), ("error", "validation_error"))
        self.assertIn(mcp_short.ID_RULE["anyOf"][1]["pattern"], str(refused.error["field_errors"]["table_id"]))


if __name__ == "__main__":
    unittest.main()
