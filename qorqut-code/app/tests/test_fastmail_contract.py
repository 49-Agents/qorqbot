"""The Fastmail folder as Qorqbot loads it under the extension contract: found as a built-in extension and passing the checker, the
status its set-up reports from the files of its private folder alone, the mail account and the calendar provider that count only
while it is ready, the card, the agents it is on for, and the whole way from a fresh installation to a search and a send proposal
through the email engine. Nothing is contacted: Fastmail and the email engine are stand-ins (``httpx.MockTransport`` and small
objects), the ``mail`` extension the folder requires is a minimal stand-in folder, and every value is synthetic."""
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace as NS
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut import extension_connections, extension_contract as contract, extension_registry as registry
from qorqut.bootstrap import fastmail_carry_over, google_carry_over
from qorqut.agentic.installation import IDENTITY
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.catalog.packages import validate_policy
from qorqut.composition.policy import resolve_operation_policy
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import ExtensionSetups
from qorqut.extensions import NO_EXTENSIONS
from qorqut.mail_engine import supervisor
from qorqut_agentic import AgenticLayer
from qorqut_operations.background import ProgramRegistry
from qorqut_operations.background.authority import BackgroundAuthority
from qorqut_operations.contracts import DomainError, InvocationOptions, PolicyDecision, new_id, plain

from private_thread_runtime import build_runtime
from test_extension_registry import Case
from test_fastmail_support import ACCOUNT, ADDRESS, CAPABILITIES, CODE, IDENTITY as SENDER, JMAP, TOKEN, FakeEngine, FakeFastmail, path, routes, session
from test_fastmail_setup import FakeRuntimeHost

FOLDER = CODE.parent
TOOLS = ("fastmail_capabilities_get", "fastmail_identities_list", "fastmail_folders_list", "fastmail_messages_search",
         "fastmail_message_get", "fastmail_thread_get", "fastmail_attachment_get", "fastmail_receipt_get", "fastmail_message_update",
         "fastmail_message_delete", "fastmail_folder_create", "fastmail_folder_update", "fastmail_folder_delete",
         "fastmail_draft_create", "fastmail_draft_update", "fastmail_vacation_set", "fastmail_masked_email_set", "fastmail_send",
         "fastmail_reply", "fastmail_forward")
SENDS = ("fastmail_send", "fastmail_reply", "fastmail_forward")
MUTATIONS = tuple(name for name in TOOLS if name in __import__("qorqut_fastmail.operations", fromlist=["x"]).MUTATIONS)
COMPOSE = {"account_id": ACCOUNT, "identity_id": "me", "from_address": ADDRESS, "to": ["friend@example.org"], "subject": "Hello",
           "body": "Hi there"}
# A stand-in for the built-in package ``mail``: only enough of it for Fastmail's ``requires.extensions`` to be met.
MAIL_MANIFEST = """contract: 1
id: mail
name: Email engine
summary: The email engine every installation runs.
version: 1.0.0
delivery: built-in
platforms: [linux, mac, windows]
requires:
  qorqbot: ">=1.7.0"
code:
  factory: qorqut_mail.extension:create
setup:
  kind: none
agents:
  allowed: [ordubashy]
"""
MAIL_PROJECT = """[project]
name = "qorqut-mail"
version = "1.0.0"
requires-python = ">=3.12"
dependencies = ["qorqut-core==1.3.0.dev0"]
"""
MAIL_CODE = """from qorqut.extensions import Extension


class Mail(Extension):
    id = "mail"


def create(config=None):
    return Mail()
"""


def another_package_is_installed() -> bool:
    """Whether a ``qorqut_fastmail`` outside the folder is on the interpreter's own path (a stale installed copy). The
    checker loads the folder in a fresh interpreter, which would then meet that copy first."""
    done = subprocess.run([sys.executable, "-I", "-B", "-c", "import importlib.util as u, sys; sys.exit(0 if u.find_spec('qorqut_fastmail') is None else 1)"])
    return done.returncode != 0


def folder_first(case, code):
    """What a runtime prepared now looks like to a start: ``code`` is where ``qorqut_fastmail`` comes from. The repository's own
    folder, which other test modules imported from, is taken off the path meanwhile, and the path and the modules are put
    back after."""
    path_, modules = list(sys.path), {name: module for name, module in sys.modules.items() if name.split(".")[0] == "qorqut_fastmail"}
    for name in modules:
        del sys.modules[name]
    sys.path[:] = [str(code), *(entry for entry in sys.path if entry != str(CODE))]

    def restore():
        sys.path[:] = path_
        for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_fastmail"]:
            del sys.modules[name]
        sys.modules.update(modules)
    case.addCleanup(restore)
    importlib.invalidate_caches()


