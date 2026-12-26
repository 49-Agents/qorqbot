"""The Google folder as Qorqbot loads it under the extension contract: found as a built-in extension and passing the checker, the
status its set-up reports from the files of its private folder alone (so a connected installation opens ready without consent
again), the mail account and the calendar provider that count only while it is ready, the card, the agents it is on for, what
disconnecting removes, and the switches an upgraded installation carries. Nothing is contacted: Google and the email engine are
stand-ins (``httpx.MockTransport`` and small objects) and every value is synthetic."""
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import time
from types import SimpleNamespace as NS
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut import extension_connections, extension_contract as contract, extension_registry as registry
from qorqut.agentic.installation import IDENTITY
from qorqut.agents.resolver import AgentConfigResolver, contract_tools_in_effect
from qorqut import retired_operations
from qorqut.bootstrap import google_carry_over
from qorqut.bootstrap.google_carry_over import CALENDAR_ONLY_FILE, SWITCH_FILE
from qorqut.calendar.operations import CalendarOperations
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import ExtensionSetups
from qorqut.extensions import NO_EXTENSIONS, SetupStart
from qorqut.mail_engine import supervisor
from qorqut_agentic import AgenticLayer
from qorqut_operations.background import ProgramRegistry
from qorqut_operations.background.authority import BackgroundAuthority
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain

from private_thread_runtime import build_runtime
from test_extension_registry import Case

FOLDER = Path(__file__).resolve().parents[2] / "extensions" / "google"
MAIL_FOLDER = FOLDER.parent / "mail"      # Google needs it: its manifest requires the extension ``mail``
CODE = FOLDER / "code"
sys.path.insert(0, str(CODE))

from qorqut_google import oauth, store, text  # noqa: E402
from test_google_extension import HeldPolicy  # noqa: E402
from test_google_setup import (ADDRESS, CLIENT_ID, CODE as GOOGLE_CODE, REFRESH, SECRET, FakeEngine, FakeGoogle, FakeListener,  # noqa: E402
                               seen_in)

TOOLS = ("google_setup_start", "google_setup", "google_gmail_capabilities_get", "google_gmail_identities_list",
         "google_gmail_folders_list", "google_gmail_messages_search", "google_gmail_message_get", "google_gmail_thread_get",
         "google_gmail_attachment_get", "google_gmail_receipt_get", "google_gmail_message_update", "google_gmail_folder_create",
         "google_gmail_folder_update", "google_gmail_folder_delete", "google_gmail_draft_create", "google_gmail_draft_update",
         "google_gmail_send", "google_gmail_reply", "google_gmail_forward")
SENDS = ("google_gmail_send", "google_gmail_reply", "google_gmail_forward")
RECORD = {"email": ADDRESS.lower(), "client_id": CLIENT_ID, "client_secret": SECRET, "refresh_token": REFRESH,
          "scopes": list(oauth.SCOPES), "agent_id": "agent-1", "connected_at": "2026-11-29T10:00:00Z"}
PENDING = {"client_id": CLIENT_ID, "client_secret": SECRET, "verifier": "fake-verifier-0001", "state": "fake-state-0001",
           "port": 41001, "agent_id": "agent-1"}
APPROVAL = {"approved_at": "2026-11-29T10:00:00Z", "agent_id": "agent-1", "plan": "hash-1"}


def folder_first(case, code):
    """What a runtime prepared now looks like to a start: ``code`` is where ``qorqut_google`` comes from. The repository's own
    folder, which other test modules imported from, is taken off the path meanwhile, and the path and the modules are put
    back after."""
    path, modules = list(sys.path), {name: module for name, module in sys.modules.items()
                                     if name.split(".")[0] == "qorqut_google"}
    for name in modules:
        del sys.modules[name]
    sys.path[:] = [str(code), *(entry for entry in sys.path if entry != str(CODE))]

    def restore():
        sys.path[:] = path
        for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_google"]:
            del sys.modules[name]
        sys.modules.update(modules)
    case.addCleanup(restore)
    importlib.invalidate_caches()


def forget_mail(path):
    """Take the temporary copy of the ``mail`` package out of the imported modules and put the import path back."""
    sys.path[:] = path
    for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_mail"]:
        del sys.modules[name]
    importlib.invalidate_caches()


