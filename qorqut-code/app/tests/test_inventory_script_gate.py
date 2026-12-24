"""The project inventory shows a Global routine only to a caller who holds manage_global_routines."""
import json
import sqlite3
import unittest
from types import SimpleNamespace as NS

from qorqut_operations.contracts import DomainError

from qorqut.domains.projects.inventory import Inventory


class Application:
    def __init__(self):
        self.registry = NS(get=lambda name: NS())

    def authorize(self, *args, **kwargs):
        return None


class ScriptGate(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("CREATE TABLE routines (namespace TEXT, project_id TEXT, id TEXT, name TEXT, scope TEXT, target TEXT, "
                                "job_kind TEXT, arguments_json TEXT, timeout_seconds INT, metadata_json TEXT, created_at TEXT)")
        self.connection.execute("CREATE TABLE schedules (id TEXT, revision INT, status TEXT, paused_reason TEXT, when_json TEXT, "
                                "next_at TEXT, updated_at TEXT)")
        for identity, project in (("global-one", None), ("project-one", "p1")):
            self.connection.execute("INSERT INTO routines VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                    ("global" if project is None else project, project, identity, "R", "global" if project is None else "project",
                                     "root", "secret.program", '{"key":"value"}', 60, "{}", "2026-11-01T00:00:00Z"))
            self.connection.execute("INSERT INTO schedules VALUES (?,1,'active',NULL,?,NULL,'2026-11-01T00:00:00Z')",
                                    (identity, json.dumps({"kind": "cron", "cron": "0 3 * * *", "timezone": "UTC"})))
        self.inventory = Inventory(Application(), NS(contributions=()))
        self.uow = NS(connection=self.connection)

    def read(self, identity, capabilities, scope=None):
        ctx = NS(project_id=None, global_capabilities=frozenset(capabilities))
        return self.inventory._script(ctx, identity, {"scope": "global"} if scope is None else {}, self.uow)

    def test_a_caller_without_the_capability_cannot_read_a_global_routine(self):
        with self.assertRaises(DomainError) as refused:
            self.read("global-one", {"read_global_context"})
        self.assertEqual(refused.exception.code, "forbidden")

    def test_the_owner_with_the_capability_reads_it_and_a_project_routine_needs_none(self):
        self.assertEqual(self.read("global-one", {"manage_global_routines"})["program"], "secret.program")
        self.assertEqual(self.read("project-one", {"read_global_context"}, scope="p1")["program"], "secret.program")


if __name__ == "__main__":
    unittest.main()