class Folder(Case):
    @unittest.skipIf(another_package_is_installed(), "another qorqut_fastmail is installed in this interpreter; the checker would meet it first")
    def test_the_folder_passes_the_checker_with_its_code_loaded(self):
        copy = self.root / "copied" / "fastmail"
        shutil.copytree(FOLDER, copy, ignore=shutil.ignore_patterns("__pycache__"))
        folder_first(self, copy / "code")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = contract.main(["--load", str(copy)])
        lines = [line for line in output.getvalue().splitlines() if line != contract.NAMES_NOT_CHECKED]
        self.assertEqual((status, len(lines)), (0, 1), lines)            # the one summary line: no rule is broken
        self.assertTrue(lines[0].startswith("Contract rules checked:"), lines)
        self.assertEqual(contract.check_folder(copy), [])

    def test_the_manifest_says_what_the_handoff_decided(self):
        manifest = contract.load_manifest(FOLDER)
        self.assertEqual((manifest.id, manifest.delivery, manifest.platforms), ("fastmail", "built-in", ("linux", "mac", "windows")))
        self.assertEqual(manifest.requires_qorqbot, contract.load_manifest(FOLDER.parent / "treg").requires_qorqbot)
        self.assertEqual(manifest.requires_extensions, ("mail",))
        self.assertEqual(manifest.factory, "qorqut_fastmail.extension:create")
        self.assertEqual((manifest.setup_kind, manifest.setup_sign_in, [(item.id, item.label, item.secret) for item in manifest.setup_fields]),
                         ("key", False, [("api_token", "Fastmail API token", True)]))
        self.assertEqual(manifest.setup_tools, ())
        self.assertEqual((manifest.agents_allowed, manifest.agents_on_after_setup), (("ordubashy", "session"), ("ordubashy",)))
        self.assertTrue((FOLDER / "plugin" / manifest.setup_guide).is_file())

    def test_the_folder_holds_the_contract_files_and_none_of_the_old_ones(self):
        for name in ("README.md", "LICENSE", "RELEASE-LICENSES.json", "docs/OPERATIONS.md", "docs/CALENDAR.md", "docs/LEGACY-MAIL.md",
                     "code/pyproject.toml", "plugin/skills/fastmail/SKILL.md", "plugin/instructions/setup.md", "extension.yaml",
                     "code/qorqut_fastmail/extension.py", "code/qorqut_fastmail/setup.py", "code/qorqut_fastmail/store.py",
                     "code/qorqut_fastmail/client.py", "code/qorqut_fastmail/resources/index.json", "code/qorqut_fastmail/assets/fastmail.js",
                     "code/qorqut_fastmail/assets/fastmail.css", "code/qorqut_fastmail/calendar.py"):
            self.assertTrue((FOLDER / name).exists(), name)
        self.assertTrue((FOLDER / "LICENSES").is_dir())
        for name in ("qorqut_fastmail", "pyproject.toml", "constraints.txt", "code/constraints.txt", "code/qorqut_fastmail/config.py",
                     "code/qorqut_fastmail/arrivals.py"):
            self.assertFalse((FOLDER / name).exists(), name)
        self.assertFalse((FOLDER.parent.parent.parent / "extensions" / "qorqut-fastmail").exists())

    def test_the_plugin_skill_covers_every_tool(self):
        text_ = (FOLDER / "plugin" / "skills" / "fastmail" / "SKILL.md").read_text()
        front = text_.split("---")[1]
        self.assertIn("name: qorqut-plugin-fastmail", front)
        self.assertIn("description:", front)
        read_for = next(line for line in front.splitlines() if line.startswith("read_for:"))
        self.assertLessEqual(len(read_for), 160 + len("read_for: "))
        self.assertIn("fastmail_*", read_for)
        for name in TOOLS:
            self.assertTrue(name.startswith("fastmail_"))
        for old in ("optional Fastmail package", "installed and selected"):
            self.assertNotIn(old, text_)
        for name in ("fastmail_send", "fastmail_receipt_get", "fastmail_capabilities_get", "expected_state"):
            self.assertIn(name, text_)

    def test_the_guide_opens_with_one_paragraph_and_tells_ordubashy_to_hand_the_token_in(self):
        guide = (FOLDER / "plugin" / "instructions" / "setup.md").read_text()
        first = guide.strip().split("\n\n")[0]
        self.assertTrue(first and not first.startswith("#"), "the first paragraph is plain text, not a heading")
        self.assertIn("Ordubashy", first)
        self.assertLess(len(first), 600)
        for word in ("extensions_setup", "give", "api_token", "read-only", "Never repeat the token"):
            self.assertIn(word, guide)

    def test_nothing_machine_specific_is_in_a_text_file_of_the_folder(self):
        """No path of a user's computer and no real address (only the reserved example domains) in what the folder ships."""
        pattern = re.compile(r"/home/|/Users/|[A-Za-z0-9._-]+@(?!example\.|[A-Za-z0-9.-]*\.(?:example|test|invalid)\b)[A-Za-z0-9.-]+\.[a-z]{2,}")
        for file in sorted(FOLDER.rglob("*")):
            if file.is_file() and "__pycache__" not in file.parts and file.suffix in {".py", ".md", ".yaml", ".json", ".toml", ".js", ".css", ".txt"} \
                    and "LICENSES" not in file.parts and file.name not in {"LICENSE", "RELEASE-LICENSES.json"}:
                found = pattern.findall(file.read_text(errors="replace"))
                self.assertEqual(found, [], str(file.relative_to(FOLDER)))

    def test_the_package_takes_no_engine_url_or_token_file_of_its_own_except_for_papers_routes(self):
        """The mail tools talk to the built-in engine only; the one place the old names live is the optional file of Paper's route
        client (``external.py``), and the extension's ``route_client()``."""
        allowed = {"external.py": {"engine_url", "admin_token_file", "route_client", "route_change"}, "extension.py": {"route_client", "route_change"},
                   "setup.py": set()}
        for file in sorted((FOLDER / "code").rglob("*.py")):
            text_ = file.read_text()
            for old in ("engine_url", "admin_token_file", "route_client", "route_change", "mail_arrival_sources"):
                if old not in allowed.get(file.name, set()):
                    self.assertNotIn(old, text_, f"{file.name}: {old}")


