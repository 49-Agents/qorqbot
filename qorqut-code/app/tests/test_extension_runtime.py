"""The installed extensions in a real runtime: a new instance seeded as ``qorqut.bootstrap.initialize`` seeds one, with
the ``network`` example (no code part) or the ``keyed`` example (a code part set up with a key) in its ``extensions/``
folder, then starts of ``build_runtime``.

The instance is made from an export of this checkout's last commit (``tools/export-unified.py``), which gives the role
and instruction sources; the code that runs is the code being tested. Without a Git checkout the test is skipped."""
import gc
import importlib.util
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from qorqut_operations.contracts import InvocationOptions, Principal, new_id, plain
from qorqut_system import private_files

from qorqut.service.runtime import SERVICES_DO_NOT_FIT

REPOSITORY = Path(__file__).resolve().parents[3]
EXAMPLE = Path(__file__).resolve().parent / "fixtures" / "extension-contract" / "network"
KEYED = Path(__file__).resolve().parent / "fixtures" / "extension-contract" / "keyed"
STATUS_TOOL = "keyed_status"
TEST_TOKEN = "keyed-test-token"


def remove_tree(path):
    """Remove a tree: Windows keeps the read-only mark Git gives the object files of a repository, and a store the
    seeding left open is closed once its last reference has gone."""
    gc.collect()

    def clear(function, name, error):
        os.chmod(name, stat.S_IWRITE)
        function(name)
    shutil.rmtree(path, onexc=clear)


def stop_runtime(runtime):
    """Stop a started runtime, then close the kept data-version connection of every agentic store it holds: Windows
    keeps the file while a handle is open, and the view's catalog keeps one of its own."""
    try:
        runtime.stop()
    finally:
        layers = (getattr(runtime, "agentic_layer", None),
                  getattr(getattr(runtime, "agentic_view", None), "layer", None))
        for layer in {id(layer): layer for layer in layers if layer is not None}.values():
            store = getattr(getattr(layer, "_ctx", None), "store", None)
            connection = getattr(store, "_version_conn", None)
            if store is not None:
                store._version_conn = None
            if connection is not None:
                connection.close()


# Appended to the example: its install also registers a tool on the real registry, past the view it is given.
STRAY = """
_install = Keyed.install


def _stray(self, runtime):
    _install(self, runtime)
    runtime._runtime.registry.register(OperationDescriptor(
        "keyed_stray", schema({"scope": {"const": "global"}}), effect_kind="read", supports_signoff=False,
        scope_kinds={"global"}, exposure=EXPOSURE, resolve_namespace=lambda ctx, args: "global",
        global_capability="read_global_context", default_mode="allow", description="Stray.",
        read=lambda ctx, args, options, uow: {"stray": True}))


Keyed.install = _stray
"""


def _commit():
    try:
        return subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


