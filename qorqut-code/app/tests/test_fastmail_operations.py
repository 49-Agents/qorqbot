"""The ``fastmail_*`` operations: who may call them, what they read through the built-in engine, and how a change becomes an exact
held plan and a queued job that names the account by the engine's own id.

A real store, program registry, background authority and operation registry run the real ``FastmailOperations``; only the email
engine is a fake. Nothing here sends mail or reaches a network."""
import no_real_clients  # noqa: F401 - before every product import

import asyncio
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.background import BackgroundAuthority, ProgramRegistry
from qorqut_operations.contracts import (DomainError, InvocationContext, InvocationOptions, PolicyDecision, Principal, canonical_hash,
                                         new_id, plain)
from qorqut_operations.storage.repositories import decode_row

from qorqut.composition.catalog import add_extension_hooks
from qorqut.domains.tasks.ports import email_reference
from qorqut.extensions import Extension
from qorqut.composition.policy import resolve_operation_policy

from private_thread_runtime import Policy, build_runtime
from test_fastmail_program import Control
from test_fastmail_support import (ACCOUNT, ADDRESS, CAPABILITIES, IDENTITY, JMAP, FakeEngine, FakeHost, Provider, agent_context, bare,
                                   digest_of, message, path, routes, runtime)

from qorqut_fastmail import operations as ops
from qorqut_fastmail.client import NOT_CONNECTED
from qorqut_fastmail.extension import Fastmail, STATUSES, sending_policy
from qorqut_fastmail.operations import CAPABILITY, PROGRAM, SENDING
from qorqut_fastmail.program import FastmailMutationProgram, register as register_program
from qorqut.extension_private import PrivateFolder
from qorqut.instance_paths import InstancePaths
from qorqut.outbound_files.mail import owner_route

COMPOSE = {"account_id": ACCOUNT, "identity_id": "me", "from_address": ADDRESS, "to": ["friend@example.org"], "subject": "Hello",
           "body": "Hi there"}
READ_ARGS = {"fastmail_capabilities_get": {}, "fastmail_identities_list": {}, "fastmail_folders_list": {},
             "fastmail_messages_search": {"q": "x"}, "fastmail_message_get": {"message_id": "m1"},
             "fastmail_thread_get": {"thread_id": "t1"}, "fastmail_attachment_get": {"attachment_id": "a1", "message_id": "m1"},
             "fastmail_receipt_get": {"request_id": "r1"}}
MUTATION_ARGS = {
    "fastmail_message_update": {"account_id": ACCOUNT, "message_id": "m1", "seen": True, "expected_state": "s1"},
    "fastmail_message_delete": {"account_id": ACCOUNT, "message_id": "m1", "expected_state": "s1"},
    "fastmail_folder_create": {"account_id": ACCOUNT, "name": "Receipts"},
    "fastmail_folder_update": {"account_id": ACCOUNT, "folder_id": "F1", "name": "Bills", "expected_state": "f1"},
    "fastmail_folder_delete": {"account_id": ACCOUNT, "folder_id": "F1", "expected_state": "f1"},
    "fastmail_draft_create": dict(COMPOSE),
    "fastmail_draft_update": {**COMPOSE, "message_id": "d1", "expected_state": "s2"},
    "fastmail_send": dict(COMPOSE),
    "fastmail_reply": {**COMPOSE, "reply_message_id": "m1"},
    "fastmail_forward": {**COMPOSE, "forward_message_id": "m1"},
    "fastmail_vacation_set": {"account_id": ACCOUNT, "vacation": {"isEnabled": True, "textBody": "Away"}},
    "fastmail_masked_email_set": {"account_id": ACCOUNT, "masked_email": {"state": "enabled"}}}
TOOLS = (*READ_ARGS, *MUTATION_ARGS)


class Base(unittest.TestCase):
    """The operations registered on a fake engine. ``database = True`` gives a class a real store, registries and authority."""
    database = False

    def setUp(self):
        self.engine = FakeEngine(routes())
        self.engine.routes[("GET", path("metadata"))] = {**CAPABILITIES, "actions": [*CAPABILITIES["actions"], "masked_email_set"]}
        self.host = FakeHost(self.engine)
        if self.database:
            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            self.rt = runtime(Path(directory.name), self.host)
            self.addCleanup(self.rt.database.close)      # before the folder goes: Windows keeps an open file
        else:
            self.rt = bare(self.host)
        self.ops = self.rt.operations
        self.real_access = self.ops.access
        self.ops.access = lambda ctx, uow: None        # who may call is tested on its own, below

    def uow(self):
        return self.rt.database.read() if self.database else contextlib.nullcontext()

    def context(self):
        return agent_context(agent=self.rt.agent) if self.database else agent_context()

    def read(self, name, args=None, ctx=None):
        with self.uow() as uow:
            return self.ops.read(name, ctx or self.context(), args if args is not None else READ_ARGS[name], uow)

    def build(self, name, args=None, ctx=None):
        with self.uow() as uow:
            return self.ops.builder(name, ctx or self.context(), args if args is not None else MUTATION_ARGS[name], None, uow).build()


