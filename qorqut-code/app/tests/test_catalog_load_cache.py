"""The process-wide load caches of one work item: the catalog parse memo in ``qorqut_agentic.catalog``,
the embedded-schema check memo in ``qorqut_agentic.schemas`` and the schema-check gate in
``qorqut_operations.application.registry`` (shared by the background program definitions).

Every fixture is a real authored tree on a temporary directory, written with a unique package id
per test so the process-wide cache entries of two tests never collide; nothing is mocked except
counters. ``QORQUT_DISABLE_LOAD_CACHE=1`` is asserted to give exactly the uncached behaviour.
"""
import os
import shutil
import tempfile
import threading
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest import mock
from uuid import uuid4

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from qorqut_agentic import catalog as catalog_module
from qorqut_agentic import catalog_api
from qorqut_agentic import schemas as schemas_module
from qorqut_agentic.catalog_api import CatalogReader
from qorqut_agentic.catalog import load_catalog
from qorqut_agentic.files import DiskSource, SafeTree
from qorqut_operations.application import registry as registry_module
from qorqut_operations.background.programs import Program

DISABLED = {"QORQUT_DISABLE_LOAD_CACHE": "1"}

TOOL_CODE = "def run(arguments):\n    return {'ok': True}\n"


class LoadCacheCase(unittest.TestCase):
    """A unique authored package per test: a skill and a tool with embedded schemas."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='load cache '))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.tree = SafeTree(self.root)
        # These tests exist to exercise the caches, so a suite-wide QORQUT_DISABLE_LOAD_CACHE=1 (the
        # runner's switch) is overridden for their duration and restored afterwards; the tests that
        # assert the disabled behaviour switch it on inside themselves.
        caching = mock.patch.dict(os.environ, {"QORQUT_DISABLE_LOAD_CACHE": "0"})
        caching.start()
        self.addCleanup(caching.stop)
        # The caches under test are process-wide: every test starts with all three cold, so its
        # counts and hits are its own regardless of what ran before it in this process.
        with catalog_module._CATALOGS_LOCK:
            catalog_module._CATALOGS.clear()
        with schemas_module._CHECKED_EMBEDDED_LOCK:
            schemas_module._CHECKED_EMBEDDED.clear()
        with registry_module._CHECKED_SCHEMAS_LOCK:
            registry_module._CHECKED_SCHEMAS.clear()
        # A unique id per test: two tests never share a cache entry by accident.
        self.package = "demo" + uuid4().hex[:8]
        self.directory = self.root / "roles" / self.package
        self.directory.mkdir(parents=True)
        self.write_manifest()
        (self.directory / "tools").mkdir()
        self.write_tool()
        (self.directory / "code").mkdir()
        (self.directory / "code" / "echo.py").write_text(TOOL_CODE, newline="\n")

    # -- fixture --------------------------------------------------------------
    # Written with exact line breaks: a text-mode write turns each of them into two on Windows, and
    # the layer reads these files' own bytes.
    def write_manifest(self):
        manifest = f"""schema_version: 1
id: {self.package}
name: Demo package
description: Synthetic package used by the load cache test.
entries:
  - id: greeting
    kind: skill
    description: Synthetic greeting skill.
    when_to_use: Use only inside the synthetic fixture.
    path: skills/greeting/SKILL.md
  - id: echo
    kind: tool
    description: Synthetic echo tool.
    when_to_use: Use only inside the synthetic fixture.
    path: tools/echo.yaml
"""
        (self.directory / "agentic.yaml").write_text(manifest, newline="\n")
        skill = self.directory / "skills" / "greeting"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: greeting\ndescription: Synthetic greeting skill.\n---\nSay hello.\n", newline="\n")

    def write_tool(self, body=None):
        if body is None:
            body = """schema_version: 1
runtime: python
code: code/echo.py
input_schema:
  type: object
  additionalProperties: false
output_schema:
  type: object