class RuntimeCase(unittest.TestCase):
    """A new seeded instance with ``FOLDER`` in its ``extensions/`` folder."""
    FOLDER = None
    # The built-in folders a subclass keeps in its starts. The email engine (``mail``) runs whenever it is loaded, so the
    # starts that are not about it leave it out, as they leave out the other built-in extensions that are not under test.
    KEEP = ()

    @classmethod
    def setUpClass(cls):
        if cls.FOLDER is None:
            raise unittest.SkipTest("the base of the runtime tests")
        commit = _commit()
        tool = REPOSITORY / "qorqut-code" / "tools" / "export-unified.py"
        if commit is None or not tool.is_file():
            raise unittest.SkipTest("needs a Git checkout of the repository")
        from qorqut.agentic.installation import initialize_installation, prepare_installation
        from qorqut.bootstrap.initialize import COMPONENT_SOURCES, seed_instance
        from qorqut.extensions import NO_EXTENSIONS
        from qorqut.instance_paths import InstancePaths
        from qorqut.source_snapshot import validate_export

        root = Path(tempfile.mkdtemp()).resolve()
        cls.addClassCleanup(remove_tree, root)
        spec = importlib.util.spec_from_file_location("export_unified", tool)
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        cls.export = root / "export"
        exporter.export(REPOSITORY, commit, cls.export)
        manifest, _ = validate_export(cls.export)
        sources = {item["name"]: item["destination"] for item in manifest["components"]}
        components = {name: (cls.export / sources[source] / sub).resolve()
                      for name, (source, sub) in COMPONENT_SOURCES.items()}
        instance = root / "instance"
        instance.mkdir(mode=0o700)
        cls.paths = InstancePaths(instance, components)
        initialize_installation(cls.paths, prepare_installation(cls.export, ()))
        cls.created = seed_instance(cls.paths, cls.export, NO_EXTENSIONS, "Owner")
        shutil.copytree(cls.FOLDER, cls.paths.installed_extensions / cls.FOLDER.name)
        # The other built-in folders (OpenRouter, Slack, WhatsApp, Google, the email engine, Fastmail and Telegram) are not under
        # test in these starts (their own ``test_*_contract.py`` files start them): taking them out keeps them to the one
        # built-in treg they were written for.
        for name in ("openrouter", "slack", "whatsapp", "google", "mail", "fastmail", "telegram"):
            folder = cls.paths.component("app").parent / "extensions" / name
            if name not in cls.KEEP and folder.is_dir():
                shutil.rmtree(folder)

    def setUp(self):
        # Another test file may have imported treg from this checkout's folder, as the whole suite in one process does.
        # The start must load the export's copy of the built-in extension, so its name and folder are free here.
        import sys
        path = list(sys.path)
        modules = {name: module for name, module in sys.modules.items() if name.split(".")[0] == "qorqut_treg"}
        for name in modules:
            del sys.modules[name]
        own = (REPOSITORY / "qorqut-code" / "extensions" / "treg" / "code").resolve()

        def restore():
            sys.path[:] = path
            for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_treg"]:
                del sys.modules[name]
            sys.modules.update(modules)
        self.addCleanup(restore)
        sys.path[:] = [entry for entry in sys.path if Path(entry).resolve() != own]

    @property
    def treg_code(self):
        """The code folder of the built-in treg extension the export carries, which every start loads."""
        return str((self.paths.component("app").parent / "extensions" / "treg" / "code").resolve())

    def start(self, before=None):
        from qorqut.service.runtime import build_runtime
        runtime = build_runtime(self.export, paths=self.paths, make_tables=True)   # the service's start
        if before is not None:
            before(runtime)
        runtime.start()
        self.addCleanup(stop_runtime, runtime)
        return runtime

    def invoke(self, runtime, operation, args):
        from qorqut.bootstrap.initialize import owner_context
        return runtime.application.invoke(owner_context(self.created["owner_principal_id"]), operation,
                                          {"scope": "global", **args}, InvocationOptions(idempotency_key=new_id()))

    def skills(self, runtime, agent_id):
        config = runtime.resolver.resolve_agent_config(Principal(agent_id, "agent"), include_preparation=False)
        return {item["name"] for item in config.to_dict()["skills"]}

    def composed(self, runtime, agent_id):
        resolver = runtime.resolver
        return resolver._compose(resolver._snapshot(Principal(agent_id, "agent"), None)).to_dict()

    def tools(self, runtime, agent_id):
        return {tool["canonical_operation"] for tool in self.composed(runtime, agent_id)["tools"] if tool["available"]}


