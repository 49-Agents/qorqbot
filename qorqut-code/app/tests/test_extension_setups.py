"""Set-up and background work of contract extensions on the real registry, with the ``network`` (no set-up) and ``keyed``
(a key) examples in a temporary store and agentic layer. Qorqbot does not load the code part yet, so the tests build the
handler and the service from the example's code directly."""
import importlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import runpy
import shutil
import stat
import sys
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from qorqut import connectors, extension_connections
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import CHECK_FAILED, HANDLER_FAILED, NOT_LOADED, ExtensionSetups, GatedService
from qorqut.extensions import ServiceDeclaration, SetupStart, SetupStatus
from qorqut.service import stopping
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.quiescence import BoundedWriter
from qorqut_system import private_files

from test_extension_registry import APPLIER, ORDUBASHY, StoreCase

KEYED = Path(__file__).resolve().parent / "fixtures" / "extension-contract" / "keyed"


def _load_keyed_example():
    """Load the example without making its package visible to extension discovery."""
    source = KEYED / "code" / "qorqut_keyed" / "extension.py"
    spec = importlib.util.spec_from_file_location("_keyed_example", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


keyed = _load_keyed_example()
OWNER = SetupStart("owner")


class KeyedImportTest(unittest.TestCase):
    def test_setup_import_preserves_existing_package_and_duplicate_paths(self):
        package = ModuleType("qorqut_keyed")
        package.__path__ = []
        extension = package.extension = ModuleType("qorqut_keyed.extension")
        code = str(KEYED / "code")
        incoming = [code, *sys.path, code]
        with patch.object(sys, "path", incoming.copy()), patch.dict(
                sys.modules, {"qorqut_keyed": package, "qorqut_keyed.extension": extension}):
            example = runpy.run_path(__file__)["keyed"]
            self.assertEqual(sys.path, incoming)
            self.assertIs(sys.modules["qorqut_keyed"], package)
            self.assertIs(sys.modules["qorqut_keyed.extension"], extension)
            self.assertIs(package.extension, extension)
            self.assertEqual(example.create().status(), {"token_saved": False})


class Spy:
    """A handler that records every call and passes it to the real one."""

    def __init__(self, handler):
        self.handler, self.calls = handler, []

    def __getattr__(self, name):
        def call(*args):
            self.calls.append(name)
            return getattr(self.handler, name)(*args)
        return call


class KeyedCase(StoreCase):
    def place_keyed(self, mutate=None):
        folder = self.downloaded / "keyed"
        shutil.copytree(KEYED, folder)
        if mutate:
            self.manifest(folder, mutate)
        return folder

    def place_renamed(self, ext_id, addition=""):
        """A copy of the example under another id: its module, skill, tool and service carry ``ext_id``."""
        folder = self.downloaded / ext_id
        shutil.copytree(KEYED, folder)
        (folder / "code" / "qorqut_keyed").rename(folder / "code" / f"qorqut_{ext_id}")
        (folder / "plugin" / "skills" / "keyed").rename(folder / "plugin" / "skills" / ext_id)
        for path in folder.rglob("*"):
            if path.is_file():
                path.write_text(path.read_text().replace("keyed", ext_id))
        code = folder / "code" / f"qorqut_{ext_id}" / "extension.py"
        code.write_text(code.read_text() + addition)
        importlib.invalidate_caches()
        return folder

    def files_holding(self, value):
        """Every file holding ``value``, leaving out the extension folders (the example's code names its test token).

        The names are written with forward slashes on every system, so an expectation does not depend on the folder
        separator this machine uses."""
        return sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*")
                      if path.is_file() and not path.is_symlink() and not path.is_relative_to(self.downloaded)
                      and value.encode() in path.read_bytes())