class CatalogTests(Base):
    def test_twenty_tools_all_named_fastmail_eight_reads_and_twelve_changes(self):
        self.assertEqual((len(ops.READS), len(ops.MUTATIONS)), (8, 12))
        self.assertEqual(len(set(TOOLS)), 20)
        self.assertEqual(set(TOOLS), set(ops.READS) | set(ops.MUTATIONS))
        self.assertTrue(all(name.startswith("fastmail_") for name in TOOLS))
        self.assertEqual(SENDING, {"fastmail_send", "fastmail_reply", "fastmail_forward"})
        self.assertEqual({entry.name for entry in ops.catalog_entries()}, set(TOOLS))

    def test_descriptors_install_on_an_open_registry_that_declared_the_catalog_entries_first(self):
        registry = OperationRegistry(ops.catalog_entries())
        holder = SimpleNamespace(programs=SimpleNamespace(), registry=registry, application=SimpleNamespace())
        ops.FastmailOperations(holder, object()).register(registry)

        self.assertEqual({entry.name for entry in registry.entries()}, set(TOOLS))
        for name in TOOLS:
            descriptor = registry.get(name)
            self.assertEqual(descriptor.scope_kinds, {"global"})
            self.assertEqual(descriptor.global_capability, CAPABILITY)
            self.assertEqual(descriptor.exposure, ops.EXPOSURE)
            self.assertEqual(descriptor.supports_signoff, name in SENDING)
            self.assertEqual(descriptor.effect_kind, "compound" if name in ops.MUTATIONS else "read")
            self.assertEqual(descriptor.default_mode, "signoff" if name in SENDING else "allow")
            self.assertEqual(descriptor.editable_fields, ("subject", "body") if name in SENDING else ())

    def test_the_extension_declares_the_same_tools_and_the_members_the_contract_admits(self):
        extension = Fastmail()
        declared = {entry.name for contribution in extension.catalog() for entry in contribution.entries}
        self.assertEqual(declared, set(TOOLS))
        self.assertEqual(extension.global_capabilities(), ("manage_fastmail",))
        self.assertEqual(sorted(extension.policy_rules()), sorted(SENDING))
        self.assertEqual(sorted(extension.global_discovery_operations()), sorted(SENDING))
        self.assertEqual(sorted(extension.signoff_outcomes()), sorted(SENDING))
        self.assertEqual(extension.operation_guidance(), {})
        self.assertEqual(extension.error_statuses(), STATUSES)
        self.assertTrue(all(code.startswith("fastmail_") for code in STATUSES))
        self.assertEqual({(route.method, route.path[-1]) for route in extension.owner_routes()},
                         {("POST", "fastmail_capabilities_get"), ("POST", "fastmail_message_get"), ("POST", "fastmail_thread_get"),
                          ("GET", "file")})
        # New mail comes from the engine's own arrival list: the extension has no arrival source of its own.
        self.assertIs(Fastmail.mail_arrival_sources, Extension.mail_arrival_sources)
        self.assertEqual(extension.mail_arrival_sources(), ())


class PolicyTests(unittest.TestCase):
    """A read-only agent is a profile whose per-tool settings deny the twelve changes: it may search and may not change anything."""

    def registry(self):
        extension = Fastmail()
        registry = OperationRegistry(ops.catalog_entries())
        add_extension_hooks(registry, capabilities=extension.global_capabilities(), policy_rules=extension.policy_rules(),
                            operation_guidance=extension.operation_guidance(), global_discovery=extension.global_discovery_operations())
        return registry

    def mode(self, name, overrides, defaults=None, scope="global"):
        return resolve_operation_policy(name, defaults or {}, overrides, self.registry(), role_id="ordubashy", scope=scope).mode

    def test_a_read_only_agent_searches_and_cannot_change_anything(self):
        overrides = {name: "deny" for name in ops.MUTATIONS}
        for name in ops.READS:
            self.assertNotEqual(self.mode(name, overrides), "deny", name)
        for name in ops.MUTATIONS:
            self.assertEqual(self.mode(name, overrides), "deny", name)

    def test_without_those_settings_the_changes_are_allowed_and_the_sends_always_wait_for_the_owner(self):
        for name in ops.MUTATIONS:
            self.assertEqual(self.mode(name, {}), "signoff" if name in SENDING else "allow", name)
        for name in SENDING:
            self.assertEqual(self.mode(name, {name: "allow"}), "signoff", name)
            self.assertEqual(self.mode(name, {name: "deny"}), "deny", name)
            self.assertEqual(self.mode(name, {}, scope="project"), "deny", name)

    def test_the_rule_is_the_extensions_own_and_a_deny_in_the_role_defaults_still_denies(self):
        self.assertEqual(sending_policy("fastmail_send", {"fastmail_send": "deny"}, {}, None, role_id="ordubashy", scope="global",
                                        resolve=None).mode, "deny")


