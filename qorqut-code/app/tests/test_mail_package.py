"""The email engine as the built-in extension ``mail`` (``qorqut-code/extensions/mail``): its folder passes the checker, it runs
whenever it is installed and loaded (manifest ``runs: always``) with no agent to be on for, its two services keep their old
names and places in the service's order, its inbox source is the package's own, and Google, which uses the engine, needs it.
Nothing is contacted and no engine is started: the services are stand-ins and every value is synthetic."""
import contextlib
from dataclasses import replace
import importlib
import io
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace as NS
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut import extension_connections, extension_contract as contract, extension_registry as registry
from qorqut.agentic.installation import IDENTITY
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import GatedService
from qorqut.extensions import NO_EXTENSIONS
from qorqut_agentic import AgenticLayer
from qorqut_operations.background import ProgramRegistry
from qorqut_operations.contracts import DomainError

from private_thread_runtime import build_runtime
from test_extension_dependency_refusal import FACTORY_FAULT, NEEDS, fixture
from test_extension_registry import Case

REPOSITORY = Path(__file__).resolve().parents[3]
MAIL = REPOSITORY / "qorqut-code" / "extensions" / "mail"
GOOGLE = REPOSITORY / "qorqut-code" / "extensions" / "google"
PACKAGES = ("qorqut_mail", "qorqut_google", "qorqut_pinger", "qorqut_plain")


def forget_packages(case):
    """Put the import path and the imported modules back as they were when the test ends: the folders are temporary."""
    path, modules = list(sys.path), {name: module for name, module in sys.modules.items() if name.split(".")[0] in PACKAGES}

    def restore():
        sys.path[:] = path
        for name in [name for name in sys.modules if name.split(".")[0] in PACKAGES]:
            del sys.modules[name]
        sys.modules.update(modules)
        importlib.invalidate_caches()
    case.addCleanup(restore)
    for name in modules:
        del sys.modules[name]
    # Another test module of the same process may have put this checkout's own folders on the path; the copies under
    # test are what the loader must find, as it refuses a module that does not come from the folder it loads.
    own = {str((folder / "code").resolve()) for folder in (MAIL, GOOGLE)}
    sys.path[:] = [entry for entry in sys.path if not entry or str(Path(entry).resolve()) not in own]
    importlib.invalidate_caches()


class Stand:
    """A service that only counts what it is asked."""

    def __init__(self):
        self.starts = self.stops = 0
        self.alive = False

    def start(self):
        self.starts += 1
        self.alive = True

    def stop(self, timeout=None):
        self.stops += 1
        self.alive = False

    def running(self):
        return self.alive


class FolderTest(Case):
    def setUp(self):
        super().setUp()
        forget_packages(self)

    def test_the_folder_passes_the_checker_with_its_code_loaded(self):
        copy = self.root / "copied" / "mail"
        shutil.copytree(MAIL, copy, ignore=shutil.ignore_patterns("__pycache__"))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = contract.main(["--load", str(copy)])
        lines = [line for line in output.getvalue().splitlines() if line != contract.NAMES_NOT_CHECKED]
        self.assertEqual((status, len(lines)), (0, 1), lines)            # the one summary line: no rule is broken
        self.assertTrue(lines[0].startswith("Contract rules checked:"), lines)
        self.assertEqual(contract.check_folder(copy), [])

    def test_the_manifest_says_what_was_decided(self):
        manifest = contract.load_manifest(MAIL)
        self.assertEqual((manifest.id, manifest.name, manifest.delivery), ("mail", "Email engine", "built-in"))
        self.assertEqual(manifest.platforms, ("linux", "mac", "windows"))
        self.assertEqual(manifest.requires_qorqbot, contract.load_manifest(MAIL.parent / "treg").requires_qorqbot)
        self.assertEqual((manifest.runs, manifest.setup_kind, manifest.setup_fields, manifest.setup_tools),
                         ("always", "none", (), ()))
        self.assertEqual((manifest.agents_allowed, manifest.agents_on_after_setup), ((), ()))
        self.assertEqual(manifest.factory, "qorqut_mail.extension:create")
        for name in ("README.md", "LICENSE", "RELEASE-LICENSES.json", "code/pyproject.toml", "code/qorqut_mail/extension.py"):
            self.assertTrue((MAIL / name).exists(), name)
        self.assertTrue((MAIL / "LICENSES").is_dir())

    def test_google_names_mail_as_the_extension_it_needs(self):
        self.assertEqual(contract.load_manifest(GOOGLE).requires_extensions, ("mail",))

    def test_the_package_declares_no_tool(self):
        self.place_mail()
        found, _, loaded = registry.load_code(self.discover(), NO_EXTENSIONS)
        self.assertEqual([(item.id, item.findings, item.unsupported) for item in found], [("mail", (), None)])
        self.assertEqual(loaded["mail"].entries, ())

    def place_mail(self):
        shutil.copytree(MAIL, self.built_in / "mail", ignore=shutil.ignore_patterns("__pycache__"))