class FastmailCase(Case):
    """A real store, agentic layer and registry with the real Fastmail folder as a built-in extension (and a stand-in ``mail``
    folder beside it), and the real hooks it installs on a real operation registry. ``start`` is one start of the installation."""
    with_mail = True

    def setUp(self):
        super().setUp()
        shutil.copytree(FOLDER, self.built_in / "fastmail", ignore=shutil.ignore_patterns("__pycache__"))
        if self.with_mail:
            (self.built_in / "mail").mkdir(parents=True)
            (self.built_in / "mail" / "extension.yaml").write_text(MAIL_MANIFEST)
            (self.built_in / "mail" / "README.md").write_text("A stand-in for the email engine's own package.\n")
            (self.built_in / "mail" / "code" / "qorqut_mail").mkdir(parents=True)
            (self.built_in / "mail" / "code" / "pyproject.toml").write_text(MAIL_PROJECT)
            (self.built_in / "mail" / "code" / "qorqut_mail" / "__init__.py").write_text("")
            (self.built_in / "mail" / "code" / "qorqut_mail" / "extension.py").write_text(MAIL_CODE)
        folder_first(self, self.built_in / "fastmail" / "code")

        def forget_mail():
            # The stand-in's code is loaded from this test's folder: the next test loads its own.
            for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_mail"]:
                del sys.modules[name]
        forget_mail()
        self.addCleanup(forget_mail)
        self.instance = self.paths.instance_root
        self.instance.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(self.instance, 0o700)
        self.engine, self.fastmail = FakeEngine(routes()), FakeFastmail()
        self.host = FakeRuntimeHost(self.engine)
        self.folder = PrivateFolder(self.instance, "fastmail")

    def start(self):
        self.base = build_runtime(self.root)
        self.addCleanup(self.base.database.close)
        layer = AgenticLayer.initialize(self.root / "agentic", self.root / "agentic-state", git_user=IDENTITY,
                                        attribution_source="host_authenticated")
        found = self.discover(selected=())
        self.found_at_start = found
        found, self.selection, loaded = registry.load_code(found, NO_EXTENSIONS)
        self.extension = loaded["fastmail"].extension if "fastmail" in loaded else None
        if self.extension is not None:
            self.extension._engine, self.extension._transport = self.engine, self.fastmail.transport()
            self.extension.host_factory = lambda runtime: self.host
        self.found = registry.ExtensionRegistry(found, changes=self.base.database.assembly.change_publisher, code=loaded)
        self.found.sync(self.base.database, layer)
        self.programs = ProgramRegistry()
        self.contact_sources = {}
        profile = NS(data={"role": {"id": "ordubashy"}, "status": "active"}, scope=NS(kind="ecosystem"))
        runtime = NS(paths=NS(instance_root=self.instance), database=self.base.database, application=self.base.application,
                     programs=self.programs, resolver=NS(profile=lambda principal, connection=None: (profile, None)), native_chat=None,
                     contact_times=NS(provide=self.contact_sources.__setitem__),
                     extension_private=lambda ext_id: PrivateFolder(self.instance, ext_id))
        registry.install_code(runtime, self.found, self.base.application.registry)
        self.programs.freeze()
        self.authority = BackgroundAuthority(self.base.database, self.programs)
        self.setups = ExtensionSetups(self.found, self.found.setup_handler)
        runtime.extension_setups = self.setups
        self.setups.kept_new()                  # what the runtime does after it recorded the extensions at start
        self.selection.bind_readiness(self.found.contributes)
        self.layer = layer

    def entry(self):
        return self.found.get("fastmail")

    def status(self):
        return self.entry().status

    def files(self):
        return sorted(path_.name for path_ in self.folder.path.iterdir()) if self.folder.path.exists() else []

    def agent(self, **changes):
        from dataclasses import replace
        return replace(self.base.coordinator, global_capabilities=frozenset({"manage_fastmail"}), **changes)

    def hand_in(self, token=TOKEN):
        return self.setups.accept("fastmail", {"api_token": token})