class ExtensionSetupsTest(KeyedCase):
    def setUp(self):
        super().setUp()
        self.place_keyed()
        self.place()
        self.found = self.start()
        self.folder = PrivateFolder(self.paths.instance_root, "keyed")
        self.spy = Spy(keyed.KeySetup(self.folder, keyed.FIELDS, keyed.check))
        self.handlers = {"keyed": self.spy}
        self.setups = ExtensionSetups(self.found, self.handlers.get)

    def test_a_start_refuses_a_layer_copy_whose_guide_breaks_the_rules(self):
        copy = self.layer.root / "plugins" / "keyed" / "instructions" / "set-up.md"
        self.assertEqual(copy.read_text(), (KEYED / "plugin" / "instructions" / "set-up.md").read_text())
        copy.write_text("<b>Set up</b>\n")
        found = self.start()
        entry = found.get("keyed")
        self.assertEqual((entry.status, entry.note), (
            "needs_attention", "Its plugin part in the agentic layer cannot be used: `setup.guide` names the text file "
            "'instructions/set-up.md', which begins with '<'; a text may not begin with a tag."))
        with self.assertRaises(DomainError):
            ExtensionSetups(found, self.handlers.get).start("keyed", OWNER)
        self.assertEqual(self.spy.calls, [])

    def test_listing_asks_no_handler(self):
        self.assertEqual(self.setups.status("keyed").status, "not_set_up")
        self.read(lambda connection: extension_connections.items(self.found, connection))
        self.found.list()
        self.assertEqual(self.spy.calls, [])
        self.assertFalse(self.paths.instance_root.exists() and (self.paths.instance_root / "private").exists())

    def test_the_owner_sets_it_up_and_disconnects(self):
        heard = []
        self.found.subscribe(lambda changes: heard.extend(changes))
        entry = self.setups.start("keyed", SetupStart("ordubashy", ORDUBASHY))
        self.assertEqual((entry.status, entry.note), ("setting_up", None))
        self.assertEqual(self.found.on_for(ORDUBASHY), ())
        entry = self.setups.accept("keyed", {"token": "wrong-token-canary"})
        self.assertEqual((entry.status, entry.note), ("needs_attention", "Keyed did not accept this token."))
        self.assertEqual(self.files_holding("wrong-token-canary"), [])
        entry = self.setups.accept("keyed", {"token": keyed.TEST_TOKEN})
        self.assertEqual((entry.status, entry.note, entry.agents), ("ready", None, (ORDUBASHY,)))
        # Ready: in effect for Ordubashy by ``on_after_setup``, and the restart subscriber hears it.
        self.assertEqual(self.found.on_for(ORDUBASHY), ("keyed",))
        self.assertIn(("keyed", "status", (ORDUBASHY,)), [(c.extension, c.what, c.affected) for c in heard])
        # The token is in the private file only: not in the store, the agentic layer or any other file.
        self.assertEqual(self.files_holding(keyed.TEST_TOKEN), ["instance/private/extensions/keyed/setup.json"])
        if os.name == "nt":
            # Windows keeps no modes: 0600 is the protected access list that names this user alone.
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(self.folder.path / "setup.json")))
        else:
            self.assertEqual(stat.S_IMODE(os.stat(self.folder.path / "setup.json").st_mode), 0o600)
        self.assertEqual(self.setups.cancel("keyed").status, "ready")
        entry = self.setups.disconnect("keyed")
        self.assertEqual(entry.status, "not_set_up")
        self.assertEqual(self.found.on_for(ORDUBASHY), ())
        self.assertEqual(self.files_holding(keyed.TEST_TOKEN), [])

    def test_cancel_ends_setting_up(self):
        self.setups.start("keyed", OWNER)
        self.assertEqual(self.setups.cancel("keyed").status, "not_set_up")

    def test_a_refusal_leaves_the_status(self):
        self.setups.start("keyed", OWNER)
        with self.assertRaises(DomainError) as refusal:
            self.setups.accept("keyed", {"token": keyed.TEST_TOKEN, "other": "x"})
        self.assertEqual(refusal.exception.code, "validation_error")
        self.assertEqual(self.found.get("keyed").status, "setting_up")
        with self.assertRaises(DomainError):
            self.setups.start("keyed", "owner")

    def test_a_broken_handler_needs_attention_without_its_text(self):
        class Broken:
            def accept(self, values):
                raise RuntimeError("token " + values["token"])

            def start(self, request):
                return {"state": "ready"}
        self.handlers["keyed"] = Broken()
        with self.assertLogs("qorqut.extension_setup", logging.WARNING) as logs:
            entry = self.setups.accept("keyed", {"token": "canary-in-the-error"})
        self.assertEqual((entry.status, entry.note), ("needs_attention", HANDLER_FAILED))
        self.assertNotIn("canary-in-the-error", "\n".join(logs.output))
        self.assertEqual(self.setups.start("keyed", OWNER).status, "needs_attention")   # not a SetupStatus

    def test_a_note_or_refusal_that_quotes_a_value_is_screened(self):
        def quoting(values):
            raise DomainError("validation_error", f"The token {values['token']} is wrong")
        self.handlers["keyed"] = keyed.KeySetup(self.folder, keyed.FIELDS, quoting)
        entry = self.setups.accept("keyed", {"token": "canary-in-the-note"})
        self.assertEqual((entry.status, entry.note), ("needs_attention", CHECK_FAILED))

        class Refusing:
            def accept(self, values):
                raise DomainError("validation_error", "No to " + values["token"])
        self.handlers["keyed"] = Refusing()
        with self.assertRaises(DomainError) as refusal:
            self.setups.accept("keyed", {"token": "canary-in-the-refusal"})
        self.assertEqual((refusal.exception.code, refusal.exception.message), ("validation_error", CHECK_FAILED))
        self.assertEqual(self.found.get("keyed").note, CHECK_FAILED)

    def test_a_handler_that_saves_and_then_raises(self):
        real = keyed.KeySetup(self.folder, keyed.FIELDS, keyed.check)

        class SavesThenRaises:
            def accept(self, values):
                real.accept(values)
                raise RuntimeError("after saving " + values["token"])
        self.handlers["keyed"] = SavesThenRaises()
        with self.assertLogs("qorqut.extension_setup", logging.WARNING) as logs:
            entry = self.setups.accept("keyed", {"token": keyed.TEST_TOKEN})
        # The failure wins: not ready, nothing in effect, and the token is in no log, note or other file.
        self.assertEqual((entry.status, entry.note, self.found.on_for(ORDUBASHY)), ("needs_attention", HANDLER_FAILED, ()))
        self.assertNotIn(keyed.TEST_TOKEN, "\n".join(logs.output))
        self.assertEqual(self.files_holding(keyed.TEST_TOKEN), ["instance/private/extensions/keyed/setup.json"])
        # Disconnecting removes what it saved.
        self.handlers["keyed"] = real
        self.assertEqual(self.setups.disconnect("keyed").status, "not_set_up")
        self.assertEqual(self.files_holding(keyed.TEST_TOKEN), [])

    def test_no_code_loaded(self):
        del self.handlers["keyed"]
        with self.assertRaises(DomainError) as refusal:
            self.setups.start("keyed", OWNER)
        self.assertEqual((refusal.exception.code, refusal.exception.message), ("operation_unavailable", NOT_LOADED))
        self.assertIsNone(self.setups.image("keyed"))

    def test_kind_none_has_nothing_to_do(self):
        def never(ext_id):
            raise AssertionError("no handler is asked for an extension without set-up")
        setups = ExtensionSetups(self.found, never)
        for entry in (setups.start("network", OWNER), setups.accept("network", {}), setups.cancel("network"),
                      setups.disconnect("network")):
            self.assertEqual(entry.status, "ready")
        self.assertIsNone(setups.image("network"))

    def test_an_extension_that_cannot_run_here_is_not_set_up(self):
        with self.assertRaises(DomainError) as refusal:
            ExtensionSetups(self.start(platform="plan9"), self.handlers.get).start("keyed", OWNER)
        self.assertEqual(refusal.exception.code, "invalid_transition")
        with self.assertRaises(DomainError) as refusal:
            self.setups.start("missing", OWNER)
        self.assertEqual(refusal.exception.code, "not_found")
        self.assertEqual(self.spy.calls, [])

    def test_the_image_comes_only_from_the_handler(self):
        self.assertIsNone(self.setups.image("keyed"))
        self.assertEqual(self.spy.calls, ["image"])

    def test_only_a_png_is_served_as_the_image(self):
        png = b"\x89PNG\r\n\x1a\n" + b"rest"
        for given, served in ((png, png), (b"GIF89a....", None), (b"<svg/>", None), ("text", None)):
            self.handlers["keyed"] = SimpleNamespace(image=lambda given=given: given)
            self.assertEqual(self.setups.image("keyed"), served)