class MailCase(Case):
    """A real store, agentic layer and registry with the real mail folder as a built-in extension, the extension installed on a
    stand-in runtime, and stand-ins for both services."""

    def setUp(self):
        super().setUp()
        forget_packages(self)
        shutil.copytree(MAIL, self.built_in / "mail", ignore=shutil.ignore_patterns("__pycache__"))
        self.instance = self.paths.instance_root
        self.instance.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.engine, self.writer = Stand(), Stand()

    def start(self):
        self.base = build_runtime(self.root)
        self.addCleanup(self.base.database.close)
        layer = AgenticLayer.initialize(self.root / "agentic", self.root / "agentic-state", git_user=IDENTITY,
                                        attribution_source="host_authenticated")
        found, self.selection, loaded = registry.load_code(self.discover(selected=()), NO_EXTENSIONS)
        self.extension = loaded["mail"].extension
        self.extension._engine, self.extension._arrivals = self.engine, self.writer
        self.registry = registry.ExtensionRegistry(found, changes=self.base.database.assembly.change_publisher, code=loaded)
        self.registry.sync(self.base.database, layer)
        runtime = NS(paths=NS(instance_root=self.instance), selection=self.selection, database=self.base.database,
                     application=self.base.application, programs=ProgramRegistry(), resolver=None, native_chat=None,
                     extension_private=lambda ext_id: PrivateFolder(self.instance, ext_id))
        registry.install_code(runtime, self.registry, self.base.application.registry)
        self.selection.bind_readiness(self.registry.contributes)

    def gates(self):
        return [GatedService("mail", declaration, self.registry, schedule=lambda work: work())
                for declaration in self.extension.services()]