class Folder(Case):
    def test_the_folder_passes_the_checker_with_its_code_loaded(self):
        copy = self.root / "copied" / "google"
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
        self.assertEqual((manifest.id, manifest.delivery, manifest.platforms), ("google", "built-in", ("linux", "mac", "windows")))
        self.assertEqual(manifest.requires_qorqbot, contract.load_manifest(FOLDER.parent / "treg").requires_qorqbot)
        self.assertEqual(manifest.factory, "qorqut_google.extension:create")
        self.assertEqual((manifest.setup_kind, manifest.setup_sign_in, manifest.setup_fields), ("sign-in", False, ()))
        self.assertEqual((manifest.agents_allowed, manifest.agents_on_after_setup), (("ordubashy", "session"), ("ordubashy",)))
        self.assertTrue((FOLDER / "plugin" / manifest.setup_guide).is_file())
        for name in ("README.md", "LICENSE", "RELEASE-LICENSES.json", "docs/CALENDAR.md", "code/pyproject.toml",
                     "plugin/skills/google/SKILL.md", "code/qorqut_google/extension.py", "code/qorqut_google/assets/gmail.js"):
            self.assertTrue((FOLDER / name).exists(), name)
        self.assertTrue((FOLDER / "LICENSES").is_dir())
        self.assertFalse((FOLDER / "qorqut_google").exists())
        self.assertFalse((FOLDER / "pyproject.toml").exists())
        self.assertFalse((CODE / "qorqut_google" / "routes.py").exists())

    def test_the_plugin_skill_covers_every_tool(self):
        text_ = (FOLDER / "plugin" / "skills" / "google" / "SKILL.md").read_text()
        front = text_.split("---")[1]
        self.assertIn("name: qorqut-plugin-google", front)
        self.assertIn("description:", front)
        read_for = next(line for line in front.splitlines() if line.startswith("read_for:"))
        self.assertLessEqual(len(read_for), 160 + len("read_for: "))
        for name in ("google_setup_start", "google_setup", "google_gmail_*"):
            self.assertIn(name, read_for)

    def test_the_guide_opens_with_one_paragraph_for_the_card(self):
        guide = (FOLDER / "plugin" / "instructions" / "setup.md").read_text()
        first = guide.strip().split("\n\n")[0]
        self.assertTrue(first and not first.startswith("#"), "the first paragraph is plain text, not a heading")
        self.assertIn("Ordubashy", first)
        self.assertLess(len(first), 600)


