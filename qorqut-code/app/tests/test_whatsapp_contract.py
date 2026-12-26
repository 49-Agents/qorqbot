"""The WhatsApp folder as Qorqbot loads it: found as a built-in extension and passing the checker, linked by pairing through the
card and Ordubashy's ask on the real registry, the card's refresh, an installation made before the contract carried over and
started with a stand-in helper program, the receiver that the host's gate starts and stops, and the agents' tool list.
Nothing contacts WhatsApp: the helper is a stand-in program (or a fake process) and the connector client a stand-in."""
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time
from types import SimpleNamespace as NS
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut import extension_connections, extension_contract as contract, extension_registry as registry
from qorqut.agentic.installation import IDENTITY
from qorqut.agents.resolver import contract_tools_in_effect
from qorqut.bootstrap import whatsapp_carry_over
from qorqut.extension_contacts import ContactTimes
from qorqut.extension_setup import ExtensionSetups, GatedService
from qorqut.extensions import NO_EXTENSIONS, SetupStart
from qorqut_agentic import AgenticLayer
from qorqut_operations.background import ProgramRegistry
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain

from private_thread_runtime import build_runtime
from test_extension_registry import Case
from test_whatsapp_setup import FakeProcess, wait_until
from whatsapp_runtime import CHAT, FACTORY, FOLDER, REF, SECRET, TEXT, HeldPolicy, Instance, standin_helper

PNG = b"\x89PNG\r\n\x1a\n" + b"made-up code image"
CARD = "/api/root/connections/whatsapp"
ORIGIN = "https://dashboard.example.test:1096"
TOOLS = ("whatsapp_read", "whatsapp_media", "whatsapp_send", "whatsapp_send_file")


def folder_first(case, code):
    """What a runtime prepared now looks like to a start: no WhatsApp wheel stands in for the folder's code, so ``code`` is
    where ``qorqut_whatsapp`` comes from. (The interpreter a test runs in may still hold a wheel of an older release, which a
    start puts before a folder's code; ``code`` is put first here, and the path and the modules are put back after.)"""
    path, modules = list(sys.path), {name: module for name, module in sys.modules.items()
                                     if name.split(".")[0] == "qorqut_whatsapp"}
    for name in modules:
        del sys.modules[name]
    sys.path[:] = [str(code), *(entry for entry in sys.path if entry != str(FOLDER / "code"))]

    def restore():
        sys.path[:] = path
        for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_whatsapp"]:
            del sys.modules[name]
        sys.modules.update(modules)
    case.addCleanup(restore)
    importlib.invalidate_caches()


