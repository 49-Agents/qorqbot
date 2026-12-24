"""The offline planners must preserve primary failures and report genuinely unavailable sources."""
from contextlib import ExitStack
import json
from importlib import metadata
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from qorqut import source_snapshot
from qorqut.agentic import installed_sources, managed_plan, upgrade
from qorqut.agentic.support import ImportFailure
from qorqut_operations.contracts import DomainError


class PrepareFailureDiagnosticTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.export = Path(temp.name).resolve()

    def write_export(self, *names):
        # Use the actual snapshot format/verifier rather than pretending every manifest is valid.
        components = []
        for name in names:
            (self.export / name).mkdir()
            components.append({"name": name, "destination": name, "commit": "1" * 40, "tree": "2" * 40})
        for component in components:
            component["snapshot_sha256"] = source_snapshot.component_digest(self.export, component, components)
        (self.export / "SOURCE-MANIFEST.json").write_text(json.dumps({"format": 1, "components": components}),
                                                           encoding="utf-8")

    def failure(self, schema, selection, injected=None):
        installed = {"selected_extensions": sorted(selection), "inventory": {"schema_version": schema}}
        module = managed_plan if schema == 2 else upgrade
        # Only the installed binding is synthetic. Both callers go through the public upgrade entry point.
        with ExitStack() as stack:
            for where in (upgrade, managed_plan):
                stack.enter_context(patch.object(where, "read_binding", return_value=(installed, "binding-digest")))
            if injected is not None:
                stack.enter_context(patch.object(module, "prepare_installation", side_effect=injected))
            with self.assertRaises(DomainError) as caught:
                upgrade.prepare_upgrade(None, self.export)
        return caught.exception

    def test_connector_selections_preserve_the_exact_prepare_error_and_its_details(self):
        self.write_export("qorqut-code")
        for schema in (1, 2):
            for selection in (["telegram"], ["whatsapp"], ["fastmail"], ["fastmail", "telegram", "whatsapp"]):
                with self.subTest(schema=schema, selection=selection):
                    original = DomainError("operation_conflict", "Catalog reference did not resolve",
                                           details={"reference": "fixture-reference"}, retryable=True)
                    self.assertIs(self.failure(schema, selection, original), original)

    def test_invalid_export_keeps_the_real_prepare_installation_error(self):
        (self.export / "SOURCE-MANIFEST.json").write_text("not JSON", encoding="utf-8")
        selected = ["content", "telegram", "whatsapp"]
        # No injected error here: prepare_installation and validate_export both run.
        with self.assertRaises(DomainError) as expected:
            upgrade.prepare_installation(self.export, selected, _historical=True)
        for schema in (1, 2):
            with self.subTest(schema=schema):
                error = self.failure(schema, selected)
                self.assertEqual((error.code, error.message, error.details),
                                 (expected.exception.code, expected.exception.message, expected.exception.details))
                self.assertIsInstance(error.__cause__, ValueError)

    def test_mixed_selection_reports_only_proven_missing_export_components(self):
        self.write_export("qorqut-code", "qorqut-agentic", "qorqut-content")
        selected = ["content", "paper", "telegram", "whatsapp"]
        for schema in (1, 2):
            with self.subTest(schema=schema):
                error = self.failure(schema, selected)
                self.assertEqual(error.code, "agentic_installation_invalid")
                self.assertEqual(list(error.details["missing_components"]), ["content-library", "qorqut-paper"])
                self.assertEqual(list(error.details["selected_extensions"]), selected)

    def test_connector_missing_from_export_and_installed_distributions_identifies_its_cause(self):
        self.write_export("qorqut-code", "qorqut-agentic")
        for schema in (1, 2):
            for connector in ("telegram", "whatsapp", "fastmail"):
                with self.subTest(schema=schema, connector=connector):
                    name = "qorqut-" + connector
                    # The host folder really is absent; run the real wheel resolution without reading machine state.
                    with patch.object(installed_sources.metadata, "distribution",
                                      side_effect=metadata.PackageNotFoundError(name)) as lookup:
                        error = self.failure(schema, [connector])
                    lookup.assert_called_once_with(name)
                    self.assertEqual(error.code, "agentic_installation_invalid")
                    self.assertEqual(list(error.details["missing_components"]), [name])
                    self.assertEqual(list(error.details["selected_extensions"]), [connector])
                    self.assertIsInstance(error.__cause__, ImportFailure)
                    self.assertIsInstance(error.__cause__.__cause__, metadata.PackageNotFoundError)