class AccessTests(Base):
    database = True

    """``access`` is the account gate with the Fastmail capability, so a profile alone is not enough."""

    def check(self, ctx, *, coordinator=None, worker=False, profile=None):
        profile = profile or SimpleNamespace(data={"role": {"id": "ordubashy"}, "status": "active"}, scope=SimpleNamespace(kind="ecosystem"))
        self.rt.resolver = SimpleNamespace(profile=lambda principal, connection=None: (profile, None))
        self.ops.runtime = self.rt
        with self.rt.database.read() as uow, \
                mock.patch("qorqut.management.ManagementService._coordinator", return_value=coordinator), \
                mock.patch("qorqut.agents.session_access.is_session", return_value=worker):
            return self.real_access(ctx, uow)

    def refused(self, ctx, **kwargs):
        with self.assertRaises(DomainError) as raised:
            self.check(ctx, **kwargs)
        self.assertEqual(raised.exception.code, "forbidden")

    def test_the_configured_ordubashy_holding_the_capability_passes(self):
        agent = new_id()
        self.check(agent_context(agent=agent), coordinator=agent)

    def test_a_granted_global_worker_passes_but_only_with_the_capability(self):
        agent = new_id()
        profile = SimpleNamespace(data={"role": {"id": "session"}, "status": "active"}, scope=SimpleNamespace(kind="ecosystem"))
        self.check(agent_context(agent=agent), worker=True, profile=profile)
        self.refused(agent_context(capabilities=("read_global_context",), agent=agent), worker=True, profile=profile)

    def test_the_capability_alone_does_not_make_an_agent_a_mail_proxy(self):
        self.refused(agent_context(), coordinator=new_id(), worker=False)

    def test_a_project_scoped_call_and_a_stranger_are_refused_and_the_owner_passes(self):
        from qorqut_operations.contracts import InvocationContext, Principal
        agent = new_id()
        ctx = agent_context(agent=agent)
        self.refused(SimpleNamespace(project_id=new_id(), global_capabilities=ctx.global_capabilities, principal=ctx.principal,
                                     principal_kind="agent", principal_id=agent), coordinator=agent)
        owner = InvocationContext(Principal(self.rt.owner, "human"), global_capabilities=frozenset({CAPABILITY}))
        stranger = InvocationContext(Principal(new_id(), "human"), global_capabilities=frozenset({CAPABILITY}))
        self.check(owner)
        self.refused(stranger)

    def test_a_person_cannot_propose_a_send(self):
        from qorqut_operations.contracts import InvocationContext, Principal
        owner = InvocationContext(Principal(self.rt.owner, "human"), global_capabilities=frozenset({CAPABILITY}))
        self.ops.access = self.real_access
        self.rt.resolver = SimpleNamespace(profile=lambda principal, connection=None: (None, None))
        self.ops.runtime = self.rt
        with self.rt.database.read() as uow, self.assertRaises(DomainError) as raised:
            self.ops.builder("fastmail_send", owner, dict(COMPOSE), None, uow)
        self.assertEqual(raised.exception.code, "forbidden")
        self.assertIn("authorized agent", raised.exception.message)


class NotConnectedTests(Base):
    database = True

    def test_every_tool_refuses_with_the_same_fixed_message_naming_the_way_to_connect(self):
        self.host.connection_ = None
        seen = set()
        for name in TOOLS:
            with self.assertRaises(DomainError) as raised:
                (self.read if name in READ_ARGS else self.build)(name)
            self.assertEqual(raised.exception.code, "operation_unavailable", name)
            seen.add(raised.exception.message)
        self.assertEqual(seen, {NOT_CONNECTED})
        self.assertIn("extensions_setup", NOT_CONNECTED)
        self.assertEqual(self.engine.calls, [])