class GoogleCase(Case):
    """A real store, agentic layer and registry with the real Google folder as a built-in extension, and the real hooks it
    installs on a real operation registry. ``start`` is one start of the installation."""

    def setUp(self):
        super().setUp()
        shutil.copytree(FOLDER, self.built_in / "google", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(MAIL_FOLDER, self.built_in / "mail", ignore=shutil.ignore_patterns("__pycache__"))
        folder_first(self, self.built_in / "google" / "code")
        self.addCleanup(forget_mail, sys.path[:])
        self.instance = self.paths.instance_root
        self.instance.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(self.instance, 0o700)
        self.engine, self.google = FakeEngine(), FakeGoogle()
        self.folder = PrivateFolder(self.instance, "google")

    def write(self, name, record):
        self.folder.write(name, json.dumps(record, sort_keys=True).encode())

    def start(self):
        self.base = build_runtime(self.root)
        self.addCleanup(self.base.database.close)
        layer = AgenticLayer.initialize(self.root / "agentic", self.root / "agentic-state", git_user=IDENTITY,
                                        attribution_source="host_authenticated")
        found = self.discover(selected=())
        self.assertEqual([(item.id, item.delivery, item.findings) for item in found],
                         [("google", "built-in", ()), ("mail", "built-in", ())])
        found, self.selection, loaded = registry.load_code(found, NO_EXTENSIONS)
        self.extension = loaded["google"].extension
        self.extension._engine, self.extension._transport = self.engine, self.google.transport()
        self.found = registry.ExtensionRegistry(found, changes=self.base.database.assembly.change_publisher, code=loaded)
        self.found.sync(self.base.database, layer)
        self.programs = ProgramRegistry()
        self.contact_sources = {}
        runtime = NS(paths=NS(instance_root=self.instance), database=self.base.database, application=self.base.application,
                     programs=self.programs, resolver=None, native_chat=None,
                     contact_times=NS(provide=self.contact_sources.__setitem__),
                     extension_private=lambda ext_id: PrivateFolder(self.instance, ext_id))
        registry.install_code(runtime, self.found, self.base.application.registry)
        retired_operations.apply_to(self.base.application.registry)         # what the runtime does right after
        self.programs.freeze()
        self.authority = BackgroundAuthority(self.base.database, self.programs)
        self.setups = ExtensionSetups(self.found, self.found.setup_handler)
        runtime.extension_setups = self.setups   # the runtime has it once the extensions are installed; the extension reads it later
        self.setups.kept_new()                  # what the runtime does after it recorded the extensions at start
        self.selection.bind_readiness(self.found.contributes)
        self.layer = layer

    def entry(self):
        return self.found.get("google")

    def status(self):
        return self.entry().status

    def files(self):
        return sorted(path.name for path in self.folder.path.iterdir()) if self.folder.path.exists() else []


class FreshTest(GoogleCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_the_folder_is_found_as_built_in_and_is_not_set_up_and_nothing_was_read_or_written_for_it(self):
        entry = self.entry()
        self.assertEqual((entry.delivery, entry.status, entry.name, entry.refused_findings), ("built-in", "not_set_up", "Google", ()))
        self.assertEqual(self.found.loaded, frozenset({"google", "mail"}))
        self.assertFalse((self.instance / "private/extensions/google").exists())
        self.assertEqual((self.engine.put, self.engine.deleted, self.google.seen), ([], [], []))

    def test_the_tools_are_registered_by_the_install_and_own_their_prefix(self):
        for name in TOOLS:
            self.assertEqual(self.found.extension_of(name), "google", name)
            self.assertTrue(self.base.application.registry.known(name), name)
        self.assertEqual(len([name for name in TOOLS if name.startswith("google_gmail_")]), 17)
        declared = {entry.name for contribution in self.extension.catalog() for entry in contribution.entries}
        for old in ("gmail_send", "gmail_receipt_get"):
            # The host gives the old names to the installed tools; the extension declares none and owns none.
            self.assertNotIn(old, declared)
            self.assertIsNone(self.found.extension_of(old))
            self.assertEqual(self.base.application.registry.canonical_name(old), "google_" + old)

    def test_the_members_follow_the_new_names(self):
        extension = self.extension
        self.assertEqual(sorted(extension.policy_rules()), sorted(["google_setup_start", "google_setup", *SENDS]))
        self.assertEqual(extension.global_capabilities(), ("manage_gmail",))
        self.assertEqual(sorted(extension.global_discovery_operations()), sorted(["google_setup_start", *SENDS]))
        self.assertEqual(sorted(extension.private_signoffs()), sorted(SENDS))
        self.assertEqual(sorted(extension.signoff_outcomes()), sorted(SENDS))
        self.assertEqual(extension.operation_guidance(), {})
        statuses = extension.error_statuses()
        self.assertEqual(sorted(statuses), sorted(["google_account_mismatch", "google_request_conflict", "google_sender_identity_denied",
                                                   "google_reconnect_required", "google_api_not_enabled", "google_scope_missing"]))
        self.assertTrue(all(code.startswith("google_") for code in statuses))
        self.assertEqual([(route.method, route.path[-1]) for route in extension.owner_routes()], [("GET", "file")])
        self.assertEqual([key for key in self.selection.routes()[0] if key[1][:3] == ("root", "extensions", "google")],
                         [("GET", ("root", "extensions", "google", "file"))])
        self.assertIsNotNone(extension.assets())

    def test_what_the_extension_gives_the_host_reaches_the_registry_after_a_successful_install(self):
        registry_ = self.base.application.registry
        self.assertIn("manage_gmail", registry_.extension_global_capabilities)
        self.assertEqual(set(registry_.extension_policy_rules) & set(TOOLS), {"google_setup_start", "google_setup", *SENDS})
        self.assertIn("google_setup_start", registry_.extension_global_discovery)
        self.assertEqual(list(self.contact_sources), ["google"])

    def test_the_card_is_drawn_from_the_manifest_and_carries_the_first_paragraph_of_the_guide(self):
        with self.base.database.read() as uow:
            cards = {item["id"]: item for item in extension_connections.items(self.found, uow.connection)}
        card = cards["google"]
        self.assertEqual((card["id"], card["kind"], card["status"], card["can_set_up"]), ("google", "contract", "not_set_up", True))
        self.assertEqual(card["setup"]["kind"], "sign-in")
        self.assertNotIn("sign_in", card["setup"])
        guide = (FOLDER / "plugin" / "instructions" / "setup.md").read_text()
        self.assertEqual(card["setup"]["guide_intro"], " ".join(guide.strip().split("\n\n")[0].split()))
        self.assertEqual({row["role"]: row["on"] for row in card["agents"]}, {"ordubashy": True, "session": False})

    def test_nothing_of_google_counts_while_it_is_not_set_up(self):
        self.assertEqual(self.selection.mail_accounts(), ())
        self.assertNotIn("google", self.selection.calendar_providers)
        self.assertNotIn("google", self.selection.calendar_sends_invitations)
        self.assertEqual(dict(self.selection.calendar_connections), {})

    def test_creating_the_extension_reads_nothing_and_takes_no_configuration(self):
        from qorqut_google.extension import create
        self.assertEqual(create().id, "google")
        self.assertEqual(create(None).id, "google")
        for bad in ({"x": 1}, "x", [1]):
            with self.assertRaises(DomainError) as caught:
                create(bad)
            self.assertEqual(caught.exception.code, "invalid_installation")


class ConnectedTest(GoogleCase):
    """An installation that was connected before the conversion: the key is where it always was."""

    def setUp(self):
        super().setUp()
        self.write("connection.json", RECORD)
        self.start()

    def test_it_opens_ready_without_consent_again_and_nothing_is_contacted(self):
        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.files(), ["connection.json"])
        self.assertEqual((self.engine.put, self.engine.deleted, self.google.seen), ([], [], []))
        self.assertTrue(self.found.is_on("google", self.base.coordinator.principal_id))
        self.assertFalse(self.found.is_on("google", self.base.worker.principal_id))     # a session gets it only through a switch written at its start

    def test_the_mail_account_and_the_calendar_provider_count_while_ready(self):
        [account] = self.selection.mail_accounts()
        self.assertEqual((account["kind"], account["address"], account["account_id"]),
                         ("gmail", ADDRESS.lower(), store.account_id(ADDRESS)))
        self.assertEqual(account["refresh_token"], REFRESH)
        self.assertIn("google", self.selection.calendar_providers)
        self.assertIs(self.selection.calendar_sends_invitations["google"], True)
        self.assertEqual(dict(self.selection.calendar_connections)["google"](), {"google": {"provider": "google", "email": ADDRESS.lower()}})
        self.assertEqual(seen_in(dict(self.selection.calendar_connections)["google"]()), [])

    def test_a_connection_that_stops_working_stops_counting(self):
        with self.base.database.transaction() as uow:
            self.found.set_status("google", "needs_attention", "A note.", uow=uow)
        self.assertEqual(self.selection.mail_accounts(), ())
        self.assertNotIn("google", self.selection.calendar_providers)

    def test_the_engine_is_handed_the_account_once_for_each_start_of_the_engine(self):
        held, calls = [], []

        class Stand:
            def __init__(self, paths, transport=None):
                pass

            def accounts(self):
                return [{"account_id": item["account_id"]} for item in held]

            def put_account(self, account):
                calls.append(account["account_id"])
                held.append(dict(account))
        engine = supervisor.MailEngine(NS(instance_root=self.instance), self.selection, command=["unused"])
        with mock.patch.object(supervisor, "Engine", Stand):
            engine._hand_over()                              # the engine's first start
            engine._hand_over(missing_only=True)            # the next reconcile pass: the engine has it
            held.clear()
            engine._hand_over()                              # the engine restarted and holds nothing
            engine._hand_over(missing_only=True)
        self.assertEqual(calls, [store.account_id(ADDRESS)] * 2)

    def test_a_google_invite_to_another_person_still_waits_for_the_owner(self):
        runtime = NS(workspace=self.instance, registry=NS(register=lambda descriptor: None))
        with mock.patch.dict(os.environ, {"QORQUT_CALENDAR_CONFIG": str(self.instance / "config/none.json")}):
            operations = CalendarOperations(runtime, providers=self.selection.calendar_providers,
                                            connections=self.selection.calendar_connections)
            agent = NS(principal_kind="agent")
            event = {"connection_id": "google", "calendar_id": "primary", "title": "Dinner", "start": "2026-12-10T19:00:00",
                     "end": "2026-12-10T20:00:00"}
            with self.assertRaises(DomainError) as held:
                operations.held_change(agent, "calendar_event_create", {**event, "attendees": ["friend@example.org"]})
            self.assertEqual(held.exception.code, "invite_signoff_required")
            operations.held_change(agent, "calendar_event_create", event)                        # nobody else: no Signoff
            operations.held_change(agent, "calendar_event_create", {**event, "attendees": [ADDRESS.lower()]})

    def test_disconnecting_through_the_card_removes_the_key_and_leaves_a_separate_calendar_account_alone(self):
        calendar = self.instance / "config/calendar.json"
        calendar.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        calendar.write_text(json.dumps({"connections": {"work": {"provider": "fastmail", "url": "https://caldav.example.test/",
                                                                 "username": "owner@example.test", "password": "fake-password-0001"}}}))
        os.chmod(calendar, 0o600)
        before = calendar.read_bytes()
        runtime = NS(workspace=self.instance, registry=NS(register=lambda descriptor: None))
        with mock.patch.dict(os.environ, {"QORQUT_CALENDAR_CONFIG": str(calendar)}):
            operations = CalendarOperations(runtime, providers=self.selection.calendar_providers,
                                            connections=self.selection.calendar_connections)
            self.assertEqual(set(operations.config()), {"work", "google"})
            entry = self.setups.disconnect("google")
            self.assertEqual(entry.status, "not_set_up")
            self.assertEqual(set(operations.config()), {"work"})
        self.assertEqual(calendar.read_bytes(), before)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.engine.deleted, [store.account_id(ADDRESS)])
        self.assertEqual([str(request.url) for request in self.google.seen], [oauth.REVOKE_URL])
        self.assertEqual(self.selection.mail_accounts(), ())
        self.assertNotIn("google", self.selection.calendar_providers)