class ConnectionsTest(KeyedCase):
    def test_the_card_entry(self):
        self.place_keyed()
        found = self.start()
        [entry] = self.read(lambda connection: extension_connections.items(found, connection))
        self.assertEqual(entry, {
            "id": "keyed", "kind": "contract", "name": "Keyed",
            "summary": "A test extension that is set up with a token and then tells its agents whether the token is saved.",
            "version": "1.0.0", "delivery": "downloadable", "status": "not_set_up", "note": None, "can_set_up": True,
            "setup": {"kind": "key", "fields": [{"id": "token", "label": "Token", "secret": True}]},
            # The Learning Applier's role is not allowed, so it has no row.
            "agents": [{"agent_id": ORDUBASHY, "name": "ordubashy", "role": "ordubashy", "on": True, "in_effect": False}],
            # Without the download tools (no runtime given) the owner's downloads are empty.
            "offers": [], "result": None, "failed": False, "restarting": False})
        self.write(lambda uow: found.set_status("keyed", "ready", uow=uow))
        [entry] = self.read(lambda connection: extension_connections.items(found, connection))
        self.assertEqual(entry["agents"][0]["in_effect"], True)
        self.write(lambda uow: found.switch("keyed", ORDUBASHY, False, uow=uow))
        [entry] = self.read(lambda connection: extension_connections.items(found, connection))
        self.assertEqual((entry["agents"][0]["on"], entry["agents"][0]["in_effect"]), (False, False))

    def test_an_agent_is_named_as_the_dashboard_shows_it(self):
        self.place_keyed()
        found = self.start()
        self.write(lambda uow: uow.connection.execute(
            "UPDATE agent_profiles SET profile_json=? WHERE agent_id=?",
            (json.dumps({"role": {"id": "ordubashy"}, "display_name": "Ordubashy"}), ORDUBASHY)))
        [entry] = self.read(lambda connection: extension_connections.items(found, connection))
        self.assertEqual([agent["name"] for agent in entry["agents"]], ["Ordubashy"])

    def test_set_up_is_offered_only_when_it_can_work(self):
        # A code part refused at start: the note says why, and set-up cannot cure it.
        self.place_keyed()
        found = self.start()
        found.refuse_code("keyed", "Its code could not be loaded: its tool names must start with 'keyed_'.")
        [entry] = self.read(lambda connection: extension_connections.items(found, connection))
        self.assertEqual((entry["status"], entry["can_set_up"]), ("needs_attention", False))
        self.assertIsNotNone(entry["setup"])
        shutil.rmtree(self.downloaded / "keyed")
        # A folder the checker refused whose manifest is still read.
        self.place_keyed(lambda data: data.update(version="1.0"))
        found = self.start()
        [entry] = self.read(lambda connection: extension_connections.items(found, connection))
        self.assertEqual((entry["status"], entry["can_set_up"]), ("needs_attention", False))

    def test_the_connectors_view_lists_every_found_extension_as_a_contract_entry(self):
        runtime = SimpleNamespace(selection=SimpleNamespace(extensions=()), database=self.database,
                                  extension_registry=self.start())
        self.assertEqual(connectors.view(runtime)["connectors"], [])
        # A folder whose manifest cannot be read is listed, with the status that says it needs attention.
        broken = self.downloaded / "google"
        broken.mkdir(parents=True)
        (broken / "extension.yaml").write_text("contract: [\n")
        runtime.extension_registry = self.start()
        self.assertEqual(runtime.extension_registry.get("google").status, "needs_attention")
        self.assertEqual([(item["id"], item["kind"], item["status"]) for item in connectors.view(runtime)["connectors"]],
                         [("google", "contract", "needs_attention")])
        shutil.rmtree(broken)
        self.place_keyed()
        # A fine folder of the same name shows once, with its own entry, beside the others.
        google = self.place(name="google")
        self.manifest(google, lambda data: data.update(id="google", name="Google"))
        skills = google / "plugin" / "skills"
        (skills / "network").rename(skills / "google")
        skill = skills / "google" / "SKILL.md"
        skill.write_text(skill.read_text().replace("qorqut-plugin-network", "qorqut-plugin-google"))
        runtime.extension_registry = self.start()
        self.assertEqual(runtime.extension_registry.get("google").refused_findings, ())
        items = connectors.view(runtime)["connectors"]
        self.assertEqual([(item["id"], item["kind"]) for item in items],
                         [("google", "contract"), ("keyed", "contract")])

    def test_actions_are_checked_for_their_shape(self):
        parse = extension_connections.parse_action
        self.assertEqual(parse({"action": "start"}), {"action": "start"})
        self.assertEqual(parse({"action": "accept", "values": {"token": "t"}}), {"action": "accept", "values": {"token": "t"}})
        self.assertEqual(parse({"action": "switch", "agent_id": "a", "on": False}),
                         {"action": "switch", "agent_id": "a", "on": False})
        for body in ({"action": "install"}, {"action": "start", "values": {}}, {"action": "accept", "values": {"t": 5}},
                     {"action": "accept"}, {"action": "switch", "agent_id": "a", "on": 1}, [], {"action": "cancel", "x": 1}):
            with self.assertRaises(DomainError):
                parse(body)
        with self.assertRaises(DomainError) as refusal:
            parse({"action": "accept", "values": {"token": 5, "canary-value": "x"}})
        self.assertNotIn("canary-value", refusal.exception.message)