class ReadTests(Base):
    def test_the_account_view_names_the_connected_account_by_the_engines_id(self):
        result = self.read("fastmail_capabilities_get")
        self.assertEqual(result["account_id"], ACCOUNT)
        self.assertEqual(result["identities"], [IDENTITY])
        self.assertNotEqual(result["account_id"], JMAP)

    def test_a_search_proves_the_account_first_and_is_the_engines_answer(self):
        self.assertEqual(self.read("fastmail_messages_search", {"q": "x", "limit": 3})["ids"], ["m1"])
        self.assertEqual([call[:2] for call in self.engine.calls], [("GET", path("metadata")), ("GET", path("messages"))])
        self.assertEqual(self.engine.calls[-1][2], {"q": "x", "limit": 3})
        self.assertEqual(self.read("fastmail_folders_list")["state"], "f1")
        self.assertEqual(self.read("fastmail_identities_list")["identities"], [IDENTITY])
        self.assertEqual(self.read("fastmail_thread_get", {"thread_id": "t1", "limit": 5})["emailIds"], ["m1"])

    def test_a_message_read_returns_words_not_markup_and_source_keeps_the_original(self):
        html = "<html><body><div><p>Table for <b>two</b></p></div></body></html>"
        self.engine.routes[("GET", path("messages/m1"))] = {"message": message("m1", body={"contentType": "HTML", "content": html}),
                                                            "expected_state": "s1"}
        text = self.read("fastmail_message_get", {"message_id": "m1"})
        source = self.read("fastmail_message_get", {"message_id": "m1", "body_format": "source"})
        self.assertEqual(text["message"]["body"]["content"], "Table for two")
        self.assertEqual(text["expected_state"], "s1")
        self.assertEqual(source["message"]["body"]["content"], html)

    def newsletter(self, **fields):
        link = "https://news.example.com/open?u=" + "a1B2" * 30
        self.engine.routes[("GET", path("messages/m1"))] = {"message": message(
            "m1", body={"contentType": "HTML", "content": f'<html><body><a href="{link}">Offer</a></body></html>'}, **fields),
            "expected_state": "s1"}
        return link

    def body(self, result):
        return result["message"]["body"]["content"]

    def test_an_agent_sees_list_mail_with_short_links_and_the_full_ones_when_it_asks(self):
        link = self.newsletter(keywords={"$ismailinglist": True})
        short = self.read("fastmail_message_get", {"message_id": "m1"})
        self.assertEqual(self.body(short), "Offer <[cut link 1: https news.example.com/open]>")
        self.assertEqual((short["message"]["body"]["links_cut"], short["expected_state"]), (1, "s1"))
        full = self.read("fastmail_message_get", {"message_id": "m1", "body_format": "text"})
        self.assertEqual(self.body(full), f"Offer <{link}>")
        source = self.read("fastmail_message_get", {"message_id": "m1", "body_format": "source"})
        self.assertIn(f'href="{link}"', self.body(source))
        # A forward or reply keeps the provider's own body.
        self.assertIn(link, ops.forward_source(self.ops.client(), "m1")["body"]["content"])
        # Mail that is not list mail keeps its long link.
        self.newsletter(keywords={"$seen": True})
        self.assertEqual(self.body(self.read("fastmail_message_get", {"message_id": "m1"})), f"Offer <{link}>")

    def test_every_opened_mail_carries_the_reference_a_task_note_takes(self):
        identity = "M+1/a=b"
        self.engine.routes[("GET", path("messages/M%2B1%2Fa%3Db"))] = {"message": message(identity), "expected_state": "s1"}
        for body_format in ({}, {"body_format": "text"}, {"body_format": "source"}):
            reference = self.read("fastmail_message_get", {"message_id": identity, "account_id": JMAP, **body_format})[
                "message"]["note_ref"]
            self.assertEqual(reference["type"], "email")
            # The Task records' own check reads it back, with the engine's account id and not the one the caller named.
            self.assertEqual(email_reference(reference["id"]), ("fastmail", ACCOUNT, identity))

    def test_the_owners_own_view_keeps_full_links_and_gains_nothing(self):
        link = self.newsletter(keywords={"$canunsubscribe": True})
        owner = InvocationContext(Principal(new_id(), "human"), source="dashboard", global_capabilities=frozenset({CAPABILITY}))
        shown = self.read("fastmail_message_get", {"message_id": "m1"}, ctx=owner)
        self.assertEqual(self.body(shown), f"Offer <{link}>")
        self.assertNotIn("note_ref", shown["message"])

    def test_an_engine_that_names_another_account_than_the_connected_one_is_refused(self):
        self.engine.routes[("GET", path("metadata"))] = {**CAPABILITIES, "account_id": "fffffffffffffffff"}
        for name in ("fastmail_capabilities_get", "fastmail_messages_search", "fastmail_message_get"):
            with self.assertRaises(DomainError) as raised:
                self.read(name)
            self.assertEqual(raised.exception.code, "fastmail_account_mismatch", name)
        self.assertEqual([call[1] for call in self.engine.calls if call[1] != path("metadata")], [])

    def test_an_account_id_other_than_the_connected_one_is_refused_before_the_message_is_fetched(self):
        with self.assertRaises(DomainError) as raised:
            self.read("fastmail_message_get", {"message_id": "m1", "account_id": "fffffffffffffffff"})
        self.assertEqual(raised.exception.code, "fastmail_account_mismatch")
        self.assertNotIn(("GET", path("messages/m1")), [call[:2] for call in self.engine.calls])
        self.assertEqual(self.read("fastmail_message_get", {"message_id": "m1", "account_id": ACCOUNT})["expected_state"], "s1")

    def test_the_account_id_a_reference_made_before_the_conversion_names_still_opens_the_message(self):
        self.assertEqual(self.read("fastmail_message_get", {"message_id": "m1", "account_id": JMAP})["expected_state"], "s1")

    def test_an_engine_without_an_account_identity_is_refused(self):
        self.engine.routes[("GET", path("metadata"))] = {"actions": []}
        with self.assertRaises(DomainError) as raised:
            self.read("fastmail_capabilities_get")
        self.assertEqual(raised.exception.code, "external_result_invalid")

    def test_an_attachment_range_comes_back_as_base64_with_the_next_offset(self):
        self.engine.binary = {"content": b"hello", "headers": {"X-Attachment-Total": "12", "x-attachment-offset": "2"}}
        result = self.read("fastmail_attachment_get", {"attachment_id": "a1", "message_id": "m1", "offset": 2, "limit": 5})
        self.assertEqual(result, {"message_id": "m1", "attachment_id": "a1", "total": 12, "offset": 2, "next_offset": 7,
                                  "content_base64": base64.b64encode(b"hello").decode()})

    def test_an_attachment_range_that_does_not_fit_its_headers_is_refused(self):
        for headers in ({"X-Attachment-Total": "3", "X-Attachment-Offset": "0"}, {"X-Attachment-Total": "9"},
                        {"X-Attachment-Total": "9", "X-Attachment-Offset": "10"}, {"X-Attachment-Total": "x", "X-Attachment-Offset": "0"}):
            self.engine.binary = {"content": b"hello", "headers": headers}
            with self.assertRaises(DomainError) as raised:
                self.read("fastmail_attachment_get")
            self.assertEqual(raised.exception.code, "external_result_invalid")


class ReceiptTests(Base):
    database = True

    def test_a_receipt_read_asks_the_engine_and_a_missing_receipt_with_no_job_is_not_found(self):
        receipt = {"request_id": "r1", "state": "completed"}
        self.engine.routes[("GET", path("actions/r1"))] = receipt
        self.assertEqual(self.read("fastmail_receipt_get")["receipt"], receipt)
        self.engine.routes[("GET", path("actions/r1"))] = DomainError("operation_not_found", "x")
        with self.assertRaises(DomainError) as raised:
            self.read("fastmail_receipt_get")
        self.assertEqual(raised.exception.code, "not_found")

    def test_an_engine_that_cannot_be_asked_now_still_reports_the_jobs_own_state(self):
        self.engine.routes[("GET", path("metadata"))] = DomainError("fastmail_request_failed", "x", retryable=True)
        with self.assertRaises(DomainError) as raised:
            self.read("fastmail_receipt_get")                   # no job of that id: nothing to report instead
        self.assertEqual(raised.exception.code, "operation_unavailable")