class CallByOldNameTest(GoogleCase):
    """A call that still names a Gmail tool by its old name is answered by the tool, and neither name is open to an agent
    that does not hold the capability. The engine is a stand-in with one account."""

    def setUp(self):
        from test_google_gmail_support import CAPABILITIES, FakeEngine as SupportEngine
        super().setUp()
        self.account = store.account_id(ADDRESS)
        self.engine = SupportEngine({("GET", f"/accounts/{self.account}/metadata"): {**CAPABILITIES, "account_id": self.account}})
        self.write("connection.json", RECORD)
        self.start()

    def call(self, context, name, arguments=None):
        return self.base.application.invoke(context, name, arguments or {}, InvocationOptions(idempotency_key=new_id()))

    def holding(self, context):
        from dataclasses import replace
        return replace(context, global_capabilities=frozenset({"manage_gmail"}))

    def test_the_old_name_is_answered_with_the_result_of_the_tool(self):
        owner = self.holding(self.base.owner)
        new = self.call(owner, "google_gmail_capabilities_get")
        old = self.call(owner, "gmail_capabilities_get")
        self.assertEqual((new.status, old.status), ("ok", "ok"), [plain(item.error) for item in (new, old) if item.error])
        self.assertEqual(plain(new.data), plain(old.data))
        self.assertEqual(plain(new.data)["account_id"], self.account)

    def test_an_agent_without_the_capability_can_use_neither_name(self):
        compose = {"identity_id": "me", "from_address": "owner@example.test", "to": ["friend@example.org"], "subject": "Hello",
                   "body": "Hi there"}
        for name in ("google_gmail_capabilities_get", "gmail_capabilities_get", "google_gmail_send", "gmail_send"):
            with self.subTest(name):
                answer = self.call(self.base.coordinator, name, compose if name.endswith("send") else {})
                self.assertEqual((answer.status, plain(answer.error)["code"]), ("error", "forbidden"), name)
        self.assertEqual(self.engine.calls, [])

    def test_the_old_names_are_never_listed(self):
        registry_ = self.base.application.registry
        listed = {entry.name for entry in registry_.entries()} | {item.name for item in registry_.installed()}
        self.assertFalse({name for name in listed if name.startswith("gmail_")})
        self.assertTrue(registry_.known("gmail_send"))