class Folder(Case):
    def test_the_folder_passes_the_checker_with_its_code_loaded(self):
        copy = self.root / "copied" / "whatsapp"
        shutil.copytree(FOLDER, copy, ignore=shutil.ignore_patterns("__pycache__", "native"))
        folder_first(self, copy / "code")
        # The check loads the code in a process of its own, which puts the folder's own code after the installed packages. An
        # older release's WhatsApp wheel in this interpreter would win there, so the package is also reachable by a folder
        # that is not a code/ folder, which resolves to the same files.
        shadow = self.root / "shadow"
        shadow.mkdir()
        try:
            (shadow / "qorqut_whatsapp").symlink_to(copy / "code" / "qorqut_whatsapp", target_is_directory=True)
        except OSError:
            self.skipTest("this system makes no symbolic link here")
        sys.path.insert(0, str(shadow))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = contract.main(["--load", str(copy)])
        lines = [line for line in output.getvalue().splitlines() if line != contract.NAMES_NOT_CHECKED]
        self.assertEqual((status, len(lines)), (0, 1), lines)
        self.assertEqual(contract.check_folder(copy), [])

    def test_the_manifest_says_what_the_handoff_decided(self):
        manifest = contract.load_manifest(FOLDER)
        self.assertEqual((manifest.id, manifest.delivery, manifest.platforms), ("whatsapp", "built-in", ("linux", "mac")))
        self.assertEqual(manifest.requires_qorqbot, contract.load_manifest(FOLDER.parent / "treg").requires_qorqbot)
        self.assertEqual(manifest.factory, "qorqut_whatsapp.extension:create")
        self.assertEqual((manifest.setup_kind, manifest.setup_sign_in, manifest.setup_fields), ("pairing", False, ()))
        self.assertEqual((manifest.agents_allowed, manifest.agents_on_after_setup), (("ordubashy",), ("ordubashy",)))
        self.assertTrue((FOLDER / "plugin" / manifest.setup_guide).is_file())
        for name in ("README.md", "LICENSE", "LICENSE-SCOPE.md", "SOURCE-AVAILABILITY.md", "LICENSES/GPL-3.0.txt",
                     "code/pyproject.toml", "plugin/skills/whatsapp/SKILL.md", "native/main.go", "tools/build.py"):
            self.assertTrue((FOLDER / name).is_file(), name)
        for name in ("extension.py", "setup.py", "reader.py", "operations.py", "binding.py", "index.json"):
            self.assertTrue((FOLDER / "code" / "qorqut_whatsapp" / name).is_file(), name)
        self.assertFalse((FOLDER / "qorqut_whatsapp").exists())
        self.assertFalse((FOLDER / "pyproject.toml").exists())
        self.assertFalse((FOLDER / "code" / "qorqut_whatsapp" / "routes.py").exists())

    def test_the_plugin_skill_covers_both_tools(self):
        text = (FOLDER / "plugin" / "skills" / "whatsapp" / "SKILL.md").read_text()
        front = text.split("---")[1]
        self.assertIn("name: qorqut-plugin-whatsapp", front)
        self.assertIn("description:", front)
        read_for = next(line for line in front.splitlines() if line.startswith("read_for:"))
        self.assertIn("`whatsapp_*`", read_for)
        self.assertLessEqual(len(read_for), 160)

    def test_the_setup_guide_tells_ordubashy_to_use_extensions_setup_and_never_to_ask_for_the_code(self):
        text = (FOLDER / "plugin" / "instructions" / "setup.md").read_text()
        for phrase in ("extensions_setup", "Link a phone", "Linked devices", "Never ask for the code"):
            self.assertIn(phrase, text)
        self.assertNotIn("whatsapp_setup", text)


class Declaration(Case):
    def setUp(self):
        super().setUp()
        folder_first(self, FOLDER / "code")

    def test_the_factory_reads_nothing_and_the_declaration_gives_the_three_tools_and_only_the_owner_privacy_route(self):
        from qorqut.extensions import Extension
        from qorqut_whatsapp.extension import create
        with mock.patch("builtins.open", side_effect=AssertionError("a file was opened")), \
                mock.patch("sqlite3.connect", side_effect=AssertionError("a store was opened")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("a process was started")), \
                mock.patch("socket.socket", side_effect=AssertionError("a socket was made")):
            extension = create()
            names = {entry.name for item in extension.catalog() for entry in item.entries}
            self.assertEqual(names, set(TOOLS))
            self.assertEqual(extension.native_connections(), ())
            # The owner's chat privacy page is a route of its own, never a tool: no catalog entry and no policy rule.
            self.assertEqual([(route.method, route.path) for route in extension.owner_routes()],
                             [("POST", ("root", "extensions", "whatsapp", "privacy"))])
            self.assertEqual(extension.services(), ())
            self.assertIsNone(extension.setup_handler())
            self.assertEqual(set(extension.policy_rules()), set(TOOLS))
            self.assertEqual(extension.global_discovery_operations(), ("whatsapp_send", "whatsapp_send_file"))
            self.assertEqual(set(extension.private_signoffs()), {"whatsapp_send", "whatsapp_send_file"})
            self.assertEqual(extension.assets().scripts, ("whatsapp.js",))
        self.assertIsInstance(extension, Extension)
        with self.assertRaises(DomainError):
            create({"anything": 1})

    def test_there_is_no_setup_tool_and_no_tool_of_the_old_connector(self):
        import qorqut_whatsapp.setup as setup_module
        self.assertFalse(hasattr(setup_module, "SetupTool"))
        self.assertFalse(hasattr(setup_module, "TOOL"))
        self.assertFalse(hasattr(setup_module, "policy"))
        import qorqut_whatsapp.binding as binding
        self.assertFalse(hasattr(binding, "TOOLS"))
        with self.assertRaises(ImportError):
            importlib.import_module("qorqut_whatsapp.routes")
        extension_module = importlib.import_module("qorqut_whatsapp.extension")
        self.assertEqual({name for name in dir(extension_module) if name.startswith("whatsapp_")}, set())