class FreshTest(FastmailCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_the_folder_is_found_as_built_in_and_is_not_set_up_and_nothing_was_read_or_written_for_it(self):
        entry = self.entry()
        self.assertEqual((entry.delivery, entry.status, entry.name, entry.refused_findings), ("built-in", "not_set_up", "Fastmail", ()))
        self.assertEqual(self.found.loaded, frozenset({"fastmail", "mail"}))
        self.assertFalse((self.instance / "private/extensions/fastmail").exists())
        self.assertEqual((self.engine.calls, self.engine.put, self.engine.deleted, self.fastmail.seen), ([], [], [], []))
        self.assertEqual(self.host.events, [])

    def test_the_tools_are_registered_by_the_install_and_own_their_prefix(self):
        self.assertEqual(len(TOOLS), 20)
        for name in TOOLS:
            self.assertEqual(self.found.extension_of(name), "fastmail", name)
            self.assertTrue(self.base.application.registry.known(name), name)
        declared = {entry.name for contribution in self.extension.catalog() for entry in contribution.entries}
        self.assertEqual(declared, set(TOOLS))

    def test_the_program_is_registered_and_the_durable_program_rechecks_authority_through_the_application(self):
        self.assertEqual([item.id for item in self.programs], ["fastmail.account_mutation"])
        self.assertIs(self.base.application.fastmail, self.extension.operations)
        self.assertIs(self.extension.program.provider, self.extension)

    def test_what_the_extension_gives_the_host_reaches_the_registry_after_a_successful_install(self):
        registry_ = self.base.application.registry
        self.assertIn("manage_fastmail", registry_.extension_global_capabilities)
        self.assertEqual(set(registry_.extension_policy_rules) & set(TOOLS), set(SENDS))
        self.assertTrue(set(SENDS) <= set(registry_.extension_global_discovery))
        self.assertEqual({name for name in registry_.extension_operation_guidance if name in TOOLS}, set())
        self.assertEqual(list(self.contact_sources), ["fastmail"])

    def test_the_members_follow_the_contract(self):
        extension = self.extension
        self.assertEqual(extension.global_capabilities(), ("manage_fastmail",))
        self.assertEqual(sorted(extension.error_statuses()), ["fastmail_account_mismatch", "fastmail_request_conflict",
                                                              "fastmail_sender_identity_denied"])
        self.assertEqual(len(extension.owner_routes()), 4)
        self.assertEqual(sorted(key[1][-1] for key in self.selection.routes()[0] if key[1][:3] == ("root", "extensions", "fastmail")),
                         ["fastmail_capabilities_get", "fastmail_message_get", "fastmail_thread_get", "file"])
        self.assertIsNotNone(extension.assets())

    def test_the_card_is_drawn_from_the_manifest_with_one_secret_field(self):
        with self.base.database.read() as uow:
            [card] = [item for item in extension_connections.items(self.found, uow.connection) if item["id"] == "fastmail"]
        self.assertEqual((card["id"], card["kind"], card["status"], card["can_set_up"]), ("fastmail", "contract", "not_set_up", True))
        self.assertEqual(card["setup"]["kind"], "key")
        self.assertEqual([(item["id"], item["secret"]) for item in card["setup"]["fields"]], [("api_token", True)])
        self.assertEqual({row["role"]: row["on"] for row in card["agents"]}, {"ordubashy": True, "session": False})

    def test_nothing_of_fastmail_counts_while_it_is_not_set_up(self):
        self.assertEqual(self.selection.mail_accounts(), ())
        self.assertNotIn("fastmail", self.selection.calendar_providers)
        self.assertNotIn("fastmail", self.selection.calendar_sends_invitations)
        self.assertEqual(self.selection.mail_arrival_sources, ())

    def test_creating_the_extension_reads_nothing_and_takes_no_configuration(self):
        from qorqut_fastmail.extension import create
        self.assertEqual(create().id, "fastmail")
        self.assertEqual(create(None).id, "fastmail")
        for bad in ({"engine_url": "http://127.0.0.1:8787", "admin_token_file": "/x"}, "x", [1]):
            with self.assertRaises(DomainError) as caught:
                create(bad)
            self.assertEqual(caught.exception.code, "invalid_installation")


class CalendarWhileNotSetUpTest(FastmailCase):
    def test_a_calendar_login_alone_does_not_make_fastmail_ready_and_the_connection_type_is_not_offered_until_it_is(self):
        from qorqut.calendar.operations import CalendarOperations
        self.start()
        calendar = self.instance / "config/calendar.json"
        calendar.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        calendar.write_text(json.dumps({"connections": {"work": {"provider": "fastmail", "username": "owner@example.test",
                                                                 "app_password": "fake-app-password-0001"}}}))
        os.chmod(calendar, 0o600)
        runtime = NS(workspace=self.instance, registry=NS(register=lambda descriptor: None))
        with mock.patch.dict(os.environ, {"QORQUT_CALENDAR_CONFIG": str(calendar)}):
            operations = CalendarOperations(runtime, providers=self.selection.calendar_providers,
                                            connections=self.selection.calendar_connections)
            with self.assertRaises(DomainError) as caught:
                operations.provider("work")
        self.assertEqual(caught.exception.code, "provider_unavailable")
        self.assertEqual(self.status(), "not_set_up")


class WithoutMailTest(FastmailCase):
    with_mail = False

    def test_without_the_email_engines_package_fastmail_is_unsupported_and_says_why(self):
        self.start()
        self.assertEqual(self.status(), "unsupported")
        self.assertIn("'mail'", self.entry().note)
        self.assertIn("not installed", self.entry().note)


class HandInTest(FastmailCase):
    """A fresh installation: Ordubashy hands the token in, Fastmail is ready, and a search and a send proposal go through the engine."""

    def setUp(self):
        super().setUp()
        self.start()
        self.engine.routes[("GET", path("metadata"))] = {**CAPABILITIES, "identities": [SENDER]}

    def test_a_token_handed_in_makes_fastmail_ready_and_gives_the_engine_its_account(self):
        entry = self.hand_in()
        self.assertEqual(entry.status, "ready")
        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.files(), ["connection.json", "setup.json"])
        self.assertEqual(self.selection.mail_accounts(),
                         ({"kind": "fastmail", "account_id": ACCOUNT, "api_token": TOKEN},))
        self.assertIn("fastmail", self.selection.calendar_providers)
        self.assertIsNone(self.selection.calendar_sends_invitations["fastmail"])
        self.assertEqual(self.engine.put, [{"kind": "fastmail", "account_id": ACCOUNT, "api_token": TOKEN}])
        self.assertEqual((self.host.reactivated, self.host.grants), ([True], [self.host.agent]))
        self.assertTrue(self.found.is_on("fastmail", self.base.coordinator.principal_id))
        self.assertFalse(self.found.is_on("fastmail", self.base.worker.principal_id))

    def test_the_card_never_shows_the_token(self):
        self.hand_in()
        with self.base.database.read() as uow:
            [card] = [item for item in extension_connections.items(self.found, uow.connection) if item["id"] == "fastmail"]
        self.assertEqual(card["status"], "ready")
        self.assertNotIn(TOKEN, json.dumps(card, default=str))

    def test_the_engines_own_hand_over_asks_for_the_account_after_every_start_of_the_engine(self):
        self.hand_in()
        held, calls = [], []

        class Stand:
            def __init__(self, paths, transport=None):
                pass

            def accounts(self):
                return [{"account_id": item["account_id"]} for item in held]

            def put_account(self, account):
                calls.append(dict(account))
                held.append(dict(account))
        engine = supervisor.MailEngine(NS(instance_root=self.instance), self.selection, command=["unused"])
        with mock.patch.object(supervisor, "Engine", Stand):
            engine._hand_over()                              # the engine's first start
            engine._hand_over(missing_only=True)            # the next reconcile pass: the engine has it
            held.clear()
            engine._hand_over()                              # the engine restarted and holds nothing
        self.assertEqual(calls, [{"kind": "fastmail", "account_id": ACCOUNT, "api_token": TOKEN}] * 2)

    def invoke(self, context, name, arguments=None):
        return self.base.application.invoke(context, name, arguments or {}, InvocationOptions(idempotency_key=new_id()))

    def granted(self):
        """What accepting the token leaves behind (the host is faked here): the program's worker and the owner's grant in
        Ordubashy's stored profile."""
        with self.base.database.transaction() as uow:
            self.authority.register_workers(uow)
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.scope.global_capabilities',"
                                   "json('[\"read_global_context\",\"manage_fastmail\"]')) WHERE agent_id=?",
                                   (self.base.coordinator.principal_id,))

    def test_a_search_and_a_send_proposal_go_through_the_engine_standing_in_for_fastmail(self):
        self.hand_in()
        self.granted()
        self.base.application.policy = FastmailPolicy(self)
        found = self.invoke(self.agent(), "fastmail_messages_search", {"q": "booking"})
        self.assertEqual((found.status, plain(found.data)["ids"]), ("ok", ["m1"]))
        self.assertEqual([call[:2] for call in self.engine.calls], [("GET", path("metadata")), ("GET", path("messages"))])
        sent = self.invoke(self.agent(), "fastmail_send", COMPOSE)
        self.assertEqual(sent.status, "signoff_required", plain(sent.error))
        self.assertEqual(self.engine.posts(), [], "a proposal posts nothing: only the owner's approval queues the job")
        self.assertEqual(self.host.reactivated, [True])

    def test_a_read_only_agent_can_search_and_cannot_change_anything(self):
        self.hand_in()
        self.granted()
        deny = {name: "deny" for name in MUTATIONS}
        self.base.application.policy = FastmailPolicy(self, overrides=deny)
        self.assertEqual(self.invoke(self.agent(), "fastmail_messages_search", {"q": "x"}).status, "ok")
        self.assertEqual(self.invoke(self.agent(), "fastmail_capabilities_get").status, "ok")
        for name, arguments in (("fastmail_message_update", {"account_id": ACCOUNT, "message_id": "m1", "seen": True, "expected_state": "s1"}),
                                ("fastmail_folder_create", {"account_id": ACCOUNT, "name": "Receipts"}), ("fastmail_send", COMPOSE)):
            answer = self.invoke(self.agent(), name, arguments)
            self.assertEqual(answer.status, "error", name)
            self.assertEqual(plain(answer.error)["code"], "policy_denied", name)
        self.assertEqual(self.engine.posts(), [])
        validate_policy(deny, self.base.application.registry)             # a profile that holds those settings is valid

    def test_an_agent_without_the_capability_gets_nothing(self):
        self.hand_in()
        self.base.application.policy = FastmailPolicy(self)
        answer = self.invoke(self.base.coordinator, "fastmail_messages_search", {"q": "x"})
        self.assertEqual((answer.status, plain(answer.error)["code"]), ("error", "forbidden"))

    def test_a_pending_approved_send_queued_before_the_conversion_completes_once_through_the_installed_extension(self):
        from test_fastmail_program import JOB, Control, Events
        self.hand_in()
        control = Control(Events(), account=JMAP)
        self.extension.program._authorize = lambda *arguments: None
        self.engine.routes[("POST", path("actions"))] = lambda params, body: control.receipt()
        self.engine.routes[("GET", path(f"actions/{JOB}"))] = control.receipt()
        first = self.extension.program.run(control, control.args)
        again = self.extension.program.run(control, control.args)
        self.assertEqual((first.data["receipt"]["state"], again.data["receipt"]["state"]), ("completed", "completed"))
        self.assertEqual(len(self.engine.posts()), 1)
        self.assertEqual(self.engine.posts()[0][3]["account_id"], ACCOUNT)

    def test_a_token_fastmail_refuses_leaves_it_not_set_up_and_a_ready_one_as_it_was(self):
        self.fastmail.status = 401
        entry = self.hand_in("fake-fastmail-token-0009-abcdefghijklmnop")
        self.assertEqual((entry.status, self.files()), ("needs_attention", []))
        self.assertNotIn("fake-fastmail-token-0009", entry.note)
        self.fastmail.status = 200
        self.hand_in()
        self.fastmail.status = 401
        with self.assertRaises(DomainError) as caught:
            self.setups.accept("fastmail", {"api_token": "fake-fastmail-token-0009-abcdefghijklmnop"}, keep_ready=True)
        self.assertEqual(caught.exception.code, "extension_key_refused")
        self.assertEqual((self.status(), self.selection.mail_accounts()[0]["api_token"]), ("ready", TOKEN))

    def test_a_status_that_stops_being_ready_stops_the_account_and_the_calendar_counting(self):
        self.hand_in()
        with self.base.database.transaction() as uow:
            self.found.set_status("fastmail", "needs_attention", "A note.", uow=uow)
        self.assertEqual(self.selection.mail_accounts(), ())
        self.assertNotIn("fastmail", self.selection.calendar_providers)

    def test_disconnecting_removes_the_token_and_everything_that_counted(self):
        self.hand_in()
        entry = self.setups.disconnect("fastmail")
        self.assertEqual(entry.status, "not_set_up")
        self.assertEqual(self.files(), [])
        self.assertEqual(self.selection.mail_accounts(), ())
        self.assertNotIn("fastmail", self.selection.calendar_providers)
        self.assertEqual((self.engine.deleted, self.host.revokes, self.host.retired), ([ACCOUNT], [self.host.agent], 1))