class GatedPolicy(HeldPolicy):
    """The fixture's policy with the real gate of a contract extension's tools (``AgentConfigResolver.operation_available``) in
    front of the extension's own rules."""

    def __init__(self, case):
        super().__init__(case.base)
        self.case = case

    def resolve(self, ctx, descriptor, targets, uow):
        if ctx.principal_kind == "agent":
            role = "ordubashy" if ctx.principal_id == self.case.base.coordinator.principal_id else "session"
            if not AgentConfigResolver.operation_available(NS(extensions=self.case.found), ctx, NS(role={"id": role}), descriptor, uow):
                from qorqut_operations.contracts import PolicyDecision
                return PolicyDecision("deny", "not_in_effect")
        return super().resolve(ctx, descriptor, targets, uow)


class SetUpToolsTest(GoogleCase):
    """``setup.tools``: Ordubashy can connect Google himself, so the two set-up tools are his from the start, whatever Google's
    status is, unless he was switched off for it; the Gmail tools keep the gate of every tool (ready and on)."""
    SETUP = ("google_setup_start", "google_setup")
    GMAIL = tuple(name for name in TOOLS if name.startswith("google_gmail_"))

    def setUp(self):
        super().setUp()
        self.start()
        self.ordubashy, self.worker = self.base.coordinator.principal_id, self.base.worker.principal_id

    def listed(self, agent, role, name):
        profile = NS(agent_id=agent, data={"role": {"id": role}})
        with self.base.database.read() as uow:
            return contract_tools_in_effect(self.found, profile, connection=uow.connection)(name)

    def available(self, context, role, name):
        with self.base.database.read() as uow:
            return AgentConfigResolver.operation_available(NS(extensions=self.found), context, NS(role={"id": role}),
                                                           NS(name=name), uow)

    def gate(self, name, *, agent=None, role="ordubashy", context=None):
        """Both ways the gate is asked: the listing and the check at each call. They must agree."""
        agent = agent or self.ordubashy
        listed, available = self.listed(agent, role, name), self.available(context or self.base.coordinator, role, name)
        self.assertEqual(listed, available, name)
        return listed

    def status_is(self, status):
        with self.base.database.transaction() as uow:
            self.found.set_status("google", status, None if status == "not_set_up" else "A note.", uow=uow)

    def test_the_manifest_names_the_two_set_up_tools_and_they_are_tools_it_declares(self):
        manifest = contract.load_manifest(FOLDER)
        self.assertEqual(manifest.setup_tools, self.SETUP)
        self.assertTrue(set(manifest.setup_tools) <= {entry.name for item in self.extension.catalog() for entry in item.entries})
        self.assertEqual(self.found.open_setup_tools(self.ordubashy), frozenset(self.SETUP))

    def test_while_google_is_not_set_up_ordubashy_has_the_set_up_tools_and_not_the_gmail_tools(self):
        self.assertEqual(self.status(), "not_set_up")
        self.assertFalse(self.found.is_on("google", self.ordubashy))
        for name in self.SETUP:
            self.assertTrue(self.gate(name), name)
        for name in self.GMAIL:
            self.assertFalse(self.gate(name), name)

    def test_the_set_up_tools_are_open_in_every_status_and_the_gmail_tools_only_when_ready(self):
        for status in ("not_set_up", "setting_up", "needs_attention", "ready"):
            with self.subTest(status):
                self.status_is(status)
                self.assertTrue(all(self.gate(name) for name in self.SETUP))
                self.assertEqual({self.gate(name) for name in self.GMAIL}, {status == "ready"})

    def test_a_role_the_manifest_allows_has_them_and_one_it_does_not_has_not(self):
        self.assertTrue(self.gate("google_setup", agent=self.worker, role="session", context=self.base.worker))
        self.assertFalse(self.gate("google_setup", agent=self.worker, role="learning-applier", context=self.base.worker))
        self.assertFalse(self.gate("google_gmail_send", agent=self.worker, role="session", context=self.base.worker))

    def test_an_agent_switched_off_for_google_gets_neither_the_set_up_tools_nor_the_gmail_tools(self):
        for status in ("not_set_up", "ready"):
            with self.subTest(status):
                self.status_is(status)
                with self.base.database.transaction() as uow:
                    self.found.switch("google", self.ordubashy, False, uow=uow)
                self.assertFalse(any(self.gate(name) for name in (*self.SETUP, *self.GMAIL)))
                self.assertEqual(self.found.open_setup_tools(self.ordubashy), frozenset())
                with self.base.database.transaction() as uow:
                    self.found.switch("google", self.ordubashy, True, uow=uow)
                self.assertTrue(all(self.gate(name) for name in self.SETUP))

    def test_a_refused_or_unsupported_extension_gives_nobody_a_set_up_tool(self):
        from dataclasses import replace
        original = self.found.found
        self.found.found = [replace(item, unsupported="It runs only on another system.") for item in original]
        self.assertEqual(self.found.open_setup_tools(self.ordubashy), frozenset())
        self.assertFalse(any(self.gate(name) for name in self.SETUP))
        self.found.found = original
        self.assertTrue(all(self.gate(name) for name in self.SETUP))
        self.found.refuse_code("google", "Its code could not be loaded: a fault.")
        self.assertEqual(self.found.open_setup_tools(self.ordubashy), frozenset())

    def test_a_tool_of_another_extension_or_of_qorqbot_is_not_opened_by_it(self):
        for name in ("settings_get", "treg_search", "google_unknown"):
            self.assertTrue(self.listed(self.ordubashy, "ordubashy", name) or name != "google_unknown", name)
        self.assertNotIn("settings_get", self.found.open_setup_tools(self.ordubashy))

    def test_the_whole_flow_runs_from_not_set_up_to_ready_by_ordubashys_own_tools(self):
        import time
        self.base.application.policy = GatedPolicy(self)
        self.extension.setup.listen = FakeListener
        FakeListener.made = []

        def ask(name, arguments=None, context=None):
            return self.base.application.invoke(context or self.base.coordinator, name, arguments or {},
                                                InvocationOptions(idempotency_key=new_id()))

        def tool(arguments):
            answer = ask("google_setup", arguments)
            self.assertEqual(answer.status, "ok", plain(answer.error) if answer.error else None)
            return plain(answer.data)
        self.assertEqual(self.status(), "not_set_up")
        self.assertEqual(tool({"action": "status"})["state"], "not_set_up")
        # The gate: Ordubashy is let in, another agent is refused by the tool itself.
        refused = ask("google_setup", {"action": "status"}, self.base.worker)
        self.assertEqual((refused.status, plain(refused.error)["code"]), ("error", "policy_denied"))
        # One Signoff, approved by the owner.
        held = ask("google_setup_start")
        self.assertEqual(held.status, "signoff_required", plain(held.error) if held.error else None)
        with self.base.database.read() as uow:
            row = dict(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (held.signoff["id"],)).fetchone())
        reviewed = self.base.signoffs.review(self.base.owner, row["id"], decision="approve", proposal_revision=row["proposal_revision"],
                                             payload_hash=row["payload_hash"], expected_status_revision=row["status_revision"],
                                             idempotency_key=new_id())
        self.assertEqual(reviewed.status, "accepted", plain(reviewed.error) if reviewed.error else None)
        self.base.signoffs.run_one(row["id"])
        end = time.monotonic() + 10
        while self.status() != "setting_up" and time.monotonic() < end:          # the approval's refresh runs apart
            time.sleep(0.05)
        self.assertEqual(self.status(), "setting_up")
        self.assertEqual(tool({"action": "status"})["state"], "approved")
        # Connect with the Desktop client the owner's Ordubashy made, then Google returns to the one-shot page.
        answer = tool({"action": "connect", "client_id": CLIENT_ID, "client_secret": SECRET})
        self.assertEqual(answer["state"], "waiting_for_google")
        self.assertEqual(self.status(), "setting_up")
        self.assertEqual(self.extension.setup.handle_return({"state": store.load_pending(self.folder)["state"], "code": GOOGLE_CODE}), "ok")
        self.assertEqual(self.status(), "ready")
        self.assertEqual(tool({"action": "status"})["state"], "connected")
        self.assertTrue(self.found.is_on("google", self.ordubashy))
        self.assertEqual(self.extension.agent_id(), self.ordubashy)
        self.assertEqual(len(self.selection.mail_accounts()), 1)
        # The Gmail tools are his now (ready and on), and were not before.
        self.assertTrue(all(self.gate(name) for name in self.GMAIL))
        self.assertEqual(seen_in(json.dumps(plain(ask("google_setup", {"action": "status"}).data))), [])


