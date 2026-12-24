"""The offline repair of imported extraction costs, through its command: preview, then apply of the reviewed plan."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut.storage import routine_cost_repair
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.storage.database import Database

import background_fixture

START, END = "2026-10-01T09:00:00Z", "2026-10-01T09:05:00Z"


class RoutineCostRepairTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.path, self.plan = root / "operations.sqlite", root / "plan.json"
        self.project, self.run_id = new_id(), new_id()
        routine = new_id()
        database = background_fixture.build(root).database
        with database.transaction() as uow:
            uow.repository("projects").insert({"id": self.project, "slug": "harbor", "name": "Harbor", "workspace": "harbor"})
            uow.repository("routines", project_id=self.project).insert({
                "namespace": self.project, "id": routine, "project_id": self.project, "name": "Learnings", "scope": "project",
                "target": "root", "schedule": "0 9 * * *", "timezone": "UTC", "status": "active",
                "job_kind": "learnings.extract", "arguments_json": {}, "timeout_seconds": 60, "metadata_json": {}})
            uow.repository("routine_runs", project_id=self.project).insert({
                "id": self.run_id, "namespace": self.project, "routine_id": routine, "project_id": self.project,
                "trigger": "schedule", "state": "succeeded", "started_at": START, "finished_at": END,
                "result_json": {"legacy": True, "stdout_tail": "run extract-1\nfinished"}, "cost_json": {"usd": 0}})
            uow.repository("learning_runs", project_id=self.project).insert({
                "id": "extract-1", "project_id": self.project,
                "result_json": {"usd": 0.25, "start": START, "end": END, "model": "example-model"}})
            uow.repository("maintenance_state").insert({"id": "service", "state": "closed", "message": "closed for a test"})
        database.close()

    def command(self, *arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            routine_cost_repair.main([str(self.path), *arguments])
        return json.loads(output.getvalue())

    def stored(self):
        database = Database(self.path, assembly=host_assembly(ChangeFeed())).open_existing()
        try:
            return background_fixture.rows(database, "SELECT cost_json, result_json, revision FROM routine_runs")
        finally:
            database.close()

    def test_a_previewed_cost_is_repaired_once(self):
        plan = self.command()
        self.assertEqual([change["routine_run_id"] for change in plan["changes"]], [self.run_id])
        self.plan.write_text(json.dumps(plan), encoding="utf-8")
        self.assertEqual(self.command("--apply-plan", str(self.plan)), {"repaired": 1})
        repaired = self.stored()
        self.assertEqual(json.loads(repaired[0]["cost_json"]), {"usd": 0.25, "model": "example-model"})
        self.assertEqual(json.loads(repaired[0]["result_json"])["cost_reconciliation"]["original_cost"], {"usd": 0})
        configuration = self.path.with_name("extensions.json")
        configuration.write_text('{"extensions": []}', encoding="utf-8")
        with mock.patch.object(routine_cost_repair, "select", wraps=routine_cost_repair.select) as select, \
                self.assertRaises(DomainError) as refused:
            self.command("--apply-plan", str(self.plan), "--extensions-config", str(configuration))
        select.assert_called_once_with([])
        self.assertEqual(refused.exception.code, "revision_conflict")
        self.assertEqual(self.stored(), repaired)


if __name__ == "__main__":
    unittest.main()