class ConnectedBeforeStartTest(FastmailCase):
    """An installation whose files are already there (a connection made before this start, or kept over a removal)."""

    def setUp(self):
        super().setUp()
        self.folder.write("setup.json", json.dumps({"api_token": TOKEN}).encode())
        self.folder.write("connection.json", json.dumps({"address": ADDRESS, "jmap_account_id": JMAP}).encode())
        self.start()

    def test_it_opens_ready_without_asking_fastmail_or_the_engine_and_the_account_counts(self):
        self.assertEqual(self.status(), "ready")
        self.assertEqual((self.fastmail.seen, self.engine.calls, self.engine.put, self.host.events), ([], [], [], []))
        self.assertEqual(self.selection.mail_accounts(), ({"kind": "fastmail", "account_id": ACCOUNT, "api_token": TOKEN},))
        self.assertIn("fastmail", self.selection.calendar_providers)
        self.assertTrue(self.found.is_on("fastmail", self.base.coordinator.principal_id))

    def test_the_calendar_keeps_reading_the_login_from_the_owners_calendar_file_and_needs_no_engine(self):
        from qorqut.calendar.operations import CalendarOperations
        calendar = self.instance / "config/calendar.json"
        calendar.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        calendar.write_text(json.dumps({"connections": {"work": {"provider": "fastmail", "username": "owner@example.test",
                                                                 "app_password": "fake-app-password-0001"}}}))
        os.chmod(calendar, 0o600)
        runtime = NS(workspace=self.instance, registry=NS(register=lambda descriptor: None))
        with mock.patch.dict(os.environ, {"QORQUT_CALENDAR_CONFIG": str(calendar)}):
            operations = CalendarOperations(runtime, providers=self.selection.calendar_providers,
                                            connections=self.selection.calendar_connections)
            self.assertEqual(set(operations.config()), {"work"})
            adapter = operations.provider("work")
        self.assertEqual(type(adapter).__name__, "FastmailCalendar")
        self.assertEqual(self.engine.calls, [])


