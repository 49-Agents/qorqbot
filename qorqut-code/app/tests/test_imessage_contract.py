"""The iMessage folder as Qorqbot loads it: found as a built-in extension that needs WhatsApp's folder and passes the checker,
turned on from its card with made-up answers of macOS, a clear sentence for each missing permission, and "not available" on
anything but a Mac. Messages is never contacted and the database is made up."""
import contextlib
from functools import partial
import io
import json
import shutil
import sys
from types import SimpleNamespace as NS
import unittest

import no_real_clients  # noqa: F401 - before every product import
from imessage_runtime import DANA, EXTENSIONS, made_up, on, unreadable

from qorqut import extension_connections, extension_contract as contract, extension_registry as registry
from qorqut.agentic.installation import IDENTITY
from qorqut.extension_contacts import ContactTimes
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import ExtensionSetups
from qorqut.extensions import NO_EXTENSIONS, SetupStart
from qorqut.signoffs import privacy as signoff_privacy
from qorqut_agentic import AgenticLayer
from qorqut_imessage import contacts, messages, sender, store
from qorqut_operations.background import ProgramRegistry
from qorqut_operations.contracts import DomainError

from private_thread_runtime import build_runtime
from test_extension_registry import Case

FOLDER = EXTENSIONS / "imessage"
TOOLS = ("imessage_read", "imessage_media", "imessage_send")


class FolderTest(Case):
    def test_the_folder_passes_the_checker_and_its_code_loads_without_whatsapps(self):
        copy = self.root / "copied" / "imessage"
        shutil.copytree(FOLDER, copy, ignore=shutil.ignore_patterns("__pycache__"))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = contract.main(["--load", str(copy)])
        self.assertEqual(status, 0, output.getvalue())
        self.assertEqual(contract.check_folder(copy), [])

    def test_the_manifest_is_for_a_mac_and_needs_whatsapps_folder(self):
        loaded = contract.load_manifest(FOLDER)
        self.assertEqual((loaded.id, loaded.delivery, loaded.platforms, loaded.setup_kind), ("imessage", "built-in", ("mac",), "pairing"))
        self.assertEqual(loaded.requires_extensions, ("whatsapp",))
        self.assertEqual((loaded.agents_allowed, loaded.agents_on_after_setup), (("ordubashy",), ("ordubashy",)))

    def test_the_sends_words_stay_where_the_owner_reviews_them(self):
        self.assertIn("imessage_send", signoff_privacy.PRIVATE_SIGNOFF_OPERATIONS)
        self.assertIn("imessage.send", signoff_privacy.PRIVATE_JOB_KINDS)