class PairingLinkTest(KeyedCase):
    """The address a pairing hands the owner's card: served for that kind only, in the answer to ``refresh``, and put
    nowhere else -- not in the status, its note, or the card entry the list gives."""

    ADDRESS = "https://t.me/example_owner_bot?start=one-time-code"

    def setUp(self):
        super().setUp()
        self.place_keyed(lambda data: data["setup"].update(
            kind="pairing", fields=[{"id": "token", "label": "Token", "secret": True}]))
        self.found = self.start()
        link = self.ADDRESS

        class Pairing:
            status = staticmethod(lambda: SetupStatus("setting_up", "Open the link.", link=link))
            start = staticmethod(lambda request: SetupStatus("setting_up", "Open the link.", link=link))
            image = staticmethod(lambda: None)
            cancel = staticmethod(lambda: SetupStatus("not_set_up", "Not set up yet."))
            accept = staticmethod(lambda values: SetupStatus("setting_up", "Open the link.", link=link))
            disconnect = staticmethod(lambda: SetupStatus("not_set_up", "Not set up yet."))
        self.setups = ExtensionSetups(self.found, lambda ext_id: Pairing() if ext_id == "keyed" else None)

    def test_the_link_is_served_for_a_pairing_and_never_stored(self):
        self.assertEqual(self.setups.link("keyed"), self.ADDRESS)
        self.assertEqual(self.setups.start("keyed", OWNER).status, "setting_up")
        entry = self.setups.status("keyed")
        self.assertEqual((entry.status, entry.note), ("setting_up", "Open the link."))
        self.assertNotIn(self.ADDRESS, json.dumps(self.row("keyed"), default=str))
        [card] = self.read(lambda connection: extension_connections.items(self.found, connection))
        self.assertEqual(card["setup"]["kind"], "pairing")
        self.assertNotIn("link", card["setup"])
        self.assertEqual(self.row("keyed")["note"], "Open the link.")

    def test_only_a_pairing_has_one_and_only_an_http_address_is_served(self):
        for bad in ("javascript:alert(1)", "t.me/x", "https://", "ftp://t.me/x", "https://t.me/a b"):

            class Pairing:
                status = staticmethod(lambda bad=bad: SetupStatus("setting_up", "Open the link.", link=bad))
            setups = ExtensionSetups(self.found, lambda ext_id, handler=Pairing(): handler)
            self.assertIsNone(setups.link("keyed"), bad)
        # A handler that reports no address at all offers none, and the pairings that do are served as they are.
        class Bare:
            status = staticmethod(lambda: SetupStatus("setting_up", "Open the link."))
        self.assertIsNone(ExtensionSetups(self.found, lambda ext_id: Bare()).link("keyed"))
        self.assertEqual(self.setups.link("keyed"), self.ADDRESS)

    def test_a_key_set_up_is_never_asked_for_one(self):
        self.place_renamed("plain")            # the same example under another id, with its key set-up
        found = self.start()
        asked = []

        class Handler:
            def status(self):
                asked.append("status")
                return SetupStatus("not_set_up", "Not set up yet.")
        self.assertIsNone(ExtensionSetups(found, lambda ext_id: Handler()).link("plain"))
        self.assertEqual(asked, [])


class KeptNewTest(KeyedCase):
    """A start that records an extension for the first time writes the status its set-up reports for the private folder
    already there (``ExtensionSetups.kept_new``): ``ready`` with a kept key, ``not_set_up`` without one. The four
    combinations of a key and the optional settings file are covered; nothing else is read or contacted."""

    def start_with(self, key=None, settings=None):
        self.place_keyed()
        folder = PrivateFolder(self.paths.instance_root, "keyed")
        if key is not None:
            folder.write("setup.json", json.dumps({"token": key}, sort_keys=True).encode())
        if settings is not None:
            folder.write("settings.json", settings)
        found = self.start()
        self.assertEqual(found.recorded_now(), ("keyed",))
        spy = Spy(keyed.KeySetup(folder, keyed.FIELDS, keyed.check))
        ExtensionSetups(found, {"keyed": spy}.get).kept_new()
        return found, folder, spy

    def assert_start(self, key, settings):
        found, folder, spy = self.start_with(key=key, settings=settings)
        self.assertEqual(found.get("keyed").status, "ready" if key else "not_set_up")
        if key:
            self.assertEqual(found.on_for(ORDUBASHY), ("keyed",))
        self.assertEqual(spy.calls, ["status"])            # only the private folder is read: no service is asked
        if settings is not None:
            self.assertEqual(folder.read("settings.json"), settings)

    def test_a_kept_key_is_ready_without_the_optional_settings_file(self):
        self.assert_start(keyed.TEST_TOKEN, None)

    def test_a_kept_key_is_ready_with_an_owners_settings_file(self):
        self.assert_start(keyed.TEST_TOKEN, b'{"lookup_ceiling_usd": 0.25}')

    def test_no_key_is_not_set_up_without_the_optional_settings_file(self):
        self.assert_start(None, None)

    def test_no_key_is_not_set_up_with_an_owners_settings_file(self):
        self.assert_start(None, b'{"lookup_ceiling_usd": 0.25}')

    def test_a_later_start_does_nothing_more(self):
        found, folder, spy = self.start_with(key=keyed.TEST_TOKEN)
        found.sync(self.database, self.layer)
        self.assertEqual(found.recorded_now(), ())
        ExtensionSetups(found, {"keyed": spy}.get).kept_new()
        self.assertEqual(spy.calls, ["status"])
        self.assertEqual(found.get("keyed").status, "ready")


class FreshModuleCase(KeyedCase):
    """The example's module imported afresh from the placed copy."""

    def setUp(self):
        super().setUp()
        path, modules = list(sys.path), {name: module for name, module in sys.modules.items()
                                         if name.split(".")[0] in ("qorqut_keyed", "qorqut_second")}
        for name in modules:
            del sys.modules[name]
        # A caller may already have the example on the path ahead of the placed copy.
        sys.path[:] = [entry for entry in sys.path if entry != str(KEYED / "code")]

        def restore():
            sys.path[:] = path
            for name in [name for name in sys.modules if name.split(".")[0] in ("qorqut_keyed", "qorqut_second")]:
                del sys.modules[name]
            sys.modules.update(modules)
        self.addCleanup(restore)

    def load(self, **arguments):
        from qorqut import extension_registry
        from qorqut.extensions import NO_EXTENSIONS
        return extension_registry.load_code(self.discover(**arguments), NO_EXTENSIONS)