class Host:
    """What finishing a set-up needs from the installation, in place of the real grant and session restart."""

    def __init__(self, coordinator):
        self.coordinator_id, self.workers, self.grants, self.restarts = coordinator, 0, [], []

    def coordinator(self):
        return self.coordinator_id

    def register_worker(self):
        self.workers += 1

    def grant(self, agent_id):
        self.grants.append(agent_id)
        return True

    def send_ready(self, agent_id):
        return True

    def restart(self, agent_id, text, key):
        self.restarts.append((agent_id, key))


class WhatsAppCase(Case):
    """A real store, agentic layer and registry with the real WhatsApp folder as a built-in extension. ``start`` is one start
    of the installation. The stand-in processes are fake until a test asks for the stand-in helper program."""

    def setUp(self):
        super().setUp()
        shutil.copytree(FOLDER, self.built_in / "whatsapp", ignore=shutil.ignore_patterns("__pycache__", "native", "tools"))
        folder_first(self, self.built_in / "whatsapp" / "code")
        # The release's preparation puts the compiled helper into the folder's code; the stand-in program takes its place.
        helper = self.built_in / "whatsapp" / "code" / "qorqut_whatsapp" / "bin" / "whatsapp-personal"
        helper.parent.mkdir()
        helper.write_bytes(standin_helper())
        helper.chmod(0o755)
        self.bundled = helper
        self.instance = self.paths.instance_root
        self.files = Instance(self, self.instance)
        self.processes = []
        self.log = self.root / "standin.log"
        patch = mock.patch.dict(os.environ, {"WA_STANDIN_LOG": str(self.log)})
        patch.start()
        self.addCleanup(patch.stop)
        self.real_processes = False

    def selected_ids(self):
        path = self.instance / "config/extensions.json"
        if not path.is_file():
            return ()
        entries = json.loads(path.read_text())["extensions"]
        return tuple(sorted({"whatsapp" for item in entries if item.get("factory") == FACTORY}))

    def popen(self, args, **options):
        process = FakeProcess(args)
        process.options = options
        self.processes.append(process)
        return process

    def start(self, *, signoffs=False, before=None):
        try:
            from starlette.applications import Starlette
            from starlette.routing import Route
            from starlette.testclient import TestClient
        except ImportError:
            self.skipTest("Starlette is not installed")
        from qorqut.transport.http import HTTPAPI
        self.base = base = build_runtime(self.root)
        self.addCleanup(base.database.close)
        if before is not None:
            before(base)
        layer = AgenticLayer.initialize(self.root / "agentic", self.root / "agentic-state", git_user=IDENTITY,
                                        attribution_source="host_authenticated")
        found = self.discover(selected=self.selected_ids())
        self.assertEqual([(item.id, item.delivery, item.findings) for item in found], [("whatsapp", "built-in", ())])
        found, selection, loaded = registry.load_code(found, NO_EXTENSIONS)
        self.extension = loaded["whatsapp"].extension
        self.found = registry.ExtensionRegistry(found, changes=base.database.assembly.change_publisher, code=loaded)
        self.found.sync(base.database, layer)
        self.programs = ProgramRegistry()
        runtime = NS(paths=NS(instance_root=self.instance), application=base.application, programs=self.programs,
                     database=base.database, native_chat=None, contact_times=ContactTimes(self.found))
        registry.install_code(runtime, self.found, base.application.registry)
        self.assertIn("whatsapp", self.found.code)
        self.host = Host(base.coordinator.principal_id)
        self.extension.setup.host = self.host
        if not self.real_processes:
            self.extension.setup.popen = self.extension.receiver.popen = self.popen
            self.extension.setup.client_factory = lambda config: NS(account=lambda: {"account_ref": REF, "connected": True})
        self.extension.setup.RETRY_SECONDS, self.extension.setup.ACCOUNT_SECONDS = 0.01, 5.0
        self.addCleanup(self.extension.setup.stop, 2)
        self.setups = ExtensionSetups(self.found, self.found.setup_handler)
        self.setups.kept_new()                  # what the runtime does after it recorded the extensions at start
        if signoffs:
            base.ordubashi = {base.coordinator.principal_id}
            base.other = base.worker
            base.application.policy = HeldPolicy(base)
        self.context = base.owner
        api_runtime = NS(database=base.database, application=base.application, registry=base.application.registry,
                         require_authority=lambda: None, selection=selection, extension_registry=self.found,
                         extension_setups=self.setups, policy=NS(context_for=lambda *args, **options: self.context))
        owner = base.owner.principal_id
        authentication = NS(installation_owner=lambda: (NS(id=owner, display_name="Owner"),))
        origins = NS(validate=lambda request, mutation=False: None, request_origin=lambda request: ORIGIN)
        self.api = HTTPAPI(api_runtime, authentication, origins)

        async def handler(request):
            return await self.api(request)
        self.web = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])]))
        self.addCleanup(self.web.close)
        self.runtime = runtime

    # -- the card and the files -----------------------------------------------------------------------------------------
    def card(self, body, **headers):
        return self.web.post(CARD, content=json.dumps(body), headers={"Content-Type": "application/json", **headers})

    def status(self):
        return self.found.get("whatsapp").status

    def entry(self):
        return self.web.get(CARD).json()["data"]

    def folder(self):
        return self.instance / "private" / "extensions" / "whatsapp"

    def data(self):
        return self.folder() / "data"

    def show_code(self, png=PNG):
        (self.data()).mkdir(parents=True, exist_ok=True, mode=0o700)
        (self.data() / "pair.png").write_bytes(png)

    def scan(self):
        """The owner scans the code: the phone is linked and the helper's pairing run ends well."""
        self.files.session(self.data())
        self.pairing().exit(0)

    def pairing(self):
        return [process for process in self.processes if "--pair-only" in process.args][-1]

    def finished(self):
        wait_until(lambda: not (self.folder() / "linking.json").exists(), 30.0)

    def listed(self, agent, role="ordubashy", tool="whatsapp_read"):
        profile = NS(agent_id=agent, data={"role": {"id": role}})
        with self.base.database.read() as uow:
            return contract_tools_in_effect(self.found, profile, connection=uow.connection)(tool)