class InstalledTest(Case):
    """Both real folders on a real registry; only macOS's answers and the host's two steps are stand-ins."""

    def setUp(self):
        super().setUp()
        on(self)
        for name in ("imessage", "whatsapp"):
            shutil.copytree(EXTENSIONS / name, self.built_in / name, ignore=shutil.ignore_patterns("__pycache__", "native"))
        path = list(sys.path)
        kept = {name: module for name, module in sys.modules.items() if name.split(".")[0] in ("qorqut_imessage", "qorqut_whatsapp")}
        for name in kept:
            del sys.modules[name]
        sys.path[:] = [entry for entry in path if not entry.startswith(str(EXTENSIONS))]

        def restore():
            sys.path[:] = path
            for name in [name for name in sys.modules if name.split(".")[0] in ("qorqut_imessage", "qorqut_whatsapp")]:
                del sys.modules[name]
            sys.modules.update(kept)
        self.addCleanup(restore)
        self.instance = self.paths.instance_root
        self.db = made_up(self)
        self.db.message(self.db.chat(DANA), "Hello", sender=DANA)

    def start(self, platform="mac"):
        self.base = build_runtime(self.root)
        self.addCleanup(self.base.database.close)
        layer = AgenticLayer.initialize(self.root / "agentic", self.root / "agentic-state", git_user=IDENTITY,
                                        attribution_source="host_authenticated")
        found = self.discover(platform=platform)
        found, _, loaded = registry.load_code(found, NO_EXTENSIONS)
        self.found = registry.ExtensionRegistry(found, changes=self.base.database.assembly.change_publisher, code=loaded)
        self.found.sync(self.base.database, layer)
        runtime = NS(paths=self.paths, application=self.base.application, registry=self.base.application.registry,
                     programs=ProgramRegistry(), database=self.base.database, extension_registry=self.found,
                     contact_times=ContactTimes(self.found), extension_private=partial(PrivateFolder, self.instance))
        registry.install_code(runtime, self.found, self.base.application.registry)
        self.setups = ExtensionSetups(self.found, self.found.setup_handler)
        self.setups.kept_new()
        if platform != "mac":
            return
        handler = loaded["imessage"].extension.handler
        # The code the registry loaded is its own copy: give it the made-up Mac too.
        for name in ("messages", "sender"):
            sys.modules["qorqut_imessage." + name].platform = NS(family=lambda: "mac")
        handler.operations.reader = partial(sys.modules["qorqut_imessage.messages"].Messages, self.db.path)
        self.steps, self.automation = [], None
        handler.host = NS(coordinator=lambda: self.base.coordinator.principal_id, register_worker=lambda: self.steps.append("worker"),
                          grant=lambda agent: self.steps.append(("grant", agent)))
        handler.check = self.ask_messages

    def ask_messages(self):
        self.steps.append("asked")
        if self.automation:
            raise self.automation

    def entry(self):
        return self.found.get("imessage")

    def turn_on(self):
        return self.setups.start("imessage", SetupStart("owner"))

    def test_turned_on_it_is_ready_for_ordubashy_alone_and_disconnect_turns_it_off(self):
        self.start()
        self.assertEqual((self.entry().status, self.entry().refused_findings), ("not_set_up", ()))
        for name in TOOLS:
            self.assertEqual(self.found.extension_of(name), "imessage", name)
        self.assertEqual(self.steps, [])
        self.assertFalse((self.instance / "private/extensions/imessage").exists())
        agent = self.base.coordinator.principal_id
        self.assertEqual((self.turn_on().status, self.steps), ("ready", ["asked", "worker", ("grant", agent)]))
        self.assertEqual(json.loads((self.instance / "private/extensions/imessage/connection.json").read_text())["agent_id"], agent)
        self.assertTrue(self.found.is_on("imessage", agent))
        self.assertFalse(self.found.is_on("imessage", self.base.worker.principal_id))
        with self.base.database.read() as uow:
            card = next(card for card in extension_connections.items(self.found, uow.connection) if card["id"] == "imessage")
        self.assertIn("Full Disk Access", card["setup"]["guide_intro"])
        self.assertEqual(self.setups.disconnect("imessage").status, "not_set_up")
        self.assertFalse((self.instance / "private/extensions/imessage/connection.json").exists())

    def test_each_missing_permission_is_named_and_nothing_is_saved(self):
        self.start()
        self.automation = DomainError("operation_unavailable", sender.NEEDS_AUTOMATION)
        entry = self.turn_on()
        self.assertEqual((entry.status, entry.note), ("needs_attention", sender.NEEDS_AUTOMATION))
        unreadable(self, self.db.path)
        self.steps.clear()
        entry = self.turn_on()
        self.assertEqual((entry.status, entry.note, self.steps), ("needs_attention", messages.NEEDS_ACCESS, []))
        self.assertFalse((self.instance / "private/extensions/imessage/connection.json").exists())
        self.db.path.chmod(0o600)
        self.automation = None
        self.assertEqual((self.turn_on().status, self.entry().note), ("ready", None))

    def test_on_another_system_it_is_not_available(self):
        for platform in ("linux", "windows"):
            with self.subTest(platform):
                item = next(item for item in self.discover(platform=platform) if item.id == "imessage")
                self.assertTrue(item.unsupported)
        self.start("linux")
        self.assertEqual(self.entry().status, "unsupported")
        for name in TOOLS:
            self.assertIsNone(self.found.extension_of(name), name)
        with self.assertRaises(DomainError):
            self.turn_on()


class ContactTest(unittest.TestCase):
    def test_a_persons_newest_message_time_comes_from_their_own_chat(self):
        from datetime import datetime, timezone
        from imessage_runtime import GROUP, LEE, START, Env
        env = Env(self)
        env.db.message(env.group, "hi", sender=LEE)
        env.db.message(env.lee, "hello", sender=LEE)
        wanted = [NS(kind="phone", value=DANA), NS(kind="email", value=LEE), NS(kind="phone", value="+15555550199")]
        found = contacts.read(env.operations, wanted, datetime.fromtimestamp(START, timezone.utc))
        self.assertEqual({time.address.value: time.at.timestamp() for time in found}, {DANA: START + 60, LEE: START + 180})
        env.rule(LEE, "send_only")
        self.assertEqual([time.address.value for time in contacts.read(env.operations, wanted, datetime.fromtimestamp(START, timezone.utc))], [DANA])
        self.assertNotIn(GROUP, str(found))
        store.forget(env.root)
        with self.assertRaises(DomainError):
            contacts.read(env.operations, wanted, datetime.now(timezone.utc))


if __name__ == "__main__":
    unittest.main()