class ExtensionRuntimeTest(RuntimeCase):
    FOLDER = EXAMPLE

    def ok(self, result):
        self.assertEqual(result.status, "ok", plain(result.error))
        return plain(result.data)

    def record_types(self, runtime, ordubashy):
        """The example's record type through the real Task operations: listed while the extension is in effect for an
        agent, a record of it made and read back, and once it is off for everyone the record reads as its base type."""
        listed = self.ok(self.invoke(runtime, "tasks_config_get", {}))["record_types"]
        self.assertEqual([(item["id"], item["based_on"], item["extension"]) for item in listed],
                         [("connection", "customer", "network")])
        values = {"met_at": "Lisbon", "closeness": "friendly", "last_contact": "2026-11-20"}
        made = self.ok(self.invoke(runtime, "tasks_create", {"title": "Ayla Demir", "record_type": "connection",
                                                             "fields": values}))["task"]
        task = self.ok(self.invoke(runtime, "tasks_get", {"task_id": made["id"]}))["task"]
        self.assertEqual((task["task_type"], task["record_type"], task["fields"]), ("customer", "connection", values))

        self.ok(self.invoke(runtime, "extensions_switch", {"extension": "network", "agent_id": ordubashy, "on": False}))
        self.assertEqual(self.ok(self.invoke(runtime, "tasks_config_get", {}))["record_types"], [])
        task = self.ok(self.invoke(runtime, "tasks_get", {"task_id": made["id"]}))["task"]
        self.assertEqual((task["task_type"], task["fields"]), ("customer", values))
        refused = self.invoke(runtime, "tasks_create", {"title": "Other", "record_type": "connection"})
        self.assertIn("Unknown record type", plain(refused.error)["message"])
        # The record whose type is off can still be edited; its kept values are not judged again.
        self.ok(self.invoke(runtime, "tasks_update", {"task_id": made["id"], "changes": {"title": "Ayla"}}))

    def test_install_switch_compose_and_removal(self):
        ordubashy, applier = self.created["agents"]["ordubashy"], self.created["agents"]["learning-applier"]
        import sys
        path = list(sys.path)
        runtime = self.start()
        # The network folder has no code part: the built-in treg is the only code part loaded, and the import path is
        # the path before the start plus its code folder.
        self.assertEqual(sys.path, [*path, self.treg_code])
        self.assertEqual(set(runtime.extension_registry.code), {"treg"})
        self.assertEqual(set(runtime.extension_gates), {"treg"})
        # With an extension installed, Ordubashy has the three tools on extensions and the Learning Applier the list.
        from qorqut.extension_operations import TOOLS
        self.assertEqual(self.tools(runtime, ordubashy) & TOOLS, TOOLS)
        self.assertEqual(self.tools(runtime, applier) & TOOLS, {"extensions_list"})
        self.assertIsNotNone(runtime.extension_registry)
        self.assertIs(runtime.resolver.extensions, runtime.extension_registry)
        self.assertTrue((runtime.agentic_layer.root / "plugins" / "network" / "agentic.yaml").is_file())
        subjects = [item["subject"] for item in runtime.agentic_layer.history.log(paths=["plugins/network"])["commits"]]
        self.assertEqual(subjects, ["Install extension network 1.0.0"])
        listed = self.invoke(runtime, "extensions_list", {})
        self.assertEqual(listed.status, "ok", plain(listed.error))
        entries = plain(listed.data)["extensions"]
        self.assertEqual([item["id"] for item in entries], ["treg", "network"])
        entry = next(item for item in entries if item["id"] == "network")
        # The example names no role for after set-up, so it is on for nobody.
        self.assertEqual((entry["id"], entry["status"], entry["agents"]), ("network", "ready", []))
        # The built-in treg is installed by the download and waits for the owner's key: on for nobody yet, and on for
        # Ordubashy once it is set up.
        self.assertEqual((entries[0]["status"], entries[0]["agents"]), ("not_set_up", [ordubashy]))
        self.assertNotIn("qorqut-plugin-network", self.skills(runtime, ordubashy))

        switched = self.invoke(runtime, "extensions_switch", {"extension": "network", "agent_id": ordubashy, "on": True})
        self.assertEqual(switched.status, "ok", plain(switched.error))
        self.assertEqual(plain(switched.data)["session"],
                         "It has no session open, so it gets the change when its session next opens.")
        self.assertIn("qorqut-plugin-network", self.skills(runtime, ordubashy))
        self.assertNotIn("qorqut-plugin-network", self.skills(runtime, applier))
        refused = self.invoke(runtime, "extensions_switch", {"extension": "network", "agent_id": applier, "on": True})
        self.assertEqual(plain(refused.error)["code"], "forbidden")
        self.record_types(runtime, ordubashy)
        # Back on for Ordubashy, so that the removal below changes something for him.
        self.ok(self.invoke(runtime, "extensions_switch", {"extension": "network", "agent_id": ordubashy, "on": True}))
        runtime.stop()

        # The next start with the folder gone forgets the extension and removes its package. Ordubashy's session is
        # open (a fake one): the change found at start is held until Chat has started, then restarts it once.
        shutil.rmtree(self.paths.installed_extensions / "network")
        from qorqut.native_chat import extension_restart
        restarted, held = [], []

        def before(runtime):
            restarts = runtime.extension_restarts
            restarts._start = lambda work: (held.append(restarts._held is not None), work())
            restarts._open = lambda agent_id: agent_id == ordubashy
        fakes = (mock.patch.object(extension_restart.mode, "is_terminal", return_value=False),
                 mock.patch.object(extension_restart.store, "active_profile",
                                   side_effect=lambda connection, agent_id, paths: {"agent_id": agent_id}),
                 mock.patch.object(extension_restart, "restart_session",
                                   side_effect=lambda chat, profile, text, key, after: restarted.append(
                                       (profile["agent_id"], text)) or True))
        for fake in fakes:
            fake.start()
            self.addCleanup(fake.stop)
        sys.path[:] = path          # a new process starts from this path; this one has the first start's treg code
        later = self.start(before)
        self.assertIsNone(later.extension_restarts._held)
        self.assertEqual(held, [False])
        self.assertEqual(restarted, [(ordubashy, extension_restart.NOTICE.format(
            changes="The extension network was removed."))])
        self.assertEqual([item["id"] for item in plain(self.invoke(later, "extensions_list", {}).data)["extensions"]],
                         ["treg"])
        with later.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT count(*) FROM extensions").fetchone()[0], 1)
        self.assertFalse((later.agentic_layer.root / "plugins" / "network").exists())
        self.assertNotIn("qorqut-plugin-network", self.skills(later, ordubashy))

        # Only the built-in treg is installed now, and it is not set up: Ordubashy has the tools on extensions, no
        # agent has treg's four tools, and no agent's configuration carries them in effect.
        from qorqut.extension_operations import TOOLS
        from qorqut_treg.extension import operations as treg_operations
        self.assertEqual(self.tools(later, ordubashy) & TOOLS, TOOLS)
        self.assertEqual(self.tools(later, applier) & TOOLS, {"extensions_list"})
        for agent_id in (ordubashy, applier):
            self.assertFalse(set(treg_operations.NAMES) & self.tools(later, agent_id))
            self.assertNotIn("extensions_in_effect", self.composed(later, agent_id))
        # Without the registry the management tools are listed for no agent, as with no extension at all.
        later.resolver.extensions = later.agentic_view.extensions = None
        for agent_id in (ordubashy, applier):
            self.assertFalse({tool["canonical_operation"] for tool in self.composed(later, agent_id)["tools"]} & TOOLS)
        self.assertEqual(sys.path, [*path, self.treg_code])