"""
        (self.directory / "tools" / "echo.yaml").write_text(body, newline="\n")

    def load(self):
        return load_catalog(DiskSource(self.tree))

    def snapshot(self, catalog):
        """The whole parse as plain data, so two loads can be compared exactly."""
        return {
            "revision": catalog.revision,
            "packages": {pid: asdict(p) for pid, p in sorted(catalog.packages.items())},
            "entries": {ref: asdict(e) for ref, e in sorted(catalog.entries.items())},
            "issues": [asdict(i) for i in catalog.issues],
        }

    def parses(self):
        """A counting context for real parses; a cache hit never reaches the parser."""
        return mock.patch.object(catalog_module, "_parse_catalog", wraps=catalog_module._parse_catalog)

    def checks(self):
        return mock.patch.object(Draft202012Validator, "check_schema",
                                 wraps=Draft202012Validator.check_schema)


class CatalogLoadCacheTest(LoadCacheCase):
    def test_repeated_loads_of_unchanged_bytes_parse_once(self):
        with self.parses() as parse:
            first = self.load()
            second = self.load()
        self.assertEqual(parse.call_count, 1)
        self.assertEqual(self.snapshot(first), self.snapshot(second))
        self.assertIsNot(first, second)
        self.assertIsNot(first.entries, second.entries)

    def test_identical_results_with_and_without_the_cache(self):
        with self.parses() as parse:
            cached = self.load()
            self.load()
            with mock.patch.dict(os.environ, DISABLED):
                uncached = self.load()
        self.assertEqual(parse.call_count, 2)  # one parse for the two cached loads, one for the disabled one
        self.assertEqual(self.snapshot(cached), self.snapshot(uncached))

    def test_disabled_loads_parse_every_time(self):
        with self.parses() as parse, mock.patch.dict(os.environ, DISABLED):
            first = self.load()
            second = self.load()
        self.assertEqual(parse.call_count, 2)  # QORQUT_DISABLE_LOAD_CACHE=1 turns the catalog cache off
        self.assertEqual(self.snapshot(first), self.snapshot(second))

    def test_changed_bytes_invalidate_and_restored_bytes_reuse(self):
        original = self.load()
        skill = self.directory / "skills" / "greeting" / "SKILL.md"
        data = skill.read_bytes()
        # The edit keeps size and mtime: only the bytes move, so a digest key must still miss.
        skill.write_bytes(data.replace(b"hello", b"HELLO"))
        before = skill.stat()
        os.utime(skill, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.parses() as parse:
            edited = self.load()
            self.assertEqual(parse.call_count, 1)
        self.assertNotEqual(edited.revision, original.revision)
        self.assertNotEqual(edited.entries[f"{self.package}/greeting"].revision,
                            original.entries[f"{self.package}/greeting"].revision)
        self.assertEqual(edited.entries[f"{self.package}/echo"].revision,
                         original.entries[f"{self.package}/echo"].revision)
        skill.write_bytes(data)  # the original bytes are the original key again, whatever the timestamps now are
        with self.parses() as parse:
            restored = self.load()  # a hit on the original key, not a parse
            self.assertEqual(parse.call_count, 0)
            self.assertEqual(self.snapshot(restored), self.snapshot(self.load()))
        self.assertEqual(self.snapshot(restored), self.snapshot(original))

    def test_mutating_a_returned_catalog_never_leaks_into_the_cache(self):
        first = self.load()  # a miss: the returned catalogue is the parser's own object
        first.entries[f"{self.package}/greeting"].description = "MUTATED"
        first.entries[f"{self.package}/greeting"].definition = {"injected": True}
        first.issues.append(catalog_module.Issue("injected", "leaked"))
        first.entries.pop(f"{self.package}/echo")
        second = self.load()  # a hit: revived from the cache, unaffected by the mutations above
        self.assertEqual(second.entries[f"{self.package}/greeting"].description,
                         "Synthetic greeting skill.")
        self.assertIsNone(second.entries[f"{self.package}/greeting"].definition)
        self.assertEqual(second.issues, [])
        self.assertIn(f"{self.package}/echo", second.entries)
        self.assertEqual(self.snapshot(second), self.snapshot(self.load()))
        # And the mutations of a hit's return value are equally private.
        second.entries.clear()
        third = self.load()
        self.assertIn(f"{self.package}/greeting", third.entries)
        self.assertEqual(self.snapshot(third), self.snapshot(self.load()))

    def test_a_hit_attaches_the_callers_own_source(self):
        self.load()
        source = DiskSource(self.tree)
        revived = load_catalog(source)
        self.assertIs(revived.source, source)
        self.assertEqual(revived.read_text(f"roles/{self.package}/skills/greeting/SKILL.md")
                         .count("Say hello."), 1)
        # The cache remembers the parse detached from every source.
        key = catalog_module._content_key(source)
        with catalog_module._CATALOGS_LOCK:
            self.assertIn(key, catalog_module._CATALOGS)
            remembered = catalog_module._CATALOGS[key]
        self.assertEqual(len(remembered), 4)  # packages, entries, issues, revision — no source
        self.assertEqual(remembered["revision"], revived.revision)

    def test_the_cache_is_bounded_and_content_keyed(self):
        self.load()
        skill = self.directory / "skills" / "greeting" / "SKILL.md"
        data = skill.read_bytes()
        for index in range(catalog_module.CATALOG_CACHE_LIMIT + 3):
            skill.write_bytes(data + f"\nVariation {index}.\n".encode())
            self.load()
        self.assertLessEqual(len(catalog_module._CATALOGS), catalog_module.CATALOG_CACHE_LIMIT)

    def test_concurrent_hits_are_independent(self):
        self.load()
        results = []
        errors = []

        def load_one():
            try:
                results.append(self.snapshot(self.load()))
            except Exception as exc:  # pragma: no cover - surfaced by the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=load_one) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        for other in results[1:]:
            self.assertEqual(results[0], other)


class EmbeddedSchemaCacheTest(LoadCacheCase):
    def test_repeated_embedded_schemas_are_checked_once_per_parse(self):
        with self.checks() as raw:
            self.load()
            self.load()
        # One parse checked the tool's input and output schema; the cached load checked neither.
        self.assertEqual(raw.call_count, 2)

    def test_identical_results_and_only_successes_are_cached(self):
        schema = {"type": "object", "properties": {"a": {"type": "integer"}}, "additionalProperties": False}
        invalid = {"type": "no-such-type"}
        remote = {"$ref": "https://example.com/schema.json"}
        with self.checks() as raw:
            self.assertIsNone(schemas_module.check_embedded_schema(schema))
            self.assertIsNone(schemas_module.check_embedded_schema(dict(schema)))  # equal content, other identity
            self.assertEqual(raw.call_count, 1)
            with mock.patch.dict(os.environ, DISABLED):
                self.assertIsNone(schemas_module.check_embedded_schema(schema))
            self.assertEqual(raw.call_count, 2)  # the disabled call re-checked the schema
            # A failure is never cached: every call re-checks and refuses the same way.
            first = schemas_module.check_embedded_schema(invalid)
            second = schemas_module.check_embedded_schema(invalid)
            self.assertIsInstance(first, str)
            self.assertEqual(first, second)
            self.assertEqual(raw.call_count, 4)
            # A metaschema-valid schema with a remote reference is still refused, every time.
            self.assertEqual(schemas_module.check_embedded_schema(remote),
                             schemas_module.check_embedded_schema(remote))
            self.assertEqual(raw.call_count, 6)

    def test_a_non_plain_json_schema_is_checked_uncached(self):
        class NotPlain:
            pass
        with self.checks() as raw:
            problem = schemas_module.check_embedded_schema({"type": NotPlain()})
            self.assertIsInstance(problem, str)
            problem_again = schemas_module.check_embedded_schema({"type": NotPlain()})
        self.assertIsInstance(problem_again, str)
        self.assertEqual(raw.call_count, 2)  # not keyable, so never cached

    def test_a_tuple_schema_does_not_share_the_list_schemas_entry(self):
        # Both have the same canonical JSON text, but jsonschema refuses the tuple form and accepts the list:
        # a content digest alone must never let the accepted one stand for the refused one.
        accepted = {"type": "object", "required": ["a"]}
        refused = {"type": "object", "required": ("a",)}
        with self.checks() as raw:
            self.assertIsNone(schemas_module.check_embedded_schema(accepted))
            problem = schemas_module.check_embedded_schema(refused)
        self.assertIsInstance(problem, str)
        self.assertIn("is not of type 'array'", problem)
        self.assertEqual(raw.call_count, 2)  # the refused value was checked, not served from the cache


class OperationSchemaCacheTest(LoadCacheCase):
    def test_identical_operation_schemas_are_checked_once_per_process(self):
        schema = {"type": "object", "properties": {"name": {"type": "string"}}, "additionalProperties": False}
        with self.checks() as raw:
            registry_module.check_schema_cached(schema)
            registry_module.check_schema_cached(dict(schema))  # equal content, other identity
            registry_module.check_schema_cached(schema)
        self.assertEqual(raw.call_count, 1)
        with mock.patch.dict(os.environ, DISABLED):
            with self.checks() as raw:
                registry_module.check_schema_cached(schema)
                registry_module.check_schema_cached(schema)
        self.assertEqual(raw.call_count, 2)  # with the cache off every call checks again

    def test_operation_schema_content_change_and_failures_are_not_cached(self):
        valid = {"type": "object", "properties": {"name": {"type": "string"}}}
        changed = {"type": "object", "properties": {"name": {"type": "integer"}}}
        invalid = {"type": "not-a-json-schema-type"}
        with self.checks() as raw:
            registry_module.check_schema_cached(valid)
            registry_module.check_schema_cached(changed)
            self.assertEqual(raw.call_count, 2)
            for _ in range(2):
                with self.assertRaises(SchemaError):
                    registry_module.check_schema_cached(invalid)
            self.assertEqual(raw.call_count, 4)

    def test_an_invalid_schema_is_refused_identically_with_and_without_the_cache(self):
        invalid = {"type": "no-such-type"}
        with self.assertRaises(SchemaError):
            registry_module.check_schema_cached(invalid)
        with mock.patch.dict(os.environ, DISABLED):
            with self.assertRaises(SchemaError):
                registry_module.check_schema_cached(invalid)

    def test_program_definitions_check_their_schema_through_the_cache(self):
        schema = {"type": "object", "properties": {"payload": {"type": "string"}}, "additionalProperties": False}
        run = lambda arguments: {"ok": True}
        with self.checks() as raw:
            Program("demo_program", 1, schema, run)
            Program("demo_program_again", 2, dict(schema), run)  # equal schema, new definition
        self.assertEqual(raw.call_count, 1)
        with mock.patch.dict(os.environ, DISABLED):
            with self.checks() as raw:
                Program("demo_program_third", 1, schema, run)
                Program("demo_program_fourth", 1, schema, run)
        self.assertEqual(raw.call_count, 2)  # with the cache off every definition checks again


class CacheSwitchTest(LoadCacheCase):
    def test_one_switch_gates_all_three_caches(self):
        from qorqut_agentic.util import load_cache_enabled
        self.assertTrue(load_cache_enabled())
        self.assertTrue(registry_module._load_cache_enabled())
        with mock.patch.dict(os.environ, DISABLED):
            self.assertFalse(load_cache_enabled())
            self.assertFalse(registry_module._load_cache_enabled())
        # Only the exact "1" disables; any other value keeps the caches on.
        with mock.patch.dict(os.environ, {"QORQUT_DISABLE_LOAD_CACHE": "0"}):
            self.assertTrue(load_cache_enabled())

    def test_disable_switch_bypasses_catalog_reader_snapshot_cache(self):
        source = DiskSource(self.tree)
        reader = CatalogReader.__new__(CatalogReader)
        catalog = self.load()
        reader._parsed = (os.getpid(), (source.files, source.special, source.legacy_nonempty), catalog)
        with mock.patch.object(catalog_api, "load_catalog") as parse:
            self.assertIs(catalog.packages, reader._load_from(source).packages)
            parse.assert_not_called()
            with mock.patch.dict(os.environ, DISABLED):
                self.assertIs(parse.return_value, reader._load_from(source))


if __name__ == "__main__":
    unittest.main()