class BuildTests(Base):
    database = True

    def test_a_reply_s_card_says_what_it_answers_and_who_else_gets_it_and_a_draft_needs_neither(self):
        def facts(name):
            with self.uow() as uow:
                plan = self.rt.registry.get(name).prepare(self.context(), MUTATION_ARGS[name], None, uow)
            return [(fact["label"], fact["text"]) for fact in plain(plan.preview)["facts"]]
        answers, recipient, *_ = facts("fastmail_reply")
        self.assertEqual(answers, ("Answers", "S · sender@example.net: “Booking” Table for two"))
        self.assertEqual(recipient[0], "Recipient")
        self.assertEqual(facts("fastmail_draft_create"), [])

    def test_a_search_and_a_send_proposal_go_through_the_engine_standing_in_for_fastmail(self):
        self.assertEqual(self.read("fastmail_messages_search", {"q": "booking"})["ids"], ["m1"])
        plan = self.build("fastmail_send")
        self.assertEqual(plan.operation_name, "fastmail_send")
        self.assertEqual(self.engine.posts(), [])           # a proposal posts nothing: only the owner's approval queues the job

    def test_a_proposal_asks_the_account_view_once_and_an_approval_asks_it_fresh(self):
        """prepare and validate_targets of one proposal share the engine's read unit, so its memo serves the second call;
        the owner's approval runs in a write unit, whose memo is never used, so it asks the engine again."""
        def metadata():
            return len([call for call in self.engine.calls if call[:2] == ("GET", path("metadata"))])
        for name in sorted(SENDING):
            before = metadata()
            with self.uow() as uow:
                plan = self.ops.builder(name, self.context(), MUTATION_ARGS[name], None, uow).build()
                self.ops.validate_targets(self.context(), plan, uow)
            self.assertEqual(metadata() - before, 1, name)
            before = metadata()
            with self.rt.database.transaction() as uow:
                self.ops.validate_targets(self.context(), plan, uow)
            self.assertEqual(metadata() - before, 1, name)

    def test_a_send_is_an_exact_plan_for_the_connected_account_with_one_queued_job(self):
        plan = self.build("fastmail_send")
        shown = plain(plan.preview)

        self.assertEqual(plan.operation_name, "fastmail_send")
        self.assertEqual(plain(plan.arguments), dict(COMPOSE))
        self.assertEqual(shown["title"], "Send email")
        (change,) = [item for item in shown["changes"] if item["kind"] == "structured"]
        self.assertEqual(change["resource"]["resource_type"], "fastmail_account")
        self.assertEqual(change["resource"]["resource_id"], ACCOUNT)
        fields = {field["path"]: field["after"] for field in change["fields"]}
        self.assertEqual((fields["from_address"], fields["to"], fields["subject"], fields["body"]),
                         (ADDRESS, ["friend@example.org"], "Hello", "Hi there"))
        self.assertEqual(shown["effects"], ["Approving queues this email for sending. Saving edits does not send it."])
        (job,) = [item for item in plan.changes if item.resource.resource_type == "jobs"]
        values = plain(job.values)
        self.assertEqual(values["kind"], PROGRAM)
        self.assertEqual(values["arguments_json"], {"scope": "global", "account_id": ACCOUNT, "operation": "fastmail_send", "arguments": dict(COMPOSE)})
        self.assertEqual(values["definition_ref_json"]["fastmail_operation"], "fastmail_send")

    def test_the_title_and_effects_carry_no_address_subject_or_body(self):
        for name in ("fastmail_send", "fastmail_reply", "fastmail_forward", "fastmail_draft_create", "fastmail_message_update"):
            shown = plain(self.build(name).preview)
            text = json.dumps([shown["title"], shown["effects"]])
            for secret in ("friend@example.org", "Hello", "Hi there", ADDRESS):
                self.assertNotIn(secret, text, name)

    def test_every_mutation_builds_and_its_job_names_the_engine_action(self):
        for name in MUTATION_ARGS:
            plan = self.build(name)
            (job,) = [item for item in plan.changes if item.resource.resource_type == "jobs"]
            self.assertEqual(plain(job.values)["arguments_json"]["operation"], name)
            self.assertEqual(plan.operation_name, name)
            self.assertEqual(plain(plan.arguments)["account_id"], ACCOUNT)

    def test_a_reply_and_a_forward_cannot_be_the_same_message(self):
        with self.assertRaises(DomainError) as raised:
            self.build("fastmail_reply", {**COMPOSE, "reply_message_id": "m1", "forward_message_id": "m1"})
        self.assertEqual(raised.exception.code, "validation_error")

    def test_a_forward_freezes_the_source_message_and_shows_it_to_the_owner(self):
        plan = self.build("fastmail_forward")
        (job,) = [item for item in plan.changes if item.resource.resource_type == "jobs"]
        source = {key: message("m1").get(key) for key in ("id", "from", "subject", "body", "attachments")}
        self.assertEqual(plain(job.values)["arguments_json"]["source_digest"], canonical_hash(source))
        effects = plain(plan.preview)["effects"]
        self.assertTrue(effects[0].startswith("Source body:\n"))
        self.assertIn("Table for two", effects[0])
        self.assertEqual(effects[1], "Source attachments: None")

    def test_a_forward_of_a_truncated_message_is_refused(self):
        self.engine.routes[("GET", path("messages/m1"))] = {"message": message("m1", bodyTruncated=True), "expected_state": "s1"}
        with self.assertRaises(DomainError) as raised:
            self.build("fastmail_forward")
        self.assertEqual(raised.exception.code, "invalid_plan")

    def test_the_sender_must_be_an_identity_of_the_account_without_an_automatic_bcc_or_reply_to(self):
        for args, code in (({**COMPOSE, "identity_id": "nobody"}, "fastmail_sender_identity_denied"),
                           ({**COMPOSE, "from_address": "other@example.com"}, "fastmail_sender_identity_mismatch")):
            with self.assertRaises(DomainError) as raised:
                self.build("fastmail_send", args)
            self.assertEqual(raised.exception.code, code)
        for flag in ({"bcc": "boss@example.com"}, {"replyTo": "desk@example.com"}):
            self.engine.routes[("GET", path("metadata"))] = {**CAPABILITIES, "identities": [{**IDENTITY, **flag}]}
            with self.assertRaises(DomainError) as raised:
                self.build("fastmail_send")
            self.assertEqual(raised.exception.code, "fastmail_sender_identity_denied")

    def test_an_account_that_does_not_advertise_the_action_is_refused(self):
        self.engine.routes[("GET", path("metadata"))] = {**CAPABILITIES, "actions": ["message_update"]}
        with self.assertRaises(DomainError) as raised:
            self.build("fastmail_send")
        self.assertEqual(raised.exception.code, "operation_unavailable")
        self.engine.routes[("GET", path("metadata"))] = {**CAPABILITIES, "actions": [action for action in CAPABILITIES["actions"] if action != "vacation_set"]}
        with self.assertRaises(DomainError) as raised:
            self.build("fastmail_vacation_set")
        self.assertEqual(raised.exception.code, "operation_unavailable")

    def test_a_named_account_other_than_the_connected_one_is_refused_and_the_old_name_of_it_is_not(self):
        with self.assertRaises(DomainError) as raised:
            self.build("fastmail_send", {**COMPOSE, "account_id": "fffffffffffffffff"})
        self.assertEqual(raised.exception.code, "fastmail_account_mismatch")
        plan = self.build("fastmail_send", {**COMPOSE, "account_id": JMAP})
        self.assertEqual(plain(plan.arguments)["account_id"], JMAP)       # what the owner reviewed stays as it was named

    def test_a_mail_needs_a_one_line_subject_and_a_body(self):
        for args in ({**COMPOSE, "subject": "a\nb"}, {**COMPOSE, "subject": "  "}, {**COMPOSE, "body": "  "}, {**COMPOSE, "body": "a\x00b"}):
            with self.assertRaises(DomainError) as raised:
                self.build("fastmail_send", args)
            self.assertEqual(raised.exception.code, "validation_error")

    def test_the_tools_name_no_error_code_without_the_extensions_prefix_or_a_host_default(self):
        host_wide = {"validation_error", "operation_unavailable", "provider_unavailable", "forbidden", "not_found", "invalid_plan",
                     "external_result_invalid", "external_failed", "external_unconfirmed"}
        source = (Path(ops.__file__)).read_text()
        import re
        codes = set(re.findall(r'DomainError\(\s*["\']([a-z_]+)["\']', source))
        self.assertTrue(all(code.startswith("fastmail_") or code in host_wide for code in codes), codes - host_wide)


