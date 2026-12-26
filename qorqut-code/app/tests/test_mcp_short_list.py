"""A session whose client cannot load tool forms later (``tool_search`` false in its model entry) is sent the common forms
whole and the rest by name, and nothing else changes.

Run on a seeded instance, so the forms and permissions are the real ones. It is made from an export of this checkout's last
commit; without a Git checkout the tests are skipped."""
import json
import logging
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import anyio

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import Principal, new_id

from qorqut.transport import mcp

from test_extension_runtime import REPOSITORY, _commit, remove_tree

GATED = "the call is refused until you do."


class ShortListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        commit = _commit()
        if commit is None:
            raise unittest.SkipTest("needs a Git checkout of the repository")
        root = Path(tempfile.mkdtemp()).resolve()
        cls.addClassCleanup(remove_tree, root)
        logging.disable(logging.WARNING)
        cls.addClassCleanup(logging.disable, logging.NOTSET)

        from instance_template import seeded_instance
        from qorqut.management.identity import configured_ordubashy
        from qorqut.service.runtime import build_runtime
        paths, _ = seeded_instance(root / "instance", root / "export", repository=REPOSITORY, commit=commit)
        cls.runtime = build_runtime(root / "export", paths=paths, make_tables=True)
        cls.addClassCleanup(cls.runtime.database.close)
        cls.models = Path(paths.instance_root, "config", "session-models.json")
        cls.write_models("wrapped", "plain")
        with cls.runtime.database.transaction() as uow:     # some operations are offered only inside a project
            uow.connection.execute(
                "INSERT INTO projects(id, slug, name, workspace, created_at, updated_at, archived_at) VALUES(?,?,?,?,?,?,NULL)",
                (new_id(), "example", "Example", "example", "2026-01-01T00:00:00.000000Z", "2026-01-01T00:00:00.000000Z"))
        with cls.runtime.database.read() as uow:
            cls.ordubashy = configured_ordubashy(uow)
        sessions = {}
        for model in ("wrapped", "plain"):
            identity = new_id()
            with cls.runtime.database.read() as uow:
                plan = cls.runtime.sessions.compose(
                    uow.connection, cls.ordubashy, {"title": model, "brief": "b", "model": model}, identity)
            with cls.runtime.database.transaction() as uow:
                cls.runtime.sessions.create(uow, plan["principal"], plan["profile"], plan["record"])
            sessions[model] = identity
        cls.wrapped, cls.plain = sessions["wrapped"], sessions["plain"]
        cls.transport = mcp.MCPTransport(cls.runtime, None, None)

    @classmethod
    def write_models(cls, *names):
        """``wrapped`` is the entry that says ``tool_search`` false."""
        cls.models.parent.mkdir(exist_ok=True)
        cls.models.write_text(json.dumps({"default": names[-1], "models": [
            {"name": name, "client": "claude", "model": "some-model", **({"tool_search": False} if name == "wrapped" else {})}
            for name in names]}))

    def actor(self, agent_id):
        return NS(principal=Principal(agent_id, "agent"), registration_id=None, credential_id=None)

    def listed(self, agent_id):
        return {tool.name: tool for tool in self.transport._discover_tools(self.actor(agent_id))}

    def short_list(self):
        short = self.listed(self.wrapped)
        return short, short[mcp.DESCRIBE].description.split("Names: ")[1].split()

    def test_common_and_gated_forms_stay_whole_and_the_rest_are_named_at_the_end_of_describe(self):
        whole, (short, named) = self.listed(self.plain), self.short_list()
        self.assertEqual(named, sorted(named))
        self.assertEqual((set(short) | set(named), set(short) & set(named)), (set(whole), set()))
        self.assertGreater(len(named), 30)
        self.assertEqual(short[mcp.DESCRIBE].description,
                         whole[mcp.DESCRIBE].description + mcp.NAMED_ONLY + " ".join(named))
        for name, tool in short.items():
            if name != mcp.DESCRIBE:
                self.assertEqual(tool, whole[name], name)
        gated = {name for name, tool in whole.items() if GATED in tool.description}
        self.assertTrue(gated)
        self.assertLessEqual(gated, set(short))
        self.assertLessEqual({"session_report", "tables_rows_list", "tables_rows_write", "operations_batch"}, set(short))
        # Two whose listed form has a note on the answer or leaves relay out: operations_describe gives them so too.
        self.assertLessEqual({"tags_list", "tasks_update", "tables_comment"}, set(named))

    def test_a_named_operation_has_its_whole_form_one_step_away_and_still_runs(self):
        whole, (_, named) = self.listed(self.plain), self.short_list()
        context = self.runtime.agent_context(Principal(self.wrapped, "agent"))
        describe = self.runtime.registry.get(mcp.DESCRIBE).read
        with self.runtime.database.read() as uow:
            for name in named:
                got, = describe(context, {"names": [name]}, None, uow)["tools"]
                self.assertTrue(got["available"], name)
                self.assertEqual(got["description"], whole[name].description, name)
                self.assertEqual(got["input_schema"]["properties"], whole[name].inputSchema["properties"], name)
                self.assertEqual(got["input_schema"].get("required"), whole[name].inputSchema.get("required"), name)

        async def call():        # by its own name, as a client that knows the name may still do
            return await self.transport._single_result("tags_list", {}, self.actor(self.wrapped))
        self.assertEqual(anyio.run(call)["status"], "ok")

    def test_every_other_caller_and_every_doubt_get_every_form(self):
        whole = self.listed(self.plain)
        ordubashy = self.listed(self.ordubashy)
        self.assertNotIn("Names: ", ordubashy[mcp.DESCRIBE].description)
        with patch.object(mcp.session_models, "entry_for_row", return_value={"tool_search": False}):
            self.assertEqual(self.listed(self.ordubashy), ordubashy)     # the entry counts for sessions only
        with patch.object(mcp, "CLIENT_DESCRIPTION_LIMIT", 500):         # the client would cut the names
            self.assertEqual(self.listed(self.wrapped), whole)
        inventory = self.transport.caller.inventory
        for missing, change in (("operations_batch", {"effective_mode": "deny"}), (mcp.DESCRIBE, {"available": False})):
            def without(actor):
                return [{**row, **change} if row["canonical_operation"] == missing else row for row in inventory(actor)]
            with self.subTest(missing), patch.object(self.transport.caller, "inventory", without):
                self.assertEqual(set(self.listed(self.wrapped)),
                                 set(whole) - ({missing} if "available" in change else set()))
        self.addCleanup(self.write_models, "wrapped", "plain")
        self.write_models("plain")        # the session's entry is gone
        self.assertEqual(self.listed(self.wrapped), whole)


if __name__ == "__main__":
    unittest.main()