class FreshTest(WhatsAppCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_the_folder_is_found_as_built_in_and_is_not_set_up_and_nothing_was_read_or_started(self):
        entry = self.found.get("whatsapp")
        self.assertEqual((entry.delivery, entry.status, entry.name, entry.refused_findings), ("built-in", "not_set_up", "WhatsApp", ()))
        self.assertEqual({self.found.extension_of(name) for name in TOOLS}, {"whatsapp"})
        self.assertEqual(self.found.loaded, frozenset({"whatsapp"}))
        self.assertFalse((self.instance / "private").exists())
        self.assertEqual(self.processes, [])
        for name in TOOLS:
            self.assertFalse(self.listed(self.base.coordinator.principal_id, tool=name))      # tools reach no agent before it is ready

    def test_the_card_is_drawn_from_the_manifest_as_a_pairing(self):
        with self.base.database.read() as uow:
            [card] = extension_connections.items(self.found, uow.connection)
        self.assertEqual((card["id"], card["kind"], card["status"]), ("whatsapp", "contract", "not_set_up"))
        self.assertEqual(card["setup"], {"kind": "pairing", "fields": [], "guide_intro": (
            "Ask Ordubashy to link WhatsApp, or press Link a phone here. Then scan the code with WhatsApp on your phone: "
            "Settings, Linked devices, Link a device.")})
        self.assertTrue(card["can_set_up"])
        self.assertEqual([agent["role"] for agent in card["agents"]], ["ordubashy"])

    def test_the_owner_links_a_phone_from_the_card_and_sees_the_code(self):
        started = self.card({"action": "start"}).json()["data"]
        self.assertEqual((started["status"], started["note"]), ("setting_up", "Scan the code with your phone: in WhatsApp, open "
                         "Settings, then Linked devices, then Link a device."))
        self.assertEqual(self.web.get(CARD + "/image").status_code, 404)           # no code yet
        self.show_code()
        image = self.web.get(CARD + "/image")
        self.assertEqual((image.status_code, image.content, image.headers["content-type"], image.headers["cache-control"]),
                         (200, PNG, "image/png", "no-store"))
        self.assertEqual(self.status(), "setting_up")
        self.assertEqual(self.binding_agent(), self.base.coordinator.principal_id)
        # The one pairing child is a child of the set-up, started as the helper is: its own session, no managed sending.
        [pairing] = self.processes
        self.assertIn("--pair-only", pairing.args)
        self.assertNotIn("--managed-send-socket", pairing.args)

    def binding_agent(self):
        return json.loads((self.folder() / "binding.json").read_text())["agent_id"]

    def test_refresh_stores_the_end_of_the_pairing_as_it_happens(self):
        self.card({"action": "start"})
        self.show_code()
        self.assertEqual(self.card({"action": "refresh"}).json()["data"]["status"], "setting_up")
        self.scan()
        self.finished()
        answer = self.card({"action": "refresh"}).json()["data"]
        self.assertEqual((answer["status"], answer["note"]), ("ready", "WhatsApp is linked. Ordubashy can read your chats, and a "
                                                              "message is sent only after you approve it."))
        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.web.get(CARD + "/image").status_code, 404)          # no code once it is linked
        ordubashy = self.base.coordinator.principal_id
        for name in TOOLS:
            self.assertTrue(self.listed(ordubashy, tool=name), name)
            self.assertFalse(self.listed(self.base.worker.principal_id, "session", name), name)
        self.assertEqual(self.card({"action": "refresh"}).json()["data"]["status"], "ready")

    def test_an_expired_pairing_goes_back_to_not_set_up_with_no_image_and_is_not_reconnected(self):
        self.card({"action": "start"})
        self.show_code()
        (self.data() / "pair.log").write_bytes(b"pairing ended (timeout); restart the operator pairing command\n")
        self.pairing().exit(1)
        wait_until(lambda: not (self.folder() / "binding.json").exists())
        answer = self.card({"action": "refresh"}).json()["data"]
        self.assertEqual((answer["status"], answer["note"]), ("not_set_up", "The linking code expired. Start again."))
        self.assertEqual(self.web.get(CARD + "/image").status_code, 404)          # the file may still be there; nothing shows it
        self.assertTrue((self.data() / "pair.png").exists())
        self.assertEqual(len(self.processes), 1)                                    # nothing was started again
        self.assertEqual(self.card({"action": "start"}).json()["data"]["status"], "setting_up")
        self.assertEqual(len(self.processes), 2)

    def test_ordubashy_starts_it_and_never_gets_the_code(self):
        entry = self.setups.start("whatsapp", SetupStart("ordubashy", agent_id=self.base.coordinator.principal_id))
        self.assertEqual(entry.status, "setting_up")
        self.show_code()
        with self.base.database.read() as uow:
            card = extension_connections.item(self.found.get("whatsapp", connection=uow.connection),
                                              extension_connections.agents(uow.connection))
        text = json.dumps(card, default=str) + repr(entry)
        for hidden in ("PNG", "pair.png", str(self.instance)):
            self.assertNotIn(hidden, text)
        with self.assertRaises(DomainError):
            self.setups.start("whatsapp", SetupStart("ordubashy", agent_id=self.base.worker.principal_id))
        from qorqut import extension_operations
        self.assertNotIn(".image(", Path(extension_operations.__file__).read_text())

    def test_a_pairing_card_refreshes_only_for_a_pairing(self):
        self.assertEqual(extension_connections.parse_action({"action": "refresh"}), {"action": "refresh"})
        with self.assertRaises(DomainError):
            extension_connections.parse_action({"action": "refresh", "values": {"x": "y"}})
        self.assertIn("refresh", extension_connections.ACTIONS)
        # Another kind has nothing to refresh: its status comes from what it saved, and a check could end a set-up under way.
        keyed = NS(get=lambda ext_id: NS(manifest=NS(setup_kind="key"), refused_findings=(), status="setting_up", note=""))
        with self.assertRaises(DomainError) as refused:
            ExtensionSetups(keyed, lambda ext_id: self.fail("the handler was asked")).refresh("keyed")
        self.assertEqual(refused.exception.code, "invalid_transition")

    def test_the_card_is_owner_only(self):
        self.context = self.base.coordinator
        for method in (lambda: self.card({"action": "refresh"}), lambda: self.web.get(CARD + "/image")):
            self.assertEqual(method().status_code, 403)
        self.assertEqual(self.card({"action": "refresh"}, Authorization="Bearer x").status_code, 403)