class SetUpInProgressTest(GoogleCase):
    def test_an_unused_approval_is_setting_up_and_survives_the_conversion(self):
        self.write("approval.json", APPROVAL)
        self.start()
        self.assertEqual(self.status(), "setting_up")
        self.assertEqual(self.files(), ["approval.json"])
        self.assertEqual(self.selection.mail_accounts(), ())

    def test_a_pending_connect_is_setting_up_and_survives_the_conversion(self):
        self.write("pending.json", {**PENDING, "expires_at": time.time() + 600})
        self.start()
        self.assertEqual(self.status(), "setting_up")
        self.assertEqual(self.files(), ["pending.json"])
        self.assertEqual(self.selection.mail_accounts(), ())

    def test_a_pending_connect_that_has_expired_is_not_set_up_and_is_not_removed_by_reading_the_status(self):
        self.write("pending.json", {**PENDING, "expires_at": time.time() - 10})
        self.start()
        self.assertEqual(self.status(), "not_set_up")
        self.assertEqual(self.files(), ["pending.json"])

    def test_a_saved_key_that_is_not_valid_needs_attention_and_the_file_is_left_as_it_is(self):
        self.folder.write("connection.json", b'{"email": "owner@example.test"}')
        self.start()
        entry = self.entry()
        self.assertEqual(entry.status, "needs_attention")
        self.assertEqual(self.folder.read("connection.json"), b'{"email": "owner@example.test"}')
        self.assertEqual(self.selection.mail_accounts(), ())

    def test_a_connection_wins_over_a_set_up_that_was_never_finished(self):
        self.write("connection.json", RECORD)
        self.write("approval.json", APPROVAL)
        self.start()
        self.assertEqual(self.status(), "ready")