class SwitchesTest(FastmailCase):
    """The switches an upgraded installation carries: the agents that held ``manage_fastmail`` are switched on for Fastmail by name,
    a read-only one included, once the start has recorded the extension."""

    KEPT = ["connection.json", "setup.json"]

    def setUp(self):
        super().setUp()
        self.folder.write("setup.json", json.dumps({"api_token": TOKEN}).encode())
        self.folder.write("connection.json", json.dumps({"address": ADDRESS, "jmap_account_id": JMAP}).encode())
        self.start()
        self.worker, self.coordinator = self.base.worker.principal_id, self.base.coordinator.principal_id

    def capabilities(self, agent, *names):
        with self.base.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.scope.global_capabilities',"
                                   "json(?)) WHERE agent_id=?", (json.dumps(list(names)), agent))

    def mark(self):
        self.folder.write("switch-on.json", json.dumps({"format": 1}).encode())

    def apply(self):
        return fastmail_carry_over.apply_switches(self.instance, self.base.database, self.found)

    def test_a_global_worker_that_held_the_capability_keeps_the_tools_and_the_marker_is_used_up(self):
        self.capabilities(self.worker, "read_global_context", "manage_fastmail")
        self.assertFalse(self.found.is_on("fastmail", self.worker))
        self.mark()
        self.assertEqual(self.apply(), [self.worker])
        self.assertTrue(self.found.is_on("fastmail", self.worker))
        self.assertEqual(self.files(), self.KEPT)
        self.assertEqual(self.apply(), [])

    def test_a_read_only_agent_is_switched_on_too_because_it_holds_the_capability(self):
        self.capabilities(self.worker, "manage_fastmail")
        with self.base.database.transaction() as uow:
            overrides = {name: "deny" for name in MUTATIONS}
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.tool_policy',json(?)) WHERE agent_id=?",
                                   (json.dumps({"overrides": overrides}), self.worker))
        self.mark()
        self.assertEqual(self.apply(), [self.worker])
        with self.base.database.read() as uow:
            profile = json.loads(uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (self.worker,)).fetchone()[0])
        self.assertEqual(profile["tool_policy"]["overrides"], {name: "deny" for name in MUTATIONS}, "its own settings are not touched")

    def test_an_agent_without_the_capability_is_not_switched_on_and_neither_is_an_inactive_one(self):
        self.capabilities(self.coordinator, "read_global_context", "manage_fastmail")
        with self.base.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET status='inactive', profile_json=json_set(profile_json,'$.status','inactive')"
                                   " WHERE agent_id=?", (self.coordinator,))
        self.mark()
        self.assertEqual(self.apply(), [])
        self.assertFalse(self.found.is_on("fastmail", self.worker))
        self.assertEqual(self.files(), self.KEPT)                       # the marker is used up either way

    def test_without_the_marker_nothing_is_switched(self):
        self.capabilities(self.worker, "manage_fastmail")
        self.assertEqual(self.apply(), [])
        self.assertFalse(self.found.is_on("fastmail", self.worker))

    def test_a_switch_that_cannot_be_made_keeps_the_marker_for_the_next_start(self):
        self.capabilities(self.worker, "manage_fastmail")
        self.mark()
        with mock.patch.object(type(self.found), "switch", side_effect=DomainError("operation_unavailable", "x")):
            self.apply()
        self.assertIn("switch-on.json", self.files())
        self.assertEqual(self.apply(), [self.worker])
        self.assertNotIn("switch-on.json", self.files())

    def test_a_role_the_manifest_does_not_allow_is_skipped(self):
        self.capabilities(self.worker, "manage_fastmail")
        with self.base.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.role.id','learning-applier') "
                                   "WHERE agent_id=?", (self.worker,))
        self.mark()
        self.assertEqual(self.apply(), [])

    def test_googles_own_step_is_the_same_code_and_leaves_fastmails_marker_alone(self):
        self.capabilities(self.worker, "manage_fastmail", "manage_gmail")
        self.mark()
        self.assertEqual(google_carry_over.apply_switches(self.instance, self.base.database, self.found), [])
        self.assertEqual(self.files(), ["connection.json", "setup.json", "switch-on.json"])
        self.assertEqual(self.apply(), [self.worker])