class DisconnectTest(WhatsAppCase):
    def test_disconnect_stops_the_receiver_and_the_gate_starts_nothing_until_it_is_linked_again(self):
        self.start()
        self.card({"action": "start"})
        self.scan()
        self.finished()
        self.card({"action": "refresh"})
        gate = GatedService("whatsapp", self.extension.services()[0], self.found, schedule=lambda work: work())
        gate.start()
        wait_until(lambda: self.extension.receiver.running())
        self.assertTrue(self.extension.receiver.running())
        answer = self.card({"action": "disconnect"}).json()["data"]
        self.assertEqual((answer["status"], answer["note"]), ("not_set_up", "Also remove this linked device on your phone: "
                                                                            "Settings, Linked devices."))
        self.assertFalse(self.extension.receiver.running())
        self.assertEqual(len(list(self.folder().glob("disconnected-*"))), 1)
        self.assertFalse(self.listed(self.base.coordinator.principal_id))
        self.assertEqual(self.card({"action": "start"}).json()["data"]["status"], "setting_up")


class SwitchTest(WhatsAppCase):
    def test_switching_ordubashy_off_removes_every_tool_from_his_list(self):
        self.start()
        ordubashy, worker = self.base.coordinator.principal_id, self.base.worker.principal_id
        self.card({"action": "start"})
        self.scan()
        self.finished()
        self.card({"action": "refresh"})
        for name in TOOLS:
            self.assertTrue(self.listed(ordubashy, tool=name))

        def switch(agent, on):
            with self.base.database.transaction() as uow:
                self.found.switch("whatsapp", agent, on, uow=uow)
        switch(ordubashy, False)
        for name in TOOLS:
            self.assertFalse(self.listed(ordubashy, tool=name), name)
        self.assertEqual(self.status(), "ready")                       # only his switch changed
        switch(ordubashy, True)
        self.assertTrue(self.listed(ordubashy))
        with self.assertRaises(DomainError) as refused:                # a general worker may not have it
            switch(worker, True)
        self.assertEqual(refused.exception.code, "forbidden")