class CalendarOnlyTest(GoogleCase):
    """An installation that only ever used Calendar (an own-client entry in the owner's calendar file, no shared key)."""

    def setUp(self):
        super().setUp()
        self.write(CALENDAR_ONLY_FILE, {"format": 1})
        self.start()

    def test_the_marker_makes_google_ready_and_gives_calendar_without_gmail(self):
        self.assertEqual(self.status(), "ready")
        self.assertIn("Calendar", self.entry().note)
        self.assertIn("google", self.selection.calendar_providers)
        self.assertEqual(dict(self.selection.calendar_connections)["google"](), {})        # no shared key: no connection of its own
        self.assertEqual(self.selection.mail_accounts(), ())
        self.assertIsNone(self.extension.connection())
        self.assertIsNone(self.extension.agent_id())
        self.assertEqual(self.files(), [CALENDAR_ONLY_FILE])

    def test_the_gmail_tools_stay_closed_without_the_grant(self):
        capabilities = set(json.loads(self.profile_json(self.base.coordinator.principal_id))["scope"]["global_capabilities"])
        self.assertNotIn("manage_gmail", capabilities)

    def profile_json(self, agent):
        with self.base.database.read() as uow:
            return uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent,)).fetchone()[0]

    def test_disconnecting_removes_the_marker(self):
        self.assertEqual(self.setups.disconnect("google").status, "not_set_up")
        self.assertEqual(self.files(), [])

    def test_a_marker_that_is_not_the_one_the_carry_over_writes_is_not_a_set_up(self):
        for content in (b"{}", b'{"format": 2}', b"not json", b'{"format": 1, "x": 1}'):
            with self.subTest(content):
                self.folder.write(CALENDAR_ONLY_FILE, content)
                self.assertEqual(self.setups.kept("google").status, "needs_attention")


class OwnerActionsTest(GoogleCase):
    """The card's start, accept, cancel and image do nothing but refresh; Disconnect and Cancel end what is there."""

    def setUp(self):
        super().setUp()
        self.start()

    def test_start_accept_and_image_write_nothing_and_ask_nobody(self):
        before = self.files()
        self.assertEqual(self.setups.start("google", SetupStart("owner")).status, "setting_up")     # the contract's own rule
        self.assertEqual(self.setups.accept("google", {}).status, "not_set_up")
        self.assertIsNone(self.setups.image("google"))
        self.assertEqual(self.files(), before)
        self.assertEqual((self.engine.put, self.engine.deleted, self.google.seen), ([], [], []))

    def test_cancel_ends_an_approval_and_a_pending_connect_and_leaves_a_saved_key(self):
        self.write("approval.json", APPROVAL)
        self.write("pending.json", {**PENDING, "expires_at": time.time() + 600})
        self.assertEqual(self.setups.kept("google").status, "setting_up")
        self.assertEqual(self.setups.cancel("google").status, "not_set_up")
        self.assertEqual(self.files(), [])
        self.write("connection.json", RECORD)
        self.write("approval.json", APPROVAL)
        self.setups.kept("google")
        self.assertEqual(self.setups.cancel("google").status, "ready")
        self.assertEqual(self.files(), ["connection.json"])
        self.assertEqual((self.engine.deleted, self.google.seen), ([], []))