class AttachmentTests(Base):
    """A mail takes files by their source. The copy made at the proposal is what the card shows and what is sent."""
    database = True

    def setUp(self):
        super().setUp()
        self.data = b"%PDF-1.4 the reviewed contract"
        self.file = self.rt.paths.agent_workspace(self.rt.agent) / "exports" / "contract.pdf"
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_bytes(self.data)
        self.digest = hashlib.sha256(self.data).hexdigest()

    def propose(self, name="fastmail_send", digest=None):
        args = {**MUTATION_ARGS[name], "attachments": [
            {"source": {"type": "workspace", "path": "exports/contract.pdf"}, "expected_sha256": digest or self.digest}]}
        self.rt.registry.bind_arguments(name, args)
        with self.rt.database.read() as uow:
            return self.ops.prepare(name, self.context(), args, None, uow)

    @staticmethod
    def job(plan):
        (change,) = [item for item in plan.changes if item.resource.resource_type == "jobs"]
        return plain(change.values)

    @staticmethod
    def shown(plan):
        return {field["path"]: field["after"] for field in plain(plan.preview)["changes"][0]["fields"]}["attachments"]

    def test_the_copy_made_at_the_proposal_is_shown_and_sent_whatever_happens_to_the_file(self):
        plan = self.propose()
        frozen = [{"filename": "contract.pdf", "content_type": "application/pdf", "size": len(self.data), "sha256": self.digest}]
        self.assertEqual(self.shown(plan), frozen)
        self.assertEqual(self.job(plan)["definition_ref_json"]["mail_files"], frozen)
        self.file.write_bytes(b"changed after the owner saw it")
        with self.rt.database.read() as uow:
            self.ops.validate_targets(self.context(), plan, uow)
            revised = self.ops.revise(self.context(), plan, {"subject": "Edited by the owner"}, uow)
        self.assertEqual(self.shown(revised), frozen)
        self.file.unlink()

        control = Control([], arguments=plain(revised.arguments))
        control.job["definition_ref_json"] = self.job(revised)["definition_ref_json"]
        control.service.app = SimpleNamespace(fastmail=self.ops)
        self.engine.routes[("POST", path("actions"))] = lambda params, body: {
            "request_id": body["request_id"], "account_id": ACCOUNT, "action": "send", "state": "completed", "updated_at": "t",
            "digest": digest_of(body), "result": {}}
        program = FastmailMutationProgram(self.rt.provider)
        program._authorize = lambda control, args, uow: None
        program.run(control, control.args)
        ((_, _, _, posted),) = self.engine.posts()
        self.assertEqual(posted["attachments"], [{"filename": "contract.pdf", "content_type": "application/pdf",
                                                  "sha256": self.digest, "data_base64": base64.b64encode(self.data).decode()}])

    def test_a_wrong_digest_too_many_bytes_and_a_lost_copy_are_refused(self):
        with self.assertRaises(DomainError) as raised:
            self.propose(digest="0" * 64)
        self.assertEqual(raised.exception.code, "checksum_mismatch")
        # The forwarded message's own files count, and the refusal says the size and the limit.
        self.engine.routes[("GET", path("messages/m1"))] = {"message": message("m1", attachments=[
            {"id": "a1", "name": "scan.pdf", "contentType": "application/pdf", "size": 20 * 1024 * 1024}]), "expected_state": "s1"}
        with self.assertRaises(DomainError) as raised:
            self.propose("fastmail_forward")
        self.assertIn("the limit is 20.0 MiB", raised.exception.message)
        self.assertIn("forwarded", raised.exception.message)
        plan = self.propose()
        (self.rt.extension_private("fastmail").path / "outbox" / self.digest).unlink()
        with self.rt.database.read() as uow, self.assertRaises(DomainError) as raised:
            self.ops.validate_targets(self.context(), plan, uow)
        self.assertEqual(raised.exception.code, "file_unavailable")

    def test_the_owner_opens_the_copy_and_it_stays_while_a_job_needs_it(self):
        plan = self.propose()
        route = owner_route(lambda: self.ops.outbox)
        request = SimpleNamespace(headers={}, query_params={"sha256": self.digest, "name": "contract.pdf"})
        answer = asyncio.run(route(None, request, None, "r1"))
        self.assertEqual((answer.body, answer.media_type), (self.data, "application/pdf"))
        with self.rt.database.transaction() as uow:
            self.ops.apply(self.context(), plan, uow)
        folder = self.rt.extension_private("fastmail").path / "outbox"
        (folder / ("e" * 64)).write_bytes(b"left over")
        for item in folder.iterdir():
            os.utime(item, (0, 0))
        with self.rt.database.read() as uow:
            self.ops.outbox.prune(uow, PROGRAM)
        self.assertEqual([item.name for item in folder.iterdir()], [self.digest])