class FastmailPolicy:
    """The fixture's policy with the real rules of the extension's tools (``resolve_operation_policy``) and the real gate of a
    contract extension's tools, for an agent whose profile holds ``overrides``."""

    def __init__(self, case, overrides=None):
        self.case, self.overrides = case, dict(overrides or {})

    def resolve(self, ctx, descriptor, targets, uow):
        if ctx.principal_kind == "agent" and descriptor.name.startswith("fastmail_"):
            if not AgentConfigResolver.operation_available(NS(extensions=self.case.found), ctx, NS(role={"id": "ordubashy"}), descriptor, uow):
                return PolicyDecision("deny", "not_in_effect")
            decision = resolve_operation_policy(descriptor.name, {}, self.overrides, self.case.base.application.registry,
                                                role_id="ordubashy", scope="global")
            return PolicyDecision(decision.mode, decision.provenance if isinstance(decision.provenance, str) else "test",
                                  {"global_capability": descriptor.global_capability})
        return PolicyDecision("allow", "test", {"global_capability": descriptor.global_capability})

    def context_for(self, principal_id, **kwargs):
        if principal_id == self.case.base.coordinator.principal_id:
            return self.case.base.coordinator
        raise DomainError("not_found", "No active attention work in this fixture")


class UnclaimedStatusTest(FastmailCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_the_old_selection_entry_of_an_installation_is_refused_while_it_is_still_selected(self):
        """The reason the carry-over runs first: a selection that still names the old factory leaves the folder refused."""
        found = registry.discover(self.paths, selected=("fastmail",), app_version=registry.VERSION if hasattr(registry, "VERSION") else "1.7.0",
                                  platform="linux")
        item = next(item for item in found if item.id == "fastmail")
        self.assertFalse(item.fine, "a folder whose id is still selected is not loaded")


if __name__ == "__main__":
    unittest.main()