class KeyedRuntimeTest(RuntimeCase):
    """The ``keyed`` example end to end: its code is loaded at start and stays dormant until Ordubashy hands its token in
    with ``give`` or the owner types it on the Connections card; then its tool is Ordubashy's and its service runs,
    until the owner disconnects it."""
    FOLDER = KEYED

    def setUp(self):
        import sys
        super().setUp()
        # Another test file may have imported the example from its own folder, as the whole suite in one process does.
        # The start must load the placed copy, so the name and the example's folder are free while this test runs.
        path = list(sys.path)
        modules = {name: module for name, module in sys.modules.items() if name.split(".")[0] == "qorqut_keyed"}
        for name in modules:
            del sys.modules[name]
        sys.path[:] = [entry for entry in sys.path if entry != str(KEYED / "code")]

        def restore():
            sys.path[:] = path
            for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_keyed"]:
                del sys.modules[name]
            sys.modules.update(modules)
        self.addCleanup(restore)

    def owner_client(self, runtime):
        try:
            from starlette.applications import Starlette
            from starlette.routing import Route
            from starlette.testclient import TestClient
        except ImportError:
            self.skipTest("Starlette is not installed")
        from qorqut.transport.http import HTTPAPI
        from types import SimpleNamespace
        owner = self.created["owner_principal_id"]
        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = runtime
        api.compatibility, api.guards = None, ()
        api.authentication = SimpleNamespace(installation_owner=lambda: (SimpleNamespace(id=owner, display_name="Owner"),))
        api.origins = SimpleNamespace(validate=lambda request, mutation=False: None)
        api.statuses, api.owner_routes = {}, {}
        api.route_counters = SimpleNamespace(record=lambda *args, **options: None)

        async def handler(request):
            return await api(request)
        client = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])]))
        self.addCleanup(client.close)
        return client

    def call(self, runtime, agent_id, operation, args=None):
        context = runtime.resolver.invocation_context(Principal(agent_id, "agent"))
        return runtime.application.invoke(context, operation, {"scope": "global", **(args or {})},
                                          InvocationOptions(idempotency_key=new_id()))

    def until(self, check):
        deadline = time.monotonic() + 10
        while not check() and time.monotonic() < deadline:
            time.sleep(0.05)
        return check()

    def test_set_up_on_the_card_then_disconnect(self):
        import sys
        ordubashy, applier = self.created["agents"]["ordubashy"], self.created["agents"]["learning-applier"]
        logs = Logs()
        logging.getLogger().addHandler(logs)
        self.addCleanup(logging.getLogger().removeHandler, logs)
        path = list(sys.path)
        runtime = self.start()
        registry = runtime.extension_registry
        extension = registry.code["keyed"].extension
        self.assertEqual(sys.path, [*path, self.treg_code,
                                    str(self.paths.installed_extensions.resolve() / "keyed" / "code")])
        # Selected, installed and dormant: not set up, the tool is nobody's, the service waits and nothing is saved.
        self.assertIn("keyed", runtime.selection.ids)
        self.assertEqual(registry.get("keyed").status, "not_set_up")
        [gate] = runtime.extension_gates["keyed"]
        self.assertTrue(gate.running())
        self.assertFalse(extension.ticker.running())
        self.assertNotIn(STATUS_TOOL, self.tools(runtime, ordubashy))
        self.assertEqual(plain(self.call(runtime, ordubashy, STATUS_TOOL).error)["code"], "policy_denied")
        self.assertFalse((self.paths.instance_root / "private" / "extensions" / "keyed").exists())

        # Ordubashy starts the set-up and is given the guide from the agentic layer and the field to hand in. The
        # extension is in effect for nobody yet, so its skill and tool are not his; the guide reaches him past that.
        self.assertEqual(registry.on_for(ordubashy), ())
        started = self.call(runtime, ordubashy, "extensions_setup", {"extension": "keyed", "action": "start"})
        self.assertEqual(started.status, "ok", plain(started.error))
        self.assertEqual(plain(started.data)["next"],
                         "Follow the guide. Hand in the values listed in fields with the action give. The owner can "
                         "instead type them on the Keyed card in Settings, under Connections.")
        self.assertEqual(plain(started.data)["guide"], (KEYED / "plugin" / "instructions" / "set-up.md").read_text().strip())
        self.assertEqual(plain(started.data)["fields"], [{"id": "token", "label": "Token", "secret": True}])
        # He hands in a token the check refuses: the check's note and how to hand in again, and the value is kept nowhere.
        wrong = self.call(runtime, ordubashy, "extensions_setup",
                          {"extension": "keyed", "action": "give", "values": {"token": "wrong-token-canary"}})
        self.assertEqual((plain(wrong.data)["extension"]["status"], plain(wrong.data)["next"]),
                         ("needs_attention", "Keyed did not accept this token. Hand in the values again with the action "
                                             "give and a new idempotency_key, or ask the owner to type them on the Keyed "
                                             "card in Settings, under Connections."))
        # The owner types the token on the card.
        client = self.owner_client(runtime)

        def post(body):
            return client.post("/api/root/connections/keyed", content=json.dumps(body),
                               headers={"Content-Type": "application/json"})
        wrong = post({"action": "accept", "values": {"token": "wrong-token-canary"}}).json()
        self.assertEqual((wrong["data"]["status"], wrong["data"]["note"]),
                         ("needs_attention", "Keyed did not accept this token."))
        answer = post({"action": "accept", "values": {"token": TEST_TOKEN}})
        self.assertEqual(answer.headers["cache-control"], "private, no-store")
        entry = answer.json()["data"]
        self.assertEqual(entry["status"], "ready")
        self.assertEqual([(agent["agent_id"], agent["in_effect"]) for agent in entry["agents"]], [(ordubashy, True)])

        # Ready: in effect for Ordubashy by the role default, so the tool is his and not the Learning Applier's.
        self.assertEqual(registry.on_for(ordubashy), ("keyed",))
        self.assertIn(STATUS_TOOL, self.tools(runtime, ordubashy))
        self.assertNotIn(STATUS_TOOL, self.tools(runtime, applier))
        status = self.call(runtime, ordubashy, STATUS_TOOL)
        self.assertEqual((status.status, plain(status.data)), ("ok", {"token_saved": True}))
        self.assertEqual(plain(self.call(runtime, applier, STATUS_TOOL).error)["code"], "policy_denied")
        # The service runs and ticks.
        self.assertTrue(self.until(lambda: extension.ticker.ticks >= 1))

        # The token is in the private file only, which only this user can read.
        saved = self.paths.instance_root / "private" / "extensions" / "keyed" / "setup.json"
        self.assertTrue(private_files.is_private_and_mine(private_files.stat_entry(saved.parent, saved.name)))
        for folder in (saved.parent, saved.parent.parent, saved.parent.parent.parent):
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(folder)))
        self.assertEqual(self.holding(TEST_TOKEN), [saved])
        self.assertEqual(self.holding("wrong-token-canary"), [])
        listed = self.call(runtime, ordubashy, "extensions_list")
        shown = json.dumps([plain(listed.data), plain(status.data), entry, plain(started.data),
                            client.get("/api/root/connections/keyed").json()])
        self.assertNotIn(TEST_TOKEN, shown)
        # Only the owner's dashboard: a bearer token is refused, and a key set-up has no image.
        bearer = client.get("/api/root/connections/keyed", headers={"Authorization": "Bearer x"}).json()
        self.assertEqual(bearer["error"]["code"], "forbidden")
        image = client.get("/api/root/connections/keyed/image")
        self.assertEqual((image.status_code, image.headers["x-content-type-options"]), (404, "nosniff"))

        # Switched off for Ordubashy, the tool is neither listed for him nor callable; switched on again, it is.
        off = post({"action": "switch", "agent_id": ordubashy, "on": False}).json()
        self.assertEqual(off["data"]["agents"][0]["in_effect"], False, off)
        self.assertNotIn(STATUS_TOOL, self.tools(runtime, ordubashy))
        self.assertEqual(plain(self.call(runtime, ordubashy, STATUS_TOOL).error)["code"], "policy_denied")
        post({"action": "switch", "agent_id": ordubashy, "on": True})
        self.assertEqual(self.call(runtime, ordubashy, STATUS_TOOL).status, "ok")

        # Disconnecting hides the tool, refuses its call and stops the service.
        self.assertEqual(post({"action": "disconnect"}).json()["data"]["status"], "not_set_up")
        self.assertNotIn(STATUS_TOOL, self.tools(runtime, ordubashy))
        self.assertEqual(plain(self.call(runtime, ordubashy, STATUS_TOOL).error)["code"], "policy_denied")
        self.assertTrue(self.until(lambda: not extension.ticker.running()))
        self.assertEqual(self.holding(TEST_TOKEN), [])

        # Ordubashy hands the token in himself: ready, and the token is in the private file only, in no table of the
        # store, no other file of the instance and no log line.
        given = self.call(runtime, ordubashy, "extensions_setup",
                          {"extension": "keyed", "action": "give", "values": {"token": TEST_TOKEN}})
        self.assertEqual((given.status, plain(given.data)["next"]), ("ok", "Keyed is set up."), plain(given.error))
        self.assertEqual(registry.get("keyed").status, "ready")
        self.assertIn(STATUS_TOOL, self.tools(runtime, ordubashy))
        status = self.call(runtime, ordubashy, "extensions_setup", {"extension": "keyed", "action": "status"})
        self.assertFalse({"guide", "fields"} & set(plain(status.data)))
        self.assertEqual(self.holding(TEST_TOKEN), [saved])
        with runtime.database.read() as uow:
            tables = [row[0] for row in uow.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                rows = [tuple(row) for row in uow.connection.execute(f'SELECT * FROM "{table}"')]
                for value in (TEST_TOKEN, "wrong-token-canary"):
                    self.assertFalse([row for row in rows if any(value.encode() in item if isinstance(item, bytes)
                                                                 else value in str(item) for item in row)], table)
        self.assertNotIn(TEST_TOKEN, json.dumps([plain(given.to_dict()), plain(status.to_dict())]))
        self.assertEqual(post({"action": "disconnect"}).json()["data"]["status"], "not_set_up")
        self.assertEqual(self.holding(TEST_TOKEN), [])
        runtime.stop()
        self.assertFalse(any(TEST_TOKEN in line or "wrong-token-canary" in line for line in logs.lines))

        # An install that reaches the real registry past the view registers a tool outside the gate's sight: the
        # extension is refused, Qorqbot starts, and the stray tool is routed to it, so no agent has it or can call it.
        code = self.paths.installed_extensions / "keyed" / "code" / "qorqut_keyed" / "extension.py"
        original = code.read_text()
        code.write_text(original + STRAY)
        later = self.restart(path)
        entry = later.extension_registry.get("keyed")
        self.assertEqual((entry.status, entry.note),
                         ("needs_attention", "Its code could not be loaded: it registers tools outside its install."))
        self.assertEqual(later.extension_registry.extension_of("keyed_stray"), "keyed")
        for agent_id in (ordubashy, applier):
            self.assertNotIn("keyed_stray", self.tools(later, agent_id))
            self.assertEqual(plain(self.call(later, agent_id, "keyed_stray").error)["code"], "policy_denied")
        self.assertFalse(later.registry.known(STATUS_TOOL))
        self.assertEqual(set(later.extension_registry.code), {"treg"})
        self.assertEqual(later.extension_gates, {"treg": (), "keyed": ()})
        self.assertEqual(sys.path, [*path, self.treg_code])
        self.assertEqual([name for name in sys.modules if name.split(".")[0] == "qorqut_keyed"], [])
        self.assertIn("extensions_list", self.tools(later, ordubashy))
        later.stop()

        # A service whose name is taken by a step of Qorqbot leaves Qorqbot starting and the extension needing attention.
        code.write_text(original.replace('ServiceDeclaration("keyed_ticker"', 'ServiceDeclaration("background"'))
        later = self.restart(path)
        entry = later.extension_registry.get("keyed")
        self.assertEqual((entry.status, entry.note), ("needs_attention", SERVICES_DO_NOT_FIT))
        self.assertEqual(later.extension_gates, {"treg": (), "keyed": ()})
        # Its tool was registered before its services were checked; it stays routed to it, so nobody has it.
        self.assertEqual(later.extension_registry.extension_of(STATUS_TOOL), "keyed")
        self.assertNotIn(STATUS_TOOL, self.tools(later, ordubashy))
        self.assertEqual(plain(self.call(later, ordubashy, STATUS_TOOL).error)["code"], "policy_denied")
        later.stop()

    def restart(self, path):
        import sys
        for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_keyed"]:
            del sys.modules[name]
        sys.path[:] = path
        return self.start()

    def holding(self, value):
        """Every file of the instance holding ``value``, leaving out the extension's own folder (its code names the
        test token)."""
        own = self.paths.installed_extensions / "keyed"
        return sorted(path for path in self.paths.instance_root.rglob("*")
                      if path.is_file() and not path.is_symlink() and not path.is_relative_to(own)
                      and value.encode() in path.read_bytes())


class Logs(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


if __name__ == "__main__":
    unittest.main()