@unittest.skipIf(sys.platform == "win32", "the helper program stand-in is a Unix program")
class UpgradeTest(WhatsAppCase):
    """An installation made before the contract, with a stand-in helper program (a real process that serves the connector's
    sockets over the carried index): carried over and started, it is linked and reads one message once, and a send approved
    before is made exactly once. The helper it was linked with is one from before the chat privacy rules."""

    def setUp(self):
        super().setUp()
        self.real_processes = True
        self.files.helper_payload = standin_helper(privacy=False)

    def old_installation(self, base):
        """The files an installation made before the contract has, for the Ordubashy this store has, carried over by the real
        module before the start reads the selection."""
        self.files.agent = base.coordinator.principal_id
        self.files.old_layout()
        self.assertEqual(self.selected_ids(), ("whatsapp",))
        self.assertTrue(whatsapp_carry_over.carry_over(self.instance))

    def carry_and_start(self, signoffs=False):
        self.start(signoffs=signoffs, before=self.old_installation)

    def test_an_already_linked_phone_is_ready_with_no_pairing_and_one_message_received_once(self):
        self.carry_and_start()
        self.assertEqual(self.selected_ids(), ())
        self.assertEqual(self.status(), "ready")                       # a kept set-up is ready at the first start
        self.assertEqual(self.found.get("whatsapp").note, "WhatsApp is linked. Ordubashy can read your chats, and a message is sent "
                                                          "only after you approve it.")
        self.assertFalse(self.log.exists())                            # nothing was started yet
        gate = GatedService("whatsapp", self.extension.services()[0], self.found, schedule=lambda work: work())
        self.addCleanup(gate._stop, "whatsapp_receiver", self.extension.setup, 5)
        gate.start()
        gate.start()
        socket = self.instance / "run" / "wa" / "read.sock"
        wait_until(lambda: socket.exists())
        starts = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len(starts), 1)                               # started twice, one receiver
        arguments = starts[0]["args"]
        self.assertNotIn("--pair", arguments)
        self.assertEqual(arguments[arguments.index("--data-dir") + 1], str(self.data()))
        self.assertEqual(arguments[arguments.index("--managed-send-secret-file") + 1], str(self.folder() / "send.key"))
        answer = plain(self.base.application.invoke(self.base.coordinator, "whatsapp_read", {"action": "messages", "chat_id": CHAT},
                                                    InvocationOptions(idempotency_key=new_id())).data)
        self.assertEqual([(m["id"], m["text"]) for m in answer["messages"]], [("M1", "Hello there")])
        status = plain(self.base.application.invoke(self.base.coordinator, "whatsapp_read", {"action": "status"},
                                                    InvocationOptions(idempotency_key=new_id())).data)
        self.assertEqual((status["connected"], status["indexed_messages"]), (True, 1))
        self.assertEqual(self.card({"action": "start"}).json()["data"]["status"], "ready")   # linked: nothing to pair
        self.assertEqual(len(self.log.read_text().splitlines()), 1)
        gate._stop("whatsapp_receiver", self.extension.setup, 5)
        gate._stop("whatsapp_receiver", self.extension.setup, 5)
        self.assertFalse(self.extension.receiver.running())

    def test_the_first_start_renews_the_helper_and_the_old_copy_stays(self):
        self.carry_and_start()
        old = json.loads((self.folder() / "binding.json").read_text())
        gate = GatedService("whatsapp", self.extension.services()[0], self.found, schedule=lambda work: work())
        self.addCleanup(gate._stop, "whatsapp_receiver", self.extension.setup, 5)
        gate.start()
        wait_until(lambda: (self.instance / "run" / "wa" / "read.sock").exists())
        renewed = json.loads((self.folder() / "binding.json").read_text())
        self.assertEqual({key for key in old if old[key] != renewed[key]}, {"binary", "sha256"})
        self.assertEqual(Path(renewed["binary"]).read_bytes(), self.bundled.read_bytes())
        self.assertEqual(Path(old["binary"]).read_bytes(), standin_helper(privacy=False))
        [start] = [json.loads(line)["args"] for line in self.log.read_text().splitlines()]
        self.assertIn("--privacy-file", start)

    def test_with_no_helper_it_can_start_the_card_needs_attention_until_there_is_one(self):
        from qorqut_whatsapp import binding
        from qorqut_whatsapp.setup import RuntimeHost
        self.carry_and_start()
        self.host.attention = RuntimeHost(NS(database=self.base.database, extension_registry=self.found)).attention
        new = self.bundled.read_bytes()
        self.bundled.unlink()                                          # this version has none for this computer
        gate = GatedService("whatsapp", self.extension.services()[0], self.found, schedule=lambda work: work())
        self.addCleanup(gate._stop, "whatsapp_receiver", self.extension.setup, 5)
        with self.assertLogs("qorqut_whatsapp", "WARNING") as logged:
            gate.start()
        self.assertEqual(len(logged.records), 1)
        note = binding.HELPER_TOO_OLD + binding.STILL_LINKED
        self.assertEqual((self.status(), self.found.get("whatsapp").note), ("needs_attention", note))
        refused = self.card({"action": "start"})
        self.assertIn(note, refused.text)
        self.assertEqual(self.status(), "needs_attention")
        self.assertFalse(self.log.exists())                            # no helper was started, with or without the rules
        self.bundled.write_bytes(new)
        self.bundled.chmod(0o755)
        self.assertEqual(self.card({"action": "start"}).json()["data"]["status"], "ready")
        wait_until(lambda: (self.instance / "run" / "wa" / "read.sock").exists())
        [start] = [json.loads(line)["args"] for line in self.log.read_text().splitlines()]
        self.assertIn("--privacy-file", start)

    def approved(self):
        from whatsapp_runtime import Env
        self.carry_and_start(signoffs=True)
        gate = GatedService("whatsapp", self.extension.services()[0], self.found, schedule=lambda work: work())
        self.addCleanup(gate._stop, "whatsapp_receiver", self.extension.setup, 5)
        gate.start()
        wait_until(lambda: (self.instance / "run" / "wa" / "send.sock").exists())
        with self.base.database.transaction() as uow:
            self.programs_authority().register_workers(uow)
        result = self.base.application.invoke(self.base.coordinator, "whatsapp_send", {"chat_id": CHAT, "text": TEXT},
                                              InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(result.status, "signoff_required", plain(result.error) if result.error else None)
        return self.approve(result.signoff["id"])

    def programs_authority(self):
        from qorqut_operations.background import BackgroundAuthority
        return BackgroundAuthority(self.base.database, self.programs)

    def approve(self, identity):
        from qorqut_operations.background.service import JobControl
        from qorqut_operations.storage.repositories import decode_row
        import threading
        signoffs = self.base.signoffs
        with self.base.database.read() as uow:
            row = decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (identity,)).fetchone())
        result = signoffs.review(self.base.owner, identity, decision="approve", proposal_revision=row["proposal_revision"],
                                 payload_hash=row["payload_hash"], expected_status_revision=row["status_revision"],
                                 idempotency_key=new_id())
        self.assertEqual(result.status, "accepted", plain(result.error) if result.error else None)
        signoffs.run_one(identity)
        with self.base.database.read() as uow:
            row = decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (identity,)).fetchone())
            job = decode_row(uow.connection.execute("SELECT * FROM jobs WHERE id=?", (row["apply_result_json"]["data"]["job_id"],)).fetchone())
        self.assertEqual(row["state"], "applied", row["error_json"])
        service = NS(database=self.base.database, app=self.base.application, _stop=threading.Event())
        program = next(p for p in self.programs if p.id == "whatsapp.send")

        def run(attempts=1):
            control = JobControl(service, {**job, "attempts": attempts}, time.monotonic() + 100)
            return (program.recover if attempts > 1 else program.run)(control, control.job["arguments_json"]), control.job
        return run, job

    def sent(self):
        with contextlib.closing(sqlite3.connect(self.data() / "messages.sqlite3")) as connection:
            return connection.execute("SELECT request_id, message_id FROM send_requests ORDER BY message_id").fetchall()

    def test_a_send_approved_before_is_sent_exactly_once_with_the_carried_secret_and_account(self):
        from qorqut_operations.background.programs import ProgramResult
        run, job = self.approved()
        result, _ = run()
        self.assertIsInstance(result, ProgramResult)
        [(request, message)] = self.sent()
        self.assertEqual(request, "qorqut-job-" + job["id"])
        self.assertEqual(result.data["receipt"]["message_id"], message)
        result, _ = run(attempts=2)
        self.assertIsInstance(result, ProgramResult)
        self.assertEqual(len(self.sent()), 1)

    def test_a_send_the_old_helper_made_just_before_is_not_made_again(self):
        from qorqut_operations.background.programs import ProgramResult
        from qorqut_whatsapp.client import payload_fingerprint
        run, job = self.approved()
        with contextlib.closing(sqlite3.connect(self.data() / "messages.sqlite3")) as connection:
            connection.execute("INSERT INTO send_requests VALUES (?, ?, ?, 'EARLIER-1', 'accepted', 1800000000)",
                               ("qorqut-job-" + job["id"], payload_fingerprint(CHAT, TEXT), CHAT))
            connection.commit()
        result, _ = run()
        self.assertIsInstance(result, ProgramResult)
        self.assertEqual(result.data["receipt"]["message_id"], "EARLIER-1")
        self.assertEqual(self.sent(), [("qorqut-job-" + job["id"], "EARLIER-1")])

    def test_disconnecting_stops_the_helper_and_a_send_approved_before_is_refused_with_nothing_sent(self):
        run, job = self.approved()
        gate = GatedService("whatsapp", self.extension.services()[0], self.found, schedule=lambda work: work())
        gate.start()
        wait_until(lambda: self.extension.receiver.running())
        process = self.extension.receiver.process
        self.assertEqual(self.card({"action": "disconnect"}).json()["data"]["status"], "not_set_up")
        wait_until(lambda: process.poll() is not None)
        self.assertFalse(self.extension.receiver.running())
        with self.assertRaises(DomainError) as refused:
            run()
        self.assertEqual(refused.exception.code, "operation_unavailable")
        disconnected = next(self.folder().glob("disconnected-*"))
        with contextlib.closing(sqlite3.connect(disconnected / "data" / "messages.sqlite3")) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM send_requests").fetchone()[0], 0)   # nothing was sent


if __name__ == "__main__":
    unittest.main()