class LoadCodeTest(FreshModuleCase):
    """``load_code`` on found folders."""

    def test_a_folder_without_code_loads_nothing(self):
        from qorqut.extensions import NO_EXTENSIONS
        self.place()
        found = self.discover()
        path = list(sys.path)
        from qorqut import extension_registry
        loaded = extension_registry.load_code(found, NO_EXTENSIONS)
        self.assertEqual(loaded, (found, NO_EXTENSIONS, {}))
        self.assertIs(loaded[1], NO_EXTENSIONS)
        self.assertEqual(sys.path, path)

    def test_the_code_part_joins_the_selection_and_runs_only_its_factory(self):
        folder = self.place_keyed()
        found, selection, loaded = self.load()
        self.assertEqual((selection.ids, list(loaded)), (("keyed",), ["keyed"]))
        self.assertEqual(found[0].findings, ())
        self.assertEqual(sys.path[-1], str(folder.resolve() / "code"))
        made = loaded["keyed"].extension
        self.assertEqual((made.handler, made.ticker.running()), (None, False))   # not installed, nothing started
        self.assertEqual([entry.name for entry in loaded["keyed"].entries], ["keyed_status"])

    def test_declared_tables_are_judged_against_the_store_s_record(self):
        from qorqut.composition.extension_tables import contribution_of, record_contribution, row_of
        from qorqut.extensions import NO_EXTENSIONS
        from qorqut_operations.storage.assembly import StorageContribution
        statement = "CREATE TABLE keyed_items (id TEXT PRIMARY KEY)"
        folder = self.place_keyed()
        code = folder / "code" / "qorqut_keyed" / "extension.py"
        code.write_text(code.read_text() + "\nfrom qorqut_operations.storage.assembly import StorageContribution\n"
                        f"Keyed.tables = lambda self: (StorageContribution('keyed', schema=({statement!r},)),)\n")
        importlib.invalidate_caches()
        from qorqut import extension_registry
        row = row_of("keyed", "1.0.0", (StorageContribution("keyed", schema=(statement,)),))
        found, selection, loaded = extension_registry.load_code(self.discover(), NO_EXTENSIONS)
        # Not in the record yet: the row is made at this start.
        self.assertEqual((selection.ids, loaded["keyed"].tables), (("keyed",), row))
        for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_keyed"]:
            del sys.modules[name]
        # Already recorded: nothing to make.
        found, selection, loaded = extension_registry.load_code(
            self.discover(), NO_EXTENSIONS, recorded=(record_contribution(), contribution_of(row)))
        self.assertEqual((selection.ids, loaded["keyed"].tables), (("keyed",), None))

    def test_a_tool_that_setup_tools_names_must_be_a_tool_the_extension_declares(self):
        from qorqut import extension_registry
        from qorqut.bootstrap.extension_tables import _sentence
        self.place_keyed(lambda data: data["setup"].update(tools=["keyed_status"]))
        found, selection, loaded = self.load()
        self.assertEqual((selection.ids, found[0].findings, found[0].manifest.setup_tools), (("keyed",), (), ("keyed_status",)))
        # The tool is declared by the code: the folder passes the manifest rules but names one the code does not declare.
        for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_keyed"]:
            del sys.modules[name]
        shutil.rmtree(self.downloaded / "keyed")
        self.place_keyed(lambda data: data["setup"].update(tools=["keyed_status", "keyed_undeclared"]))
        found, selection, loaded = self.load()
        sentence = "Its code could not be loaded: every tool its `setup.tools` names must be a tool it declares."
        self.assertEqual((selection.ids, loaded, found[0].findings), ((), {}, (sentence,)))
        self.assertEqual(extension_registry.load_finding("setup_tools", "keyed"), sentence)
        # A staged change loads the code in a process of its own, which answers the kind only: the same sentence is written.
        manifest = SimpleNamespace(id="keyed", factory="qorqut_keyed.extension:create")
        self.assertEqual(_sentence({"fault": "setup_tools", "detail": None}, manifest), ("setup_tools", sentence))

    def test_a_folder_that_is_refused_or_cannot_run_here_is_not_loaded(self):
        self.place_keyed(lambda data: data.update(platforms=["mac"]))
        found, selection, loaded = self.load()
        self.assertEqual((selection.ids, loaded, found[0].findings), ((), {}, ()))
        self.assertNotIn("qorqut_keyed", sys.modules)

    def test_code_that_cannot_be_loaded_refuses_the_folder(self):
        from qorqut.extension_registry import NO_TABLES, NOT_YET, TABLES_NOT_MADE
        tables = ("\nfrom qorqut_operations.storage.assembly import StorageContribution\n"
                  "Keyed.tables = lambda self: (StorageContribution('keyed', schema=({!r},)),)\n")
        on_instance = ("\n_create = create\ndef create(config=None):\n    made = _create(config)\n"
                       "    made.{} = lambda: ('probe',)\n    return made\n")
        catalog = "\nKeyed.catalog = lambda self: (CatalogContribution(ID, entries=(CatalogEntry({!r}, False, 'read', EXPOSURE),)),)\n"
        cases = (("\nKeyed.storage = lambda self: ('a table',)\n", NO_TABLES),
                 (catalog.format("settings_get"), "Its code could not be loaded: its tool names must start with 'keyed_'."),
                 (catalog.format("undeclared_probe"),
                  "Its code could not be loaded: its tool names must start with 'keyed_'."),
                 ("\nKeyed.catalog = lambda self: 1 / 0\n", "Its code could not be loaded: ZeroDivisionError."),
                 # Owner routes are a part of the contract now (test_extension_owner_routes.py); the other kinds of route are not.
                 ("\nKeyed.integration_routes = lambda self: ()\n", NOT_YET.format("integration_routes")),
                 ("\nKeyed.agent_routes = lambda self: ()\n", NOT_YET.format("agent_routes")),
                 # The object is judged as the selection will call it: a part set on the instance counts too.
                 (on_instance.format("owner_notifications"),
                  "Its owner_notifications() does not meet the rule for it: it must be None or one transport with a "
                  "publish method, and at most one extension may give one."),
                 (on_instance.format("item_kinds"), NOT_YET.format("item_kinds")),
                 (on_instance.format("storage"), NO_TABLES),
                 ("\nKeyed.tables = lambda self: 1 / 0\n", "Its code could not be loaded: ZeroDivisionError."),
                 (tables.format("CREATE TABLE other_items (id TEXT)"), "Its table other_items is not named keyed_…"),
                 (tables.format("ATTACH DATABASE 'x.sqlite3' AS other"), TABLES_NOT_MADE),
                 ("\ndef create(config=None):\n    raise RuntimeError('broken ' + TEST_TOKEN)\n",
                  "Its code could not be loaded: RuntimeError."),
                 ("\nclass Other(Keyed):\n    id = 'other'\n\ndef create(config=None):\n    return Other()\n",
                  "Its code could not be loaded: its factory does not make the extension 'keyed'."))
        for addition, finding in cases:
            with self.subTest(finding=finding):
                for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_keyed"]:
                    del sys.modules[name]
                folder = self.place_keyed()
                code = folder / "code" / "qorqut_keyed" / "extension.py"
                code.write_text(code.read_text() + addition)
                importlib.invalidate_caches()
                path, modules = list(sys.path), set(sys.modules)
                with self.assertLogs("qorqut.extension_registry", logging.WARNING):
                    found, selection, loaded = self.load()
                self.assertEqual((selection.ids, loaded, found[0].findings), ((), {}, (finding,)))
                # A refused folder leaves the import path and the imported modules as they were.
                self.assertEqual(sys.path, path)
                self.assertEqual({name for name in sys.modules if name.split(".")[0] == "qorqut_keyed"}, set())
                self.assertLessEqual(set(sys.modules) - modules, {name for name in sys.modules
                                                                  if not name.startswith("qorqut_keyed")})
                shutil.rmtree(folder)

    def test_a_module_of_the_same_name_from_elsewhere_is_refused(self):
        sys.path.insert(0, str(KEYED / "code"))
        import qorqut_keyed.extension  # noqa: F401 - the module name is now taken by another folder
        self.place_keyed()
        with self.assertLogs("qorqut.extension_registry", logging.WARNING):
            found, selection, loaded = self.load()
        self.assertEqual((selection.ids, loaded), ((), {}))
        self.assertIn("is not the one in its code folder", found[0].findings[0])