class RunsAlwaysTest(MailCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_it_is_ready_at_once_and_runs_with_no_agent_to_be_on_for(self):
        entry = self.registry.get("mail")
        self.assertEqual((entry.status, entry.agents, entry.refused_findings), ("ready", (), ()))
        self.assertEqual(entry.manifest.agents_allowed, ())
        self.assertTrue(self.registry.active("mail"))

    def test_the_card_has_no_agent_to_switch_and_no_set_up(self):
        with self.base.database.read() as uow:
            cards = {item["id"]: item for item in extension_connections.items(self.registry, uow.connection)}
        card = cards["mail"]
        self.assertEqual((card["kind"], card["status"], card["agents"]), ("contract", "ready", []))
        self.assertEqual(card["setup"]["kind"], "none")

    def test_it_cannot_be_switched_on_for_an_agent_and_says_so_in_a_sentence(self):
        agent = self.base.coordinator.principal_id
        with self.base.database.read() as uow:
            self.assertIn(agent, registry._agents(uow.connection))
            with self.assertRaises(DomainError) as caught:
                self.registry.check_switch("mail", agent, True, connection=uow.connection)
        self.assertEqual((caught.exception.code, caught.exception.message),
                         ("forbidden", "The extension 'mail' is on for no agent: it runs by itself."))
        with self.base.database.read() as uow:
            self.registry.check_switch("mail", agent, False, connection=uow.connection)     # off is no refusal

    def test_a_refused_extension_does_not_run(self):
        self.registry.refuse("mail", "Its plugin part cannot be used.")
        self.assertFalse(self.registry.active("mail"))

    def test_an_extension_that_does_not_say_it_runs_always_still_needs_an_agent(self):
        self.assertTrue(self.registry.active("mail"))
        self.registry.found = tuple(replace(item, manifest=replace(item.manifest, runs=None)) for item in self.registry.found)
        self.assertEqual(self.registry.get("mail").status, "ready")
        self.assertFalse(self.registry.active("mail"))

    def test_the_two_services_have_their_old_names_and_places(self):
        engine, arrivals = self.extension.services()
        self.assertEqual((engine.name, engine.service, engine.start_before, engine.stop_before, engine.timeout),
                         ("mail_engine", self.engine, "sandbox", "activity", 15))
        self.assertEqual((arrivals.name, arrivals.service, arrivals.start_before, arrivals.stop_before),
                         ("mail_arrivals", self.writer, "sandbox", "mail_engine"))
        self.assertTrue(engine.running(self.engine) is False and arrivals.running(self.writer) is False)
        self.engine.alive = True
        self.assertTrue(engine.running(self.engine))

    def test_both_services_start_once_with_no_agent_and_a_stop_stops_them(self):
        engine, arrivals = (gate.declaration() for gate in self.gates())
        for declaration in (engine, arrivals):
            declaration.start(declaration.service)
        self.assertEqual((self.engine.starts, self.writer.starts, self.engine.alive, self.writer.alive), (1, 1, True, True))
        for declaration in (arrivals, engine):
            declaration.start(declaration.service)         # a second start of the step changes nothing
        self.assertEqual((self.engine.starts, self.writer.starts), (1, 1))
        for declaration in (arrivals, engine):
            declaration.stop(declaration.name, declaration.service, declaration.timeout)
        self.assertEqual((self.engine.stops, self.writer.stops, self.engine.alive, self.writer.alive), (1, 1, False, False))

    def test_the_new_mail_inbox_source_is_the_packages_own(self):
        handler = self.selection.sources.get("mail_arrivals")
        self.assertIsNotNone(handler)
        self.assertEqual((handler.source, handler.pointer[0]), ("mail_arrivals", "mail"))
        self.assertEqual([item.source for item in self.extension.sources()], ["mail_arrivals"])

    def test_it_takes_no_configuration_and_reads_and_writes_nothing_when_made(self):
        from qorqut_mail.extension import create
        self.assertEqual(create().id, "mail")
        self.assertEqual(create(None).id, "mail")
        self.assertEqual(create().services(), ())          # not installed: no runtime to build the services on
        for bad in ({"x": 1}, "x", [1]):
            with self.assertRaises(Exception) as caught:
                create(bad)
            self.assertEqual(caught.exception.code, "invalid_installation")
        self.assertFalse((self.instance / "private" / "extensions" / "mail").exists())


class NoToolsTest(Case):
    """An extension that runs always may declare no tool: its folder passes the file rules and is refused when it is loaded."""

    def setUp(self):
        super().setUp()
        forget_packages(self)

    def pinger(self, *, runs):
        folder = fixture(self.built_in, "pinger", delivery="built-in")
        self.manifest(folder, lambda data: (data.update(runs="always") if runs else None,
                                            data["agents"].update(allowed=[], on_after_setup=[]) if runs else None))
        return folder

    def test_an_extension_with_a_tool_that_says_it_runs_always_is_refused_at_load(self):
        folder = self.pinger(runs=True)
        self.assertEqual(contract.check_folder(folder), [])
        found, selection, loaded = registry.load_code(self.discover(), NO_EXTENSIONS)
        self.assertEqual((selection.ids, loaded), ((), {}))
        self.assertEqual(found[0].findings, (registry.load_finding("runs_tools", "pinger"),))
        self.assertIn("runs always", found[0].findings[0])

    def test_the_same_extension_without_the_field_loads(self):
        self.pinger(runs=False)
        found, selection, loaded = registry.load_code(self.discover(), NO_EXTENSIONS)
        self.assertEqual((selection.ids, found[0].findings), (("pinger",), ()))
        self.assertEqual([entry.name for entry in loaded["pinger"].entries], ["pinger_ping"])


class GoogleNeedsMailTest(Case):
    def setUp(self):
        super().setUp()
        forget_packages(self)
        shutil.copytree(GOOGLE, self.built_in / "google", ignore=shutil.ignore_patterns("__pycache__"))

    def place_mail(self, addition=""):
        folder = self.built_in / "mail"
        shutil.copytree(MAIL, folder, ignore=shutil.ignore_patterns("__pycache__"))
        code = folder / "code" / "qorqut_mail" / "extension.py"
        code.write_text(code.read_text() + addition)

    def test_google_is_not_supported_where_mail_is_not_installed(self):
        [google] = self.discover()
        self.assertEqual((google.id, google.findings, google.unsupported),
                         ("google", (), "It needs the extension 'mail', which is not installed."))
        self.assertFalse(google.fine)

    def test_google_is_not_supported_where_mail_cannot_run_on_this_computer(self):
        self.place_mail()
        self.manifest(self.built_in / "mail", lambda data: data.update(platforms=["mac"]))
        found = {item.id: item for item in self.discover()}
        self.assertEqual(found["mail"].unsupported, "It runs only on mac, not on linux.")
        self.assertEqual(found["google"].unsupported, "It needs the extension 'mail', which cannot run on this computer.")

    def test_both_are_found_fine_and_loaded_with_mail_first(self):
        self.place_mail()
        found, selection, loaded = registry.load_code(self.discover(), NO_EXTENSIONS)
        self.assertEqual([(item.id, item.findings, item.unsupported) for item in found],
                         [("google", (), None), ("mail", (), None)])
        self.assertEqual((selection.ids, sorted(loaded)), (("google", "mail"), ["google", "mail"]))

    def test_google_is_refused_when_mail_is_refused(self):
        self.place_mail(FACTORY_FAULT)
        found, selection, loaded = registry.load_code(self.discover(), NO_EXTENSIONS)
        by_id = {item.id: item for item in found}
        self.assertEqual(by_id["google"].findings, (NEEDS.format("mail"),))
        self.assertEqual(len(by_id["mail"].findings), 1)
        self.assertIn("could not be loaded", by_id["mail"].findings[0])
        self.assertEqual((selection.ids, loaded), ((), {}))


if __name__ == "__main__":
    unittest.main()