class SentPolicy(Policy):
    """Sending waits for the owner, everything else runs; the one proposer is the fixture's coordinator."""

    def __init__(self, proposer):
        self.proposer = proposer

    def resolve(self, ctx, descriptor, targets, uow):
        return PolicyDecision("signoff" if descriptor.name in SENDING else "allow", "test",
                              {"global_capability": descriptor.global_capability})

    def context_for(self, principal_id, *args, **kwargs):
        if principal_id == self.proposer.principal_id:
            return self.proposer
        return super().context_for(principal_id, *args, **kwargs)


class WhatBecameOfAMailTests(unittest.TestCase):
    """The real Signoff path: what a proposal is told about mail like it, and what each call says of its mail."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.rt = rt = build_runtime(root)
        self.addCleanup(rt.database.close)
        self.engine = FakeEngine(routes())
        self.sent = []                                                  # what the mailbox's Sent folder holds
        folders = [*CAPABILITIES["folders"], {"id": "SENT", "name": "Sent", "role": "sent"}]
        self.engine.routes[("GET", path("metadata"))] = {**CAPABILITIES, "folders": folders}
        self.engine.routes[("GET", path("messages"))] = lambda params, body: {"ids": [item["id"] for item in self.sent]}
        self.coordinator = InvocationContext(rt.coordinator.principal, source="mcp", profile_revision=1,
                                             global_capabilities={"read_global_context", "manage_fastmail"})
        rt.application.policy = SentPolicy(self.coordinator)
        self.owner = InvocationContext(rt.owner.principal, source="dashboard", global_capabilities=self.coordinator.global_capabilities)
        programs, provider = ProgramRegistry(), Provider(FakeHost(self.engine))
        holder = SimpleNamespace(database=rt.database, programs=programs, registry=rt.application.registry, resolver=None,
                                 application=rt.application, paths=InstancePaths(root, {}), domains=None,
                                 extension_private=lambda extension_id: PrivateFolder(root, extension_id))
        self.ops = ops.FastmailOperations(holder, provider)
        self.ops.register(rt.application.registry)
        self.ops.access = lambda ctx, uow: None
        register_program(programs, provider)
        self.program = FastmailMutationProgram(provider)
        rt.application.fastmail = self.ops
        with rt.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json, '$.scope.global_capabilities', "
                                   "json(?)) WHERE agent_id=?",
                                   (json.dumps(sorted(self.coordinator.global_capabilities)), self.coordinator.principal_id))
            BackgroundAuthority(rt.database, programs).register_workers(uow)

    def call(self, name, args):
        result = self.rt.application.invoke(self.coordinator, name, args, InvocationOptions(idempotency_key=new_id()))
        self.assertIsNone(result.error, result.error and plain(result.error))
        return result

    def call_reject(self, proposal):
        with self.rt.database.transaction() as uow:
            uow.connection.execute("UPDATE signoffs SET state='rejected' WHERE id=?", (proposal.signoff["id"],))

    def approve(self, proposal):
        row = self.row("signoffs", proposal.signoff["id"])
        result = self.rt.signoffs.review(self.owner, row["id"], decision="approve", proposal_revision=row["proposal_revision"],
                                         payload_hash=row["payload_hash"], expected_status_revision=row["status_revision"],
                                         idempotency_key=new_id())
        self.assertEqual(result.status, "accepted", result.error and plain(result.error))
        self.rt.signoffs.run_one(row["id"])
        return self.row("signoffs", row["id"])["apply_result_json"]["data"]["job_id"]

    def row(self, table, identity):
        with self.rt.database.read() as uow:
            return decode_row(uow.connection.execute(f"SELECT * FROM {table} WHERE id=?", (identity,)).fetchone())

    def end(self, job_id, state, result, error=None):
        with self.rt.database.transaction() as uow:
            uow.connection.execute("UPDATE jobs SET state=?, result_json=?, error_json=? WHERE id=?",
                                   (state, json.dumps(result), error and json.dumps(error), job_id))

    def receipt(self, job_id, result, action="send"):
        value = {"request_id": job_id, "account_id": ACCOUNT, "action": action, "state": "completed", "digest": "0" * 64,
                 "updated_at": "t", "result": result}
        self.engine.routes[("GET", path("actions/" + job_id))] = value
        return value

    def test_a_like_mail_waiting_queued_or_sent_is_told_on_the_card_and_in_the_answer(self):
        first = self.call("fastmail_send", COMPOSE)
        self.assertEqual((first.status, first.warnings), ("signoff_required", ()))
        second = self.call("fastmail_send", {**COMPOSE, "subject": " hello ", "body": "Another wording"})
        (told,) = second.warnings
        self.assertIn("Same recipient and subject: waiting for approval, Signoff ", told)
        facts = self.row("signoffs", second.signoff["id"])["preview_json"]["facts"]
        self.assertIn("Same recipient and subject", [fact["label"] for fact in facts])

        job_id = self.approve(first)
        (told,) = self.call("fastmail_send", {**COMPOSE, "body": "A third wording"}).warnings
        self.assertIn(f"Same recipient and subject: not sent yet, job {job_id}; 1 more (Sent folder, signoffs_list)", told)

        receipt = self.receipt(job_id, {"draft_id": "d1", "submission": {"id": "s1"}})
        self.end(job_id, "succeeded", {"data": {"operation": "fastmail_send", "receipt": receipt}})
        answer = self.call("fastmail_receipt_get", {"request_id": job_id}).data
        self.assertEqual((answer["mail"], answer["sent_id"]), ("sent", "d1"))
        # Sent by hand in the mailbox: one with this subject, one with a subject that only contains it.
        self.sent = [{"id": "h1"}, {"id": "h2"}]
        for identity, subject in (("h1", "Hello"), ("h2", "Hello again")):
            self.engine.routes[("GET", path("messages/" + identity))] = {"message": message(
                identity, subject=subject, sentDateTime="2030-01-02T03:04:05Z",
                toRecipients=[{"emailAddress": {"address": "Friend@example.org", "name": ""}}])}
        (told,) = self.call("fastmail_send", {**COMPOSE, "body": "A fourth"}).warnings
        self.assertIn("sent, id in Sent h1", told)                 # two cards wait and d1 was sent: three more
        self.assertIn("; 3 more", told)
        self.assertEqual(self.call("fastmail_send", {**COMPOSE, "subject": "Something else"}).warnings, ())

    def test_a_reply_is_told_only_of_what_was_written_after_the_message_it_answers_arrived(self):
        reply = {**COMPOSE, "reply_message_id": "m1"}
        self.engine.routes[("GET", path("messages/s0"))] = {"message": message(
            "s0", subject="Hello", sentDateTime="2029-05-01T09:00:00Z",
            toRecipients=[{"emailAddress": {"address": "friend@example.org", "name": ""}}])}
        self.sent = [{"id": "s0"}]                                   # an earlier turn of the thread
        for arrived, told in (("2029-05-02T09:00:00Z", 0), ("2029-04-30T09:00:00Z", 1)):
            self.engine.routes[("GET", path("messages/m1"))] = {"message": message("m1", receivedDateTime=arrived),
                                                                "expected_state": "s1"}
            proposal = self.call("fastmail_reply", {**reply, "body": arrived})
            self.assertEqual(len(proposal.warnings), told, proposal.warnings)
            self.call_reject(proposal)
        self.assertIn("sent, id in Sent s0", proposal.warnings[0])

    def test_a_draft_is_queued_until_saved_and_an_unconfirmed_send_says_how_to_look_it_up(self):
        drafted = self.call("fastmail_draft_create", COMPOSE).data
        self.assertEqual(drafted["state"], "queued")
        answer = self.call("fastmail_receipt_get", {"request_id": drafted["job_id"]}) if self.engine.routes.setdefault(
            ("GET", path("actions/" + drafted["job_id"])), DomainError("operation_not_found", "none yet")) else None
        self.assertEqual(answer.data["mail"], "queued")
        self.receipt(drafted["job_id"], {"draft": {"id": "d9"}}, "create_draft")
        answer = self.call("fastmail_receipt_get", {"request_id": drafted["job_id"]}).data
        self.assertEqual((answer["mail"], answer["draft_id"]), ("draft saved", "d9"))

        job_id = self.approve(self.call("fastmail_send", COMPOSE))
        self.engine.routes[("GET", path("actions/" + job_id))] = DomainError("operation_not_found", "none")
        self.end(job_id, "failed", {"dispatch_intent": {"digest": "0" * 64}}, {"code": "external_unconfirmed", "message": "x"})
        answer = self.call("fastmail_receipt_get", {"request_id": job_id}).data
        self.assertEqual(answer["mail"], "not known")
        self.assertIn("fastmail_messages_search", answer["look_up"])
        (line,) = self.call("fastmail_send", {**COMPOSE, "body": "again"}).warnings
        self.assertIn(f"Same recipient and subject: maybe sent already (not confirmed), job {job_id}", line)


if __name__ == "__main__":
    unittest.main()