class InstallCodeTest(FreshModuleCase):
    """``install_code``: a loaded code part is installed only when it registers exactly the tools it declared, none of
    them Qorqbot's; otherwise nothing of it is registered and the folder needs attention."""

    def install(self, addition=""):
        from qorqut import extension_registry
        from qorqut.composition.catalog import builtin_registry
        folder = self.place_keyed()
        code = folder / "code" / "qorqut_keyed" / "extension.py"
        code.write_text(code.read_text() + addition)
        importlib.invalidate_caches()
        path = list(sys.path)
        found, selection, loaded = self.load()
        self.assertEqual(list(loaded), ["keyed"])
        self.registry = extension_registry.ExtensionRegistry(found, changes=self.feed, code=loaded)
        self.registry.sync(self.database, self.layer)
        operations = builtin_registry()
        self.core = {descriptor.name for descriptor in operations.installed()}
        runtime = SimpleNamespace(extension_private=lambda ext_id: PrivateFolder(self.paths.instance_root, ext_id),
                                  registry=operations)
        extension_registry.install_code(runtime, self.registry, operations)
        return operations, path

    def test_a_fine_code_part_registers_its_tool_and_it_is_routed_to_it(self):
        operations, _ = self.install()
        self.assertEqual(operations.get("keyed_status").name, "keyed_status")
        self.assertEqual((self.registry.extension_of("keyed_status"), self.registry.get("keyed").status),
                         ("keyed", "not_set_up"))

    def test_an_install_may_read_the_registry(self):
        reading = ("\n_install = Keyed.install\n"
                   "def install(self, runtime):\n"
                   "    assert runtime.registry.known('operations_batch') and not runtime.registry.known(STATUS_TOOL)\n"
                   "    _install(self, runtime)\n"
                   "Keyed.install = install\n")
        operations, _ = self.install(reading)
        self.assertEqual((self.registry.extension_of("keyed_status"), self.registry.get("keyed").status),
                         ("keyed", "not_set_up"))

    def test_a_second_folder_that_faults_leaves_the_first_whole(self):
        from qorqut import extension_registry
        from qorqut.composition.catalog import builtin_registry
        cases = (("\nKeyed.catalog = lambda self: 1 / 0\n", False),
                 ("\ndef install(self, runtime):\n    raise RuntimeError('boom')\nKeyed.install = install\n", True))
        for addition, loads in cases:
            with self.subTest(loads=loads):
                for name in [name for name in sys.modules if name.split(".")[0] in ("qorqut_keyed", "qorqut_second")]:
                    del sys.modules[name]
                self.place_keyed()
                self.place_renamed("second", addition)
                with self.assertLogs("qorqut.extension_registry", logging.WARNING):
                    found, selection, loaded = self.load()
                    self.assertEqual(sorted(loaded), ["keyed", "second"] if loads else ["keyed"])
                    self.registry = extension_registry.ExtensionRegistry(found, changes=self.feed, code=loaded)
                    self.registry.sync(self.database, self.layer)
                    operations = builtin_registry()
                    runtime = SimpleNamespace(registry=operations, extension_private=lambda ext_id: PrivateFolder(
                        self.paths.instance_root, ext_id))
                    extension_registry.install_code(runtime, self.registry, operations)
                self.assertEqual(list(self.registry.code), ["keyed"])
                self.assertEqual((operations.get("keyed_status").name, self.registry.extension_of("keyed_status"),
                                  self.registry.get("keyed").status), ("keyed_status", "keyed", "not_set_up"))
                self.assertIsNotNone(self.registry.setup_handler("keyed"))
                self.assertIs(self.registry.code["keyed"].extension.handler, self.registry.setup_handler("keyed"))
                self.assertEqual((self.registry.get("second").status, operations.known("second_status"),
                                  self.registry.extension_of("second_status")), ("needs_attention", False, None))
                shutil.rmtree(self.downloaded / "keyed")
                shutil.rmtree(self.downloaded / "second")

    def test_a_fault_registers_nothing_and_needs_attention(self):
        register = ("\n_install = Keyed.install\n"
                    "def install(self, runtime):\n    _install(self, runtime)\n"
                    "    runtime.registry.register(OperationDescriptor({!r}, schema(), effect_kind='read', "
                    "supports_signoff=False, scope_kinds={{'global'}}, exposure=EXPOSURE, "
                    "resolve_namespace=lambda ctx, args: 'global', global_capability='read_global_context', "
                    "default_mode='allow', description='x', read=lambda ctx, args, options, uow: {{}}))\n"
                    "Keyed.install = install\n")
        cases = (("\ndef install(self, runtime):\n    raise RuntimeError('boom ' + TEST_TOKEN)\nKeyed.install = install\n",
                  "Its code could not be loaded: RuntimeError."),
                 (register.format("undeclared_probe"),
                  "Its code could not be loaded: the tools it registers are not the tools it declares."),
                 (register.format("settings_get"),
                  "Its code could not be loaded: the tools it registers are not the tools it declares."),
                 ("\nKeyed.install = lambda self, runtime: None\n",
                  "Its code could not be loaded: the tools it registers are not the tools it declares."))
        for addition, finding in cases:
            with self.subTest(finding=finding):
                for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_keyed"]:
                    del sys.modules[name]
                with self.assertLogs("qorqut.extension_registry", logging.WARNING) as logs:
                    operations, path = self.install(addition)
                self.assertNotIn(keyed.TEST_TOKEN, "\n".join(logs.output))
                entry = self.registry.get("keyed")
                self.assertEqual((entry.status, entry.note), ("needs_attention", finding))
                self.assertEqual({descriptor.name for descriptor in operations.installed()}, self.core)
                self.assertFalse(operations.known("keyed_status") or operations.known("undeclared_probe"))
                self.assertEqual((self.registry.code, self.registry.extension_of("keyed_status"),
                                  self.registry.extension_of("settings_get")), ({}, None, None))
                self.assertEqual(sys.path, path)
                self.assertEqual([name for name in sys.modules if name.split(".")[0] == "qorqut_keyed"], [])
                self.assertEqual(self.registry.setup_handler("keyed"), None)
                shutil.rmtree(self.downloaded / "keyed")

    def test_a_tool_qorqbot_already_has_is_refused(self):
        from qorqut import extension_registry
        from qorqut.composition.catalog import builtin_registry
        from qorqut_operations.application import OperationDescriptor
        from qorqut_operations.application.plans import schema
        self.place_keyed()
        found, selection, loaded = self.load()
        self.registry = extension_registry.ExtensionRegistry(found, code=loaded)
        operations = builtin_registry()
        core = OperationDescriptor("keyed_status", schema(), effect_kind="read", supports_signoff=False,
                                   scope_kinds={"global"}, exposure=frozenset({"mcp"}), description="core",
                                   resolve_namespace=lambda ctx, args: "global", global_capability="read_global_context",
                                   read=lambda ctx, args, options, uow: {"core": True})
        operations.register(core)
        runtime = SimpleNamespace(extension_private=lambda ext_id: PrivateFolder(self.paths.instance_root, ext_id),
                                  registry=operations)
        with self.assertLogs("qorqut.extension_registry", logging.WARNING):
            extension_registry.install_code(runtime, self.registry, operations)
        self.assertIs(operations.get("keyed_status"), core)
        self.assertIsNone(self.registry.extension_of("keyed_status"))
        self.assertEqual(self.registry._findings(self.registry._found("keyed")),
                         ("Its code could not be loaded: it declares a tool Qorqbot already has.",))