class ReleaseTest(unittest.TestCase):
    """What disconnecting takes back from the installation and what a reconnect puts again: the Gmail capability on the
    bound Ordubashy's profile and the program worker."""

    def setUp(self):
        import tempfile
        from test_google_gmail_support import FakeHost, runtime
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.holder = runtime(Path(directory.name), FakeHost())
        self.addCleanup(self.holder.database.close)
        from qorqut_google import setup
        self.setup_module = setup
        self.calls, self.answer = [], NS(status="ok", error=None)
        self.agent = self.holder.agent
        with self.holder.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'active','now','now')",
                (self.agent, self.agent, "ordubashy", "/w", json.dumps({
                    "role": {"id": "ordubashy"}, "status": "active",
                    "scope": {"kind": "ecosystem", "global_capabilities": ["manage_calendar", "manage_gmail", "read_global_context"]}})))
        runtime_ = NS(database=self.holder.database, registry=NS(extension_global_capabilities=frozenset({"manage_gmail"})),
                      application=NS(invoke=lambda *args: self.calls.append(args) or self.answer), programs=self.holder.programs)
        self.host = setup.RuntimeHost(runtime_, self.holder.hooks)

    def worker_active(self):
        with self.holder.database.read() as uow:
            return bool(uow.connection.execute("SELECT active FROM principals WHERE id=?",
                                               (self.holder.authority.worker_id("gmail.account_mutation", uow),)).fetchone()[0])

    def test_the_gmail_capability_is_taken_back_and_the_calendar_capability_is_not(self):
        self.assertTrue(self.host.revoke(self.agent, ("manage_gmail",)))
        (context, operation, arguments, options), = self.calls
        self.assertEqual(operation, "agents_update")
        self.assertEqual(arguments, {"agent_id": self.agent, "changes": {"scope": {
            "kind": "ecosystem", "global_capabilities": ["manage_calendar", "read_global_context"]}}})
        self.assertEqual((context.principal_kind, options.expected_revision), ("human", 1))
        self.assertIn(self.agent, options.idempotency_key)

    def test_a_profile_without_the_capability_is_left_alone_and_a_refusal_is_a_fixed_error(self):
        with self.holder.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.scope.global_capabilities',"
                                   "json('[\"read_global_context\"]')) WHERE agent_id=?", (self.agent,))
        self.assertFalse(self.host.revoke(self.agent, ("manage_gmail",)))
        self.assertEqual(self.calls, [])
        with self.holder.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.scope.global_capabilities',"
                                   "json('[\"manage_gmail\"]')) WHERE agent_id=?", (self.agent,))
        self.answer = NS(status="rejected", error=NS(message="x " + SECRET))
        with self.assertRaises(DomainError) as caught:
            self.host.revoke(self.agent, ("manage_gmail",))
        self.assertEqual(seen_in(str(caught.exception)), [])

    def test_the_program_worker_is_set_inactive_not_deleted_and_the_proposals_are_refused_again(self):
        self.assertTrue(self.worker_active())
        self.host.retire_worker()
        self.assertFalse(self.worker_active())
        with self.holder.database.read() as uow:
            self.assertIsNotNone(uow.repository("principals").get(self.holder.authority.worker_id("gmail.account_mutation", uow)))
            with self.assertRaises(DomainError) as refused:
                self.holder.hooks.operations.require_worker(uow)
        self.assertEqual(refused.exception.code, "operation_unavailable")

    def test_a_status_check_registers_a_missing_worker_but_never_reactivates_one_that_was_set_inactive(self):
        self.host.retire_worker()
        self.host.register_worker()
        self.assertFalse(self.worker_active())

    def test_a_reconnect_activates_the_extensions_own_inactive_worker_and_no_other_worker(self):
        with self.holder.database.transaction() as uow:
            other = "11111111-1111-4111-8111-111111111111"
            uow.connection.execute("INSERT INTO principals(id,kind,display_name,active,created_at,updated_at) "
                                   "VALUES(?, 'system', 'another worker', 0, 'now', 'now')", (other,))
        self.host.retire_worker()
        self.host.register_worker(reactivate=True)
        self.assertTrue(self.worker_active())
        with self.holder.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT active FROM principals WHERE id=?", (other,)).fetchone()[0], 0)

    def test_retiring_the_worker_of_an_installation_that_never_had_one_changes_nothing(self):
        from test_google_gmail_support import FakeHost, runtime
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            holder = runtime(Path(directory), FakeHost())
            self.addCleanup(holder.database.close)
            with holder.database.transaction() as uow:
                uow.connection.execute("DELETE FROM principals WHERE kind='system'")
            host = self.setup_module.RuntimeHost(NS(database=holder.database, programs=holder.programs), holder.hooks)
            host.retire_worker()                    # nothing to retire: no error, nothing created
            with holder.database.read() as uow:
                self.assertEqual(uow.connection.execute("SELECT count(*) FROM principals WHERE kind='system'").fetchone()[0], 0)


class SwitchesTest(GoogleCase):
    """The agents that held ``manage_gmail`` before the conversion are switched on for Google by name, once."""

    def setUp(self):
        super().setUp()
        self.write("connection.json", RECORD)
        self.start()
        self.worker, self.coordinator = self.base.worker.principal_id, self.base.coordinator.principal_id

    def capabilities(self, agent, *names):
        with self.base.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.scope.global_capabilities',"
                                   "json(?)) WHERE agent_id=?", (json.dumps(list(names)), agent))

    def mark(self):
        self.write(SWITCH_FILE, {"format": 1})

    def apply(self):
        return google_carry_over.apply_switches(self.instance, self.base.database, self.found)

    def test_a_global_worker_that_held_the_capability_keeps_the_gmail_tools(self):
        self.capabilities(self.worker, "read_global_context", "manage_gmail")
        self.mark()
        self.assertEqual(sorted(self.apply()), sorted([self.worker]))
        self.assertTrue(self.found.is_on("google", self.worker))
        self.assertEqual(self.files(), ["connection.json"])               # the marker is used up
        self.assertEqual(self.apply(), [])

    def test_an_agent_without_the_capability_is_not_switched_on_and_neither_is_an_inactive_one(self):
        self.capabilities(self.coordinator, "read_global_context", "manage_gmail")
        with self.base.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET status='inactive', profile_json=json_set(profile_json,'$.status','inactive')"
                                   " WHERE agent_id=?", (self.coordinator,))
        self.mark()
        self.assertEqual(self.apply(), [])                                # no switch is recorded for anyone
        self.assertFalse(self.found.is_on("google", self.worker))         # a session is on only by a switch, never by default
        self.assertEqual(self.files(), ["connection.json"])

    def test_without_the_marker_nothing_is_switched(self):
        self.capabilities(self.worker, "manage_gmail")
        self.assertEqual(self.apply(), [])

    def test_a_switch_that_cannot_be_made_keeps_the_marker_for_the_next_start(self):
        self.capabilities(self.worker, "manage_gmail")
        self.mark()
        with mock.patch.object(type(self.found), "switch", side_effect=DomainError("operation_unavailable", "x")):
            self.apply()
        self.assertIn(SWITCH_FILE, self.files())
        self.assertEqual(self.apply(), [self.worker])
        self.assertNotIn(SWITCH_FILE, self.files())

    def test_a_role_the_manifest_does_not_allow_is_skipped(self):
        self.capabilities(self.worker, "manage_gmail")
        with self.base.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.role.id','learning-applier') "
                                   "WHERE agent_id=?", (self.worker,))
        self.mark()
        self.assertEqual(self.apply(), [])


if __name__ == "__main__":
    unittest.main()