class FakeService:
    def __init__(self):
        self.events = []

    def start(self):
        self.events.append("start")

    def stop(self, timeout=None):
        self.events.append("stop")


class GatedServiceTest(KeyedCase):
    def setUp(self):
        super().setUp()
        self.place_keyed()
        self.found = self.start()
        self.inner = FakeService()
        self.gate = GatedService("keyed", ServiceDeclaration("keyed_ticker", self.inner, "background", "background"),
                                 self.found, schedule=lambda work: work())
        self.step = self.gate.declaration()

    def status(self, status):
        self.write(lambda uow: self.found.set_status("keyed", status, uow=uow))

    def test_the_declaration_keeps_the_anchors(self):
        self.assertEqual((self.step.name, self.step.service, self.step.start_before, self.step.stop_before),
                         ("keyed_ticker", self.gate, "background", "background"))

    def test_runs_only_while_ready_and_in_effect_for_an_agent(self):
        self.assertFalse(self.gate.running())
        self.step.start(self.step.service)
        # Started by the lifetime, so the barrier resumes it, while the inner service waits.
        self.assertEqual((self.inner.events, self.gate.running()), ([], True))
        self.status("setting_up")
        self.assertEqual(self.inner.events, [])
        self.status("ready")                     # in effect for Ordubashy by ``on_after_setup``
        self.assertEqual(self.inner.events, ["start"])
        self.write(lambda uow: self.found.switch("keyed", ORDUBASHY, False, uow=uow))
        self.assertEqual(self.inner.events[1:], ["stop"])
        worker = "agent-worker"
        self.write(lambda uow: uow.connection.execute(
            "INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES(?,'agent','w','now','now')", (worker,)))
        self.write(lambda uow: uow.connection.execute(
            "INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'now','now')", (worker, worker, "worker", "/w/worker", json.dumps({"role": {"id": "global-worker"}}))))
        self.write(lambda uow: self.found.switch("keyed", worker, True, uow=uow))
        self.assertEqual(self.inner.events[2:], ["start"])
        self.status("needs_attention")
        self.assertEqual(self.inner.events[3:], ["stop"])

    def test_the_barrier_stops_and_resumes_it(self):
        self.status("ready")
        self.step.start(self.step.service)
        proof = self.step.stop(self.step.name, self.step.service, 1)
        self.assertEqual((self.inner.events, proof), (["start", "stop"], stopping.drained("keyed_ticker")))
        # Stopped by the lifetime: changes start nothing.
        self.write(lambda uow: self.found.switch("keyed", APPLIER, False, uow=uow))
        self.status("needs_attention")
        self.status("ready")
        self.assertEqual(self.inner.events, ["start", "stop"])
        self.step.start(self.step.service)
        self.assertEqual(self.inner.events, ["start", "stop", "start"])
        # A dormant step stops with its own proof and touches nothing.
        self.status("not_set_up")
        self.assertEqual(self.step.stop(self.step.name, self.step.service, 1), stopping.drained("keyed_ticker"))
        self.assertEqual(self.inner.events, ["start", "stop", "start", "stop"])

    def barrier(self):
        """The recovery barrier's writer for the step, built as ``Runtime.sync_recovery_writers`` builds it."""
        step = self.step
        return BoundedWriter(step.service, step.name, stop=lambda service, timeout: step.stop(step.name, service, timeout),
                             running=step.running, start=step.start)

    def test_a_dormant_step_comes_back_after_the_real_barrier(self):
        self.step.start(self.step.service)
        writer = self.barrier()
        self.assertEqual(writer.drain(timeout=1).state, "drained")
        writer.resume()
        self.assertEqual(self.inner.events, [])
        self.status("ready")                     # set up after the barrier
        self.assertEqual(self.inner.events, ["start"])
        writer.drain(timeout=1)
        self.assertEqual(self.inner.events, ["start", "stop"])
        writer.resume()
        self.assertEqual(self.inner.events, ["start", "stop", "start"])

    def test_a_failing_start_is_logged_and_tried_again(self):
        self.status("ready")
        failing = [True]

        def start(service):
            if failing[0]:
                raise RuntimeError("no network")
            service.start()
        gate = GatedService("keyed", ServiceDeclaration("keyed_ticker", self.inner, "background", "background",
                                                        start=start), self.found, schedule=lambda work: work())
        step = gate.declaration()
        with self.assertLogs("qorqut.extension_setup", logging.WARNING):
            step.start(step.service)             # Qorqbot's start goes on
        self.assertEqual((self.inner.events, gate._running, step.running(step.service)), ([], False, True))
        failing[0] = False
        self.write(lambda uow: self.found.set_status("keyed", "ready", "Checked again.", uow=uow))
        self.assertEqual(self.inner.events, ["start"])

    def test_a_stop_without_a_drained_proof_still_runs(self):
        proofs = iter(["running", "drained"])
        gate = GatedService("keyed", ServiceDeclaration(
            "keyed_ticker", self.inner, "background", "background",
            stop=lambda name, service, timeout: SimpleNamespace(state=next(proofs))), self.found, schedule=lambda work: work())
        step = gate.declaration()
        step.start(step.service)
        self.status("ready")
        self.status("needs_attention")
        self.assertTrue(gate._running)
        self.status("not_set_up")               # the next check stops it again
        self.assertFalse(gate._running)

    def test_an_inner_service_that_ended_by_itself_is_started_at_the_next_check(self):
        alive = [True]
        gate = GatedService("keyed", ServiceDeclaration("keyed_ticker", self.inner, "background", "background",
                                                        running=lambda service: alive[0]),
                            self.found, schedule=lambda work: work())
        step = gate.declaration()
        step.start(step.service)
        self.status("ready")
        self.assertEqual(self.inner.events, ["start"])
        alive[0] = False
        self.write(lambda uow: self.found.set_status("keyed", "ready", "Checked again.", uow=uow))
        self.assertEqual(self.inner.events, ["start", "start"])

    def test_changing_the_role_of_the_agent_it_is_on_for_stops_it(self):
        gate = GatedService("keyed", ServiceDeclaration("keyed_ticker", self.inner, "background", "background"),
                            self.found, changes=self.feed, schedule=lambda work: work())
        step = gate.declaration()
        step.start(step.service)
        self.status("ready")
        self.assertEqual(self.inner.events, ["start"])
        # The profile write touches no registry row; the change feed reports the agent profiles table.
        self.write(lambda uow: uow.connection.execute(
            "UPDATE agent_profiles SET profile_json=? WHERE agent_id=?",
            (json.dumps({"role": {"id": "learning-applier"}}), ORDUBASHY)))
        self.assertEqual(self.inner.events, ["start", "stop"])

    def test_the_example_ticker_counts_only_while_it_may(self):
        extension = keyed.Keyed(interval=0.01)
        [declaration] = extension.services()
        gate = GatedService("keyed", declaration, self.found, schedule=lambda work: work())
        step = gate.declaration()
        step.start(step.service)
        self.assertFalse(extension.ticker.running())
        self.status("ready")
        self.assertTrue(extension.ticker.running())
        deadline = time.monotonic() + 5
        while extension.ticker.ticks < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(extension.ticker.ticks, 2)
        self.status("needs_attention")
        self.assertTrue(step.running(step.service))         # the lifetime still has the step started
        self.assertFalse(extension.ticker.running())
        counted = extension.ticker.ticks
        time.sleep(0.1)                                     # ten intervals
        self.assertEqual(extension.ticker.ticks, counted)
        self.assertEqual(step.stop(step.name, step.service, 1), stopping.drained("keyed_ticker"))
        self.assertFalse(step.running(step.service))

    def test_the_example_ticker_stop_refuses_while_its_thread_runs(self):
        ticker = keyed.Ticker(0.01)
        ticker.start()
        ticker._thread = SimpleNamespace(join=lambda timeout: None, is_alive=lambda: True)
        with self.assertRaises(TimeoutError):
            stopping.void(lambda service, timeout: service.stop(timeout=timeout))("keyed_ticker", ticker, 0.01)

    def test_the_example_reads_nothing_until_set_up(self):
        extension = keyed.create()
        self.assertIsNone(extension.setup_handler())
        runtime = SimpleNamespace(extension_private=lambda ext_id: PrivateFolder(self.paths.instance_root, ext_id),
                                  registry=SimpleNamespace(register=lambda descriptor: None))
        extension.install(runtime)
        self.assertEqual(extension.status(), {"token_saved": False})
        self.assertEqual(extension.setup_handler().status(), SetupStatus("not_set_up"))
        self.assertFalse((self.paths.instance_root / "private").exists())


class GuideIntroTest(unittest.TestCase):
    """The first paragraph of a set-up guide, for the card of a sign-in or pairing extension: never a heading."""

    def intro(self, text, kind="pairing"):
        registry = SimpleNamespace(plugin_file=lambda extension_id, name: None if text is None else text.encode())
        entry = SimpleNamespace(id="linked", manifest=SimpleNamespace(setup_kind=kind, setup_guide="instructions/setup.md"))
        return extension_connections.guide_intro(registry, entry)

    def test_leading_headings_are_skipped(self):
        self.assertEqual(self.intro("# Setting up\n\nPair it  with\nyour phone.\n\n1. Start."), "Pair it with your phone.")
        self.assertEqual(self.intro("# Setting up\n\n## Before you start\n\nPair it.\n"), "Pair it.")
        self.assertEqual(self.intro("# Setting up\nPair it.\n\nMore."), "Pair it.")

    def test_a_guide_that_starts_with_a_paragraph_gives_that_paragraph(self):
        self.assertEqual(self.intro("Pair it with your phone.\n\n# Later\n\nMore."), "Pair it with your phone.")

    def test_a_guide_with_nothing_but_headings_or_nothing_readable_gives_none(self):
        self.assertIsNone(self.intro("# Setting up\n\n## Before\n"))
        self.assertIsNone(self.intro(""))
        self.assertIsNone(self.intro(None))

    def test_only_the_sign_in_and_pairing_kinds_have_one(self):
        self.assertIsNone(self.intro("Pair it.", kind="key"))
        self.assertEqual(self.intro("Pair it.", kind="sign-in"), "Pair it.")


if __name__ == "__main__":
    unittest.main()
