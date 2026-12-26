"""The ``gmail_*`` operations: who may call them, what they read, and how a change becomes an exact held plan and a queued job.

A real store, program registry, background authority and operation registry run the real ``Gmail`` hooks; only the email
engine is a fake. Nothing here sends mail or reaches a network."""
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import base64
import contextlib
import hashlib
import json
import tempfile
import unittest

import sys
from pathlib import Path as _Path

# The Google extension is a built-in folder beside the host (qorqut-code/extensions/google, its code under code/); it is not
# installed in the test environment.
sys.path.insert(0, str(_Path(__file__).resolve().parents[2] / "extensions" / "google" / "code"))

from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import DomainError, canonical_hash, new_id, plain

from qorqut.extensions import Extension, ExtensionSet

from qorqut_google.gmail import CAPABILITY, OPERATIONS, PROGRAM, SENDING, Gmail
from qorqut_google.gmail import hooks as gmail_hooks, operations as ops
from qorqut_google.gmail.client import NOT_CONNECTED
from qorqut_google.gmail.program import GmailMutationProgram

from test_google_gmail_program import Control
from test_google_gmail_support import (ACCOUNT, ADDRESS, CAPABILITIES, IDENTITY, FakeEngine, FakeHost, agent_context, bare, digest_of, message,
                                       path, runtime)

COMPOSE = {"identity_id": "me", "from_address": ADDRESS, "to": ["friend@example.org"], "subject": "Hello", "body": "Hi there"}
READ_ARGS = {"google_gmail_capabilities_get": {}, "google_gmail_identities_list": {}, "google_gmail_folders_list": {}, "google_gmail_messages_search": {"q": "x"},
             "google_gmail_message_get": {"message_id": "m1"}, "google_gmail_thread_get": {"thread_id": "t1"},
             "google_gmail_attachment_get": {"attachment_id": "a1", "message_id": "m1"}, "google_gmail_receipt_get": {"request_id": "r1"}}
MUTATION_ARGS = {
    "google_gmail_message_update": {"message_id": "m1", "seen": True, "expected_state": "s1"},
    "google_gmail_folder_create": {"name": "Receipts"},
    "google_gmail_folder_update": {"folder_id": "Label_1", "name": "Bills", "expected_state": "f1"},
    "google_gmail_folder_delete": {"folder_id": "Label_1", "expected_state": "f1"},
    "google_gmail_draft_create": dict(COMPOSE),
    "google_gmail_draft_update": {**COMPOSE, "message_id": "d1", "expected_state": "s2"},
    "google_gmail_send": dict(COMPOSE),
    "google_gmail_reply": {**COMPOSE, "reply_message_id": "m1"},
    "google_gmail_forward": {**COMPOSE, "forward_message_id": "m1"}}


def routes():
    return {("GET", path("metadata")): CAPABILITIES, ("GET", path("folders")): {"state": "f1", "folders": CAPABILITIES["folders"]},
            ("GET", path("identities")): {"identities": [IDENTITY]}, ("GET", path("messages")): {"ids": ["m1"], "position": 0, "total": 1},
            ("GET", path("messages/m1")): {"message": message("m1"), "expected_state": "s1"},
            ("GET", path("threads/t1")): {"id": "t1", "emailIds": ["m1"], "position": 0, "total": 1, "has_more": False}}


class Base(unittest.TestCase):
    """The hooks registered on a fake engine. ``database = True`` gives a class a real store, registries and background authority."""
    database = False

    def setUp(self):
        self.engine = FakeEngine(routes())
        self.host = FakeHost(self.engine)
        if self.database:
            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            self.rt = runtime(Path(directory.name), self.host)
            self.addCleanup(self.rt.database.close)
        else:
            self.rt = bare(self.host)
        self.ops = self.rt.hooks.operations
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
    def test_seventeen_tools_all_named_gmail_and_none_that_deletes_mail_for_good(self):
        self.assertEqual(len(OPERATIONS), 17)
        self.assertEqual(len(set(OPERATIONS)), 17)
        self.assertTrue(all(name.startswith("google_gmail_") for name in OPERATIONS))
        self.assertFalse({"gmail_message_delete", "gmail_vacation_set", "gmail_masked_email_set", "google_gmail_message_delete",
                          "google_gmail_vacation_set", "google_gmail_masked_email_set"} & set(OPERATIONS))
        self.assertEqual(SENDING, {"google_gmail_send", "google_gmail_reply", "google_gmail_forward"})
        descriptions = {**{name: entry[1] for name, entry in ops.READS.items()}, **{name: entry[2] for name, entry in ops.MUTATIONS.items()}}
        self.assertEqual([name for name, text in descriptions.items() if "delete" in text.lower()], ["google_gmail_message_update", "google_gmail_folder_delete"])
        self.assertIn("Never deletes for good", descriptions["google_gmail_message_update"])

    def test_descriptors_install_on_an_open_registry_that_declared_the_catalog_entries_first(self):
        registry = OperationRegistry(ops.catalog_entries())

        Gmail(FakeHost()).register(SimpleNamespace(registry=registry, programs=SimpleNamespace(register=lambda program: program),
                                                   application=SimpleNamespace()))

        self.assertEqual({entry.name for entry in registry.entries()}, set(OPERATIONS))
        for name in OPERATIONS:
            descriptor = registry.get(name)
            self.assertEqual(descriptor.scope_kinds, {"global"})
            self.assertEqual(descriptor.global_capability, CAPABILITY)
            self.assertEqual(descriptor.exposure, ops.EXPOSURE)
            self.assertEqual(descriptor.supports_signoff, name in SENDING)
            self.assertEqual(descriptor.effect_kind, "compound" if name in ops.MUTATIONS else "read")
            self.assertEqual(descriptor.default_mode, "signoff" if name in SENDING else "allow")
            self.assertEqual(descriptor.editable_fields, ("subject", "body") if name in SENDING else ())
            self.assertEqual(descriptor.external_read, name in ops.READS)

    def test_the_catalog_contribution_is_one_for_the_google_owner(self):
        (contribution,) = Gmail(FakeHost()).catalog()

        self.assertIsInstance(contribution, CatalogContribution)
        self.assertEqual((contribution.owner, {entry.name for entry in contribution.entries}), ("google", set(OPERATIONS)))

    def test_the_capability_is_the_one_the_tools_need_and_nothing_else_is_asked_of_a_profile(self):
        self.assertEqual(Gmail(FakeHost()).global_capabilities(), ("manage_gmail",))

    def test_descriptions_are_short_and_their_total_is_reported(self):
        descriptions = [text for _, text in ops.READS.values()] + [entry[2] for entry in ops.MUTATIONS.values()]
        schemas = [json.dumps(entry[0], separators=(",", ":")) for entry in (*ops.READS.values(), *ops.MUTATIONS.values())]
        characters, schema_characters = sum(map(len, descriptions)), sum(map(len, schemas))

        self.assertEqual(len(descriptions), 17)
        self.assertLessEqual(max(map(len, descriptions)), 260)
        self.assertLess(characters / 4, 1000)
        self.assertLess(schema_characters / 4, 3000)
        print(f"\n[gmail tool text] descriptions {characters} chars ~ {characters / 4:.0f} tokens; "
              f"compact input schemas {schema_characters} chars ~ {schema_characters / 4:.0f} tokens", end=" ")


class PolicyAndHooksTests(Base):
    def test_a_send_always_waits_for_the_owner_unless_it_is_denied_or_not_global(self):
        decide = gmail_hooks.sending_policy
        for override in ({}, {"google_gmail_send": "allow"}, {"google_gmail_send": "signoff"}):
            decision = decide("google_gmail_send", {}, override, None, role_id="ordubashy", scope="global", resolve=None)
            self.assertEqual((decision.mode, decision.provenance), ("signoff", "gmail_owner_approval"))
        for override, scope in (({"google_gmail_send": "deny"}, "global"), ({}, "project")):
            self.assertEqual(decide("google_gmail_send", {}, override, None, role_id="ordubashy", scope=scope, resolve=None).mode, "deny")
        self.assertEqual(decide("google_gmail_send", {"google_gmail_send": "deny"}, {}, None, role_id="ordubashy", scope="global", resolve=None).mode, "deny")

    def test_hook_keys_are_this_extensions_own_operations(self):
        gmail = Gmail(FakeHost())

        self.assertEqual(set(gmail.policy_rules()), SENDING)
        self.assertEqual(set(gmail.signoff_outcomes()), SENDING)
        self.assertEqual(set(gmail.private_signoffs()), SENDING)
        self.assertEqual(set(gmail.global_discovery_operations()), SENDING)
        self.assertEqual(gmail.operation_guidance(), {})
        self.assertTrue(all(callable(value) for hook in (gmail.policy_rules(), gmail.signoff_outcomes(), gmail.private_signoffs())
                            for value in hook.values()))

    def test_a_held_mail_is_visible_to_the_bound_ordubashy_and_to_agents_holding_the_capability_only(self):
        bound = new_id()
        gmail = Gmail(FakeHost(agent=bound))

        self.assertTrue(gmail.visible(agent_context(capabilities=(), agent=bound), None))
        self.assertTrue(gmail.visible(agent_context(), None))
        self.assertFalse(gmail.visible(agent_context(capabilities=("read_global_context",)), None))
        self.assertFalse(gmail.visible(SimpleNamespace(principal_kind="human", principal_id=bound, global_capabilities=frozenset()), None))

    def test_the_host_accepts_the_hooks_and_they_collide_with_nothing_the_fastmail_extension_declares(self):
        gmail = Gmail(FakeHost())

        class Google(Extension):
            id = "google"
            catalog = lambda self: gmail.catalog()
            global_capabilities = lambda self: gmail.global_capabilities()
            global_discovery_operations = lambda self: gmail.global_discovery_operations()
            policy_rules = lambda self: gmail.policy_rules()
            private_signoffs = lambda self: gmail.private_signoffs()
            signoff_outcomes = lambda self: gmail.signoff_outcomes()
            operation_guidance = lambda self: gmail.operation_guidance()
            error_statuses = lambda self: gmail.error_statuses()
        selected = [Google()]
        import test_fastmail_support  # noqa: F401 - puts the Fastmail folder's code first on the path, whatever else is installed
        from qorqut_fastmail.extension import Fastmail, STATUSES
        from qorqut_fastmail.operations import CAPABILITY as FASTMAIL_CAPABILITY
        selected.append(Fastmail())

        composed = ExtensionSet(extensions=tuple(selected))

        self.assertEqual(composed.global_capabilities, {CAPABILITY, FASTMAIL_CAPABILITY})
        self.assertFalse(set(gmail.error_statuses()) & set(STATUSES))
        self.assertTrue(set(SENDING) <= set(composed.policy_rules))
        self.assertTrue({"fastmail_send", "google_gmail_send"} <= set(composed.policy_rules))
        self.assertEqual(composed.error_statuses["google_sender_identity_denied"], 403)


class AccessTests(Base):
    database = True

    """``access`` is the Fastmail account gate with the Gmail capability, so a profile alone is not enough."""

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

    def test_an_inactive_or_non_ecosystem_profile_is_refused(self):
        agent = new_id()
        self.refused(agent_context(agent=agent), coordinator=agent,
                     profile=SimpleNamespace(data={"role": {"id": "ordubashy"}, "status": "inactive"}, scope=SimpleNamespace(kind="ecosystem")))
        self.refused(agent_context(agent=agent), coordinator=agent,
                     profile=SimpleNamespace(data={"role": {"id": "ordubashy"}, "status": "active"}, scope=SimpleNamespace(kind="project")))

    def test_a_project_scoped_call_is_refused(self):
        agent = new_id()
        ctx = agent_context(agent=agent)
        self.refused(SimpleNamespace(project_id=new_id(), global_capabilities=ctx.global_capabilities, principal=ctx.principal,
                                     principal_kind="agent", principal_id=agent), coordinator=agent)

    def test_the_owner_passes_and_another_person_does_not(self):
        from qorqut_operations.contracts import InvocationContext, Principal
        owner = InvocationContext(Principal(self.rt.owner, "human"), global_capabilities=frozenset({CAPABILITY}))
        stranger = InvocationContext(Principal(new_id(), "human"), global_capabilities=frozenset({CAPABILITY}))
        self.check(owner)
        self.refused(stranger)

    def test_every_tool_refuses_without_the_capability(self):
        self.refused(agent_context(capabilities=("read_global_context",)))


class NotConnectedTests(Base):
    def test_every_tool_refuses_with_the_same_fixed_message_naming_google_setup(self):
        self.host.connection_ = None
        seen = set()

        for name in READS_AND_MUTATIONS:
            with self.assertRaises(DomainError) as raised:
                (self.read if name in READ_ARGS else self.build)(name)
            self.assertEqual(raised.exception.code, "operation_unavailable", name)
            seen.add(raised.exception.message)
        self.assertEqual(seen, {NOT_CONNECTED})
        self.assertIn("google_setup", NOT_CONNECTED)
        self.assertEqual(self.engine.calls, [])


READS_AND_MUTATIONS = (*READ_ARGS, *MUTATION_ARGS)


class ReadTests(Base):
    def test_the_account_view_names_the_connected_account_and_its_labels_and_identities(self):
        result = self.read("google_gmail_capabilities_get")

        self.assertEqual(result["account_id"], ACCOUNT)
        self.assertEqual([folder["id"] for folder in result["folders"]], ["INBOX", "ARCHIVE"])
        self.assertEqual(result["identities"], [IDENTITY])

    def test_search_folders_identities_and_threads_are_the_engines_answers(self):
        self.assertEqual(self.read("google_gmail_messages_search", {"q": "x", "limit": 3})["ids"], ["m1"])
        self.assertEqual(self.engine.calls[-1][2], {"q": "x", "limit": 3})
        self.assertEqual(self.read("google_gmail_folders_list")["state"], "f1")
        self.assertEqual(self.read("google_gmail_identities_list")["identities"], [IDENTITY])
        self.assertEqual(self.read("google_gmail_thread_get", {"thread_id": "t1", "limit": 5})["emailIds"], ["m1"])

    def test_a_message_read_returns_words_not_markup_and_source_keeps_the_original(self):
        html = "<html><body><div><p>Table for <b>two</b></p></div></body></html>"
        self.engine.routes[("GET", path("messages/m1"))] = {"message": message("m1", body={"contentType": "HTML", "content": html}),
                                                            "expected_state": "s1"}

        text = self.read("google_gmail_message_get", {"message_id": "m1"})
        source = self.read("google_gmail_message_get", {"message_id": "m1", "body_format": "source"})

        self.assertEqual(text["message"]["body"]["content"], "Table for two")
        self.assertTrue(text["message"]["body"]["markup_removed"])
        self.assertEqual(text["expected_state"], "s1")
        self.assertEqual(source["message"]["body"]["content"], html)

    def test_an_account_id_other_than_the_connected_one_is_refused_before_the_engine_is_asked(self):
        with self.assertRaises(DomainError) as raised:
            self.read("google_gmail_message_get", {"message_id": "m1", "account_id": "gffffffffffffffff"})

        self.assertEqual(raised.exception.code, "google_account_mismatch")
        self.assertEqual(self.engine.calls, [])
        self.assertEqual(self.read("google_gmail_message_get", {"message_id": "m1", "account_id": ACCOUNT})["expected_state"], "s1")

    def test_an_attachment_range_comes_back_as_base64_with_the_next_offset(self):
        self.engine.binary = {"content": b"hello", "headers": {"X-Attachment-Total": "12", "x-attachment-offset": "2"}}

        result = self.read("google_gmail_attachment_get", {"attachment_id": "a1", "message_id": "m1", "offset": 2, "limit": 5})

        self.assertEqual(result, {"message_id": "m1", "attachment_id": "a1", "total": 12, "offset": 2, "next_offset": 7,
                                  "content_base64": base64.b64encode(b"hello").decode()})

    def test_an_attachment_range_that_does_not_fit_its_headers_is_refused(self):
        for headers in ({"X-Attachment-Total": "3", "X-Attachment-Offset": "0"}, {"X-Attachment-Total": "9"},
                        {"X-Attachment-Total": "9", "X-Attachment-Offset": "10"}, {"X-Attachment-Total": "x", "X-Attachment-Offset": "0"}):
            self.engine.binary = {"content": b"hello", "headers": headers}
            with self.assertRaises(DomainError) as raised:
                self.read("google_gmail_attachment_get")
            self.assertEqual(raised.exception.code, "external_result_invalid")

    def test_a_result_that_is_too_large_is_refused(self):
        self.engine.routes[("GET", path("folders"))] = {"folders": ["x" * 1000] * 13000}

        with self.assertRaises(DomainError) as raised:
            self.read("google_gmail_folders_list")
        self.assertEqual(raised.exception.code, "external_result_invalid")

    def test_a_receipt_carries_the_job_state_and_survives_an_engine_that_cannot_be_asked(self):
        class Rows:
            def __init__(self, row):
                self.row = row

            def execute(self, sql, params):
                self.params = params
                return SimpleNamespace(fetchone=lambda: self.row)
        row = {"state": "succeeded", "attempts": 1, "error_json": None, "definition_ref_json": json.dumps({"gmail_operation": "gmail_send"}),
               "created_at": "t1", "updated_at": "t2"}
        uow = SimpleNamespace(connection=Rows(row))
        client = self.ops.client()

        self.engine.routes[("GET", path("actions/r1"))] = {"request_id": "r1", "state": "completed"}
        self.assertEqual(self.ops.receipt(client, "r1", uow)["receipt"]["state"], "completed")
        self.assertEqual(uow.connection.params, ("r1", PROGRAM))
        self.engine.routes[("GET", path("actions/r1"))] = DomainError("operation_unavailable", "down", retryable=True)
        result = self.ops.receipt(client, "r1", uow)
        self.assertEqual((result["receipt"], result["job"]["state"], result["job"]["operation"]), (None, "succeeded", "gmail_send"))
        uow.connection.row = None
        with self.assertRaises(DomainError):
            self.ops.receipt(client, "r1", uow)
        self.engine.routes[("GET", path("actions/r1"))] = DomainError("operation_not_found", "x")
        with self.assertRaises(DomainError) as raised:
            self.ops.receipt(client, "r1", uow)
        self.assertEqual(raised.exception.code, "not_found")


class BuildTests(Base):
    database = True

    def test_a_reply_s_card_says_what_it_answers_and_who_else_gets_it_and_a_draft_needs_neither(self):
        def facts(name):
            with self.uow() as uow:
                plan = self.rt.registry.get(name).prepare(self.context(), MUTATION_ARGS[name], None, uow)
            return [(fact["label"], fact["text"]) for fact in plain(plan.preview)["facts"]]
        answers, recipient, *_ = facts("google_gmail_reply")
        self.assertEqual(answers, ("Answers", "S · sender@example.net: “Booking” Table for two"))
        self.assertEqual(recipient[0], "Recipient")
        self.assertEqual(facts("google_gmail_draft_create"), [])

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
        plan = self.build("google_gmail_send")
        shown = plain(plan.preview)

        self.assertEqual(plan.operation_name, "google_gmail_send")
        self.assertEqual(plain(plan.arguments), COMPOSE)       # exactly the caller's arguments; the account is pinned in the job
        self.assertEqual(shown["title"], "Send Gmail message")
        (change,) = [item for item in shown["changes"] if item["kind"] == "structured"]
        self.assertEqual(change["resource"]["resource_type"], "gmail_account")
        fields = {field["path"]: field["after"] for field in change["fields"]}
        self.assertEqual((fields["from_address"], fields["to"], fields["subject"], fields["body"]),
                         (ADDRESS, ["friend@example.org"], "Hello", "Hi there"))
        self.assertEqual(shown["effects"], ["Approving queues this email for sending. Saving edits does not send it."])
        (job,) = [item for item in plan.changes if item.resource.resource_type == "jobs"]
        values = plain(job.values)
        self.assertEqual(values["kind"], PROGRAM)
        self.assertEqual(values["arguments_json"], {"scope": "global", "account_id": ACCOUNT, "operation": "gmail_send",
                                                    "arguments": COMPOSE})
        self.assertEqual(values["definition_ref_json"]["gmail_operation"], "gmail_send")
        self.assertEqual(self.engine.posts(), [])

    def test_the_title_and_effects_carry_no_address_subject_or_body(self):
        for name in ("google_gmail_send", "google_gmail_reply", "google_gmail_forward", "google_gmail_draft_create", "google_gmail_message_update"):
            shown = plain(self.build(name).preview)
            text = json.dumps([shown["title"], shown["effects"]])
            for secret in ("friend@example.org", "Hello", "Hi there", ADDRESS):
                self.assertNotIn(secret, text, name)

    def test_a_tidy_change_is_a_plan_without_a_send_and_a_draft_does_not_show_its_body(self):
        update = plain(self.build("google_gmail_message_update").preview)
        draft = plain(self.build("google_gmail_draft_create").preview)

        self.assertIn("never by sending again", update["effects"][-1])
        fields = {field["path"] for change in draft["changes"] if change["kind"] == "structured" for field in change["fields"]}
        self.assertNotIn("body", fields)
        self.assertIn("subject", fields)

    def test_every_mutation_builds_and_its_job_names_the_engine_action(self):
        for name, args in MUTATION_ARGS.items():
            plan = self.build(name)
            (job,) = [item for item in plan.changes if item.resource.resource_type == "jobs"]
            # The queued job names the program's own operation: the name the program froze before the tools were renamed.
            self.assertEqual(plain(job.values)["arguments_json"]["operation"], name.removeprefix("google_"))
            self.assertEqual(plan.operation_name, name)
            self.assertEqual(plain(job.values)["arguments_json"]["account_id"], ACCOUNT)
            self.assertEqual(plain(plan.arguments), args)

    def test_a_plan_made_without_account_id_is_bound_to_the_callers_arguments_and_pins_the_account_in_the_job(self):
        for name, args in MUTATION_ARGS.items():
            self.assertNotIn("account_id", args)
            plan = self.build(name, dict(args))
            self.assertEqual(canonical_hash(plain(plan.arguments)), canonical_hash(args), name)
            (job,) = [item for item in plan.changes if item.resource.resource_type == "jobs"]
            self.assertEqual(plain(job.values)["arguments_json"]["account_id"], ACCOUNT, name)
        shown = plain(self.build("google_gmail_send").preview)
        (change,) = [item for item in shown["changes"] if item["kind"] == "structured"]
        self.assertEqual(change["resource"]["resource_id"], ACCOUNT)

    def test_a_reply_and_a_forward_cannot_be_the_same_message(self):
        with self.assertRaises(DomainError) as raised:
            self.build("google_gmail_reply", {**COMPOSE, "reply_message_id": "m1", "forward_message_id": "m1"})
        self.assertEqual(raised.exception.code, "validation_error")

    def test_a_forward_freezes_the_source_message_and_shows_it_to_the_owner(self):
        plan = self.build("google_gmail_forward")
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
            self.build("google_gmail_forward")
        self.assertEqual(raised.exception.code, "invalid_plan")

    def test_the_sender_must_be_an_identity_of_the_account_without_an_automatic_bcc_or_reply_to(self):
        for args, code in (({**COMPOSE, "identity_id": "nobody"}, "google_sender_identity_denied"),
                           ({**COMPOSE, "from_address": "other@example.com"}, "sender_identity_mismatch")):
            with self.assertRaises(DomainError) as raised:
                self.build("google_gmail_send", args)
            self.assertEqual(raised.exception.code, code)
        for flag in ({"bcc": "boss@example.com"}, {"replyTo": "desk@example.com"}):
            self.engine.routes[("GET", path("metadata"))] = {**CAPABILITIES, "identities": [{**IDENTITY, **flag}]}
            with self.assertRaises(DomainError) as raised:
                self.build("google_gmail_send")
            self.assertEqual(raised.exception.code, "google_sender_identity_denied")

    def test_an_account_that_does_not_advertise_the_action_is_refused(self):
        self.engine.routes[("GET", path("metadata"))] = {**CAPABILITIES, "actions": ["message_update"]}

        with self.assertRaises(DomainError) as raised:
            self.build("google_gmail_send")
        self.assertEqual(raised.exception.code, "operation_unavailable")

    def test_a_named_account_other_than_the_connected_one_is_refused(self):
        with self.assertRaises(DomainError) as raised:
            self.build("google_gmail_send", {**COMPOSE, "account_id": "gffffffffffffffff"})
        self.assertEqual(raised.exception.code, "google_account_mismatch")

    def test_a_mail_needs_a_one_line_subject_and_a_body(self):
        for args in ({**COMPOSE, "subject": "a\nb"}, {**COMPOSE, "subject": "  "}, {**COMPOSE, "body": "  "}, {**COMPOSE, "body": "a\x00b"}):
            with self.assertRaises(DomainError) as raised:
                self.build("google_gmail_send", args)
            self.assertEqual(raised.exception.code, "validation_error")

    def test_every_address_is_checked_in_code_with_a_refusal_that_names_none_of_them(self):
        for args in ({**COMPOSE, "to": ["not-an-address"]}, {**COMPOSE, "cc": ["a b@example.com"]}, {**COMPOSE, "bcc": ["@example.com"]},
                     {**COMPOSE, "from_address": "plain"}):
            with self.assertRaises(DomainError) as raised:
                self.build("google_gmail_send", args)
            self.assertEqual((raised.exception.code, raised.exception.message), ("validation_error", "A sender or recipient address is not valid"))

    def test_only_an_agent_can_propose_a_send(self):
        from qorqut_operations.contracts import InvocationContext, Principal
        human = InvocationContext(Principal(self.rt.owner, "human"), global_capabilities=frozenset({CAPABILITY}))

        with self.assertRaises(DomainError) as raised:
            self.build("google_gmail_send", ctx=human)
        self.assertEqual(raised.exception.code, "forbidden")

    def test_without_the_program_worker_nothing_is_proposed_and_the_refusal_is_fixed(self):
        with self.rt.database.transaction() as uow:
            uow.connection.execute("DELETE FROM principals WHERE id=?", (self.rt.authority.worker_id(PROGRAM, uow),))

        with self.assertRaises(DomainError) as raised:
            self.build("google_gmail_send")
        self.assertEqual((raised.exception.code, raised.exception.message), ("operation_unavailable", ops.NO_WORKER))
        self.assertIn("google_setup", ops.NO_WORKER)

    def test_register_worker_creates_the_missing_worker_and_changes_nothing_else(self):
        with self.rt.database.transaction() as uow:
            worker = self.rt.authority.worker_id(PROGRAM, uow)
            uow.connection.execute("DELETE FROM principals WHERE id=?", (worker,))

        self.rt.hooks.register_worker()

        self.assertEqual(self.build("google_gmail_send").operation_name, "google_gmail_send")
        self.rt.hooks.register_worker()      # idempotent


class ApproveAndReviseTests(Base):
    database = True

    def apply(self, plan, ctx=None):
        with self.rt.database.transaction() as uow:
            return self.ops.apply(ctx or self.context(), plan, uow)

    def test_applying_a_send_queues_exactly_one_job_for_the_gmail_program_and_returns_its_id(self):
        plan = self.build("google_gmail_send")

        result = self.apply(plan)

        with self.rt.database.read() as uow:
            rows = [dict(row) for row in uow.connection.execute("SELECT id, kind, state, arguments_json FROM jobs")]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["id"], rows[0]["kind"], rows[0]["state"]), (result["job_id"], PROGRAM, "queued"))
        self.assertEqual(json.loads(rows[0]["arguments_json"])["arguments"]["subject"], "Hello")
        self.assertEqual(self.engine.posts(), [])

    def test_the_reviewed_plan_still_matches_its_job_and_a_changed_job_does_not(self):
        plan = self.build("google_gmail_send")
        with self.rt.database.read() as uow:
            self.ops.validate_targets(agent_context(), plan, uow)
            forged = SimpleNamespace(operation_name=plan.operation_name, arguments={**plain(plan.arguments), "body": "Send money"},
                                     changes=plan.changes)
            with self.assertRaises(DomainError) as raised:
                self.ops.validate_targets(agent_context(), forged, uow)
        self.assertEqual(raised.exception.code, "invalid_plan")

    def test_a_plan_that_names_no_account_or_a_changed_sender_is_refused_at_approval(self):
        plan = self.build("google_gmail_send")
        bare = {**plain(plan.arguments), "account_id": "gffffffffffffffff"}
        with self.rt.database.read() as uow:
            with self.assertRaises(DomainError) as raised:
                self.ops.validate_targets(agent_context(), SimpleNamespace(operation_name="google_gmail_send", arguments=bare, changes=plan.changes), uow)
            self.assertEqual(raised.exception.code, "invalid_plan")
            self.engine.routes[("GET", path("metadata"))] = {**CAPABILITIES, "identities": [{**IDENTITY, "email": "moved@example.com"}]}
            with self.assertRaises(DomainError) as raised:
                self.ops.validate_targets(agent_context(), plan, uow)
        self.assertEqual(raised.exception.code, "sender_identity_mismatch")

    def test_the_owner_may_revise_subject_and_body_while_recipients_and_sender_stay_frozen(self):
        plan = self.build("google_gmail_send")

        with self.rt.database.read() as uow:
            revised = self.ops.revise(agent_context(), plan, {"subject": "New subject", "body": "New body"}, uow)

        arguments = plain(revised.arguments)
        self.assertEqual((arguments["subject"], arguments["body"]), ("New subject", "New body"))
        self.assertEqual((arguments["to"], arguments["from_address"], arguments["identity_id"]),
                         (COMPOSE["to"], ADDRESS, "me"))
        (job,) = [item for item in revised.changes if item.resource.resource_type == "jobs"]
        self.assertEqual(plain(job.values)["arguments_json"]["arguments"]["subject"], "New subject")
        self.assertEqual(plain(job.values)["arguments_json"]["account_id"], ACCOUNT)
        self.assertNotEqual(job.resource.resource_id, [i for i in plan.changes if i.resource.resource_type == "jobs"][0].resource.resource_id)



class AttachmentTests(Base):
    """The same rules as Fastmail, plus what only Gmail has: the assembled message must fit."""
    database = True

    def propose(self, data, name="report.pdf"):
        file = self.rt.paths.agent_workspace(self.rt.agent) / "exports" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        args = {**COMPOSE, "attachments": [{"source": {"type": "workspace", "path": "exports/" + name},
                                            "expected_sha256": hashlib.sha256(data).hexdigest()}]}
        self.rt.registry.bind_arguments("google_gmail_send", args)
        return self.build("google_gmail_send", args)

    def test_the_send_posts_the_fixed_copy_and_a_mail_gmail_cannot_carry_is_refused(self):
        data = b"%PDF-1.4 report"
        plan = self.propose(data)
        (change,) = [item for item in plan.changes if item.resource.resource_type == "jobs"]
        control = Control([], arguments=plain(plan.arguments))
        control.job["definition_ref_json"] = plain(change.values)["definition_ref_json"]
        self.engine.routes[("POST", path("actions"))] = lambda params, body: {
            "request_id": body["request_id"], "account_id": ACCOUNT, "action": "send", "state": "completed", "updated_at": "t",
            "digest": digest_of(body), "result": {}}
        program = GmailMutationProgram(self.ops)
        program._authorize = lambda control, args, uow: None
        program.run(control, control.args)
        ((_, _, _, posted),) = self.engine.posts()
        self.assertEqual(posted["attachments"], [{"filename": "report.pdf", "content_type": "application/pdf",
                                                  "sha256": hashlib.sha256(data).hexdigest(),
                                                  "data_base64": base64.b64encode(data).decode()}])
        # 19 MiB is under the engine's 20 MiB for files, and still too large once Gmail's message is assembled.
        with self.assertRaises(DomainError) as raised:
            self.propose(bytes(19 * 1024 * 1024), name="large.bin")
        self.assertIn("Gmail takes 25.0 MiB", raised.exception.message)

    def test_a_card_whose_file_was_typed_into_the_call_cannot_be_approved(self):
        plan = self.build("google_gmail_send")
        old = SimpleNamespace(operation_name="google_gmail_send", changes=plan.changes, arguments={**plain(plan.arguments), "attachments": [
            {"filename": "a.txt", "content_base64": "eA==", "content_type": "text/plain", "sha256": "0" * 64}]})
        with self.rt.database.read() as uow, self.assertRaises(DomainError) as raised:
            self.ops.validate_targets(agent_context(), old, uow)
        self.assertEqual(raised.exception.code, "revision_conflict")


class SeveralAccountsTests(Base):
    """Two connected accounts: every call names or implies one, and none is ever guessed."""
    database = True
    SECOND, SECOND_ADDRESS = "gfedcba9876543210", "second@example.com"

    def setUp(self):
        super().setUp()
        self.host.further = [{"email": self.SECOND_ADDRESS, "account_id": self.SECOND}]
        identity = {**IDENTITY, "email": self.SECOND_ADDRESS}
        for (method, route), answer in routes().items():
            self.engine.routes[(method, route.replace(ACCOUNT, self.SECOND))] = answer
        self.engine.routes[("GET", f"/accounts/{self.SECOND}/metadata")] = {**CAPABILITIES, "account_id": self.SECOND,
                                                                           "identities": [identity]}

    def test_a_read_goes_to_the_named_account_and_none_is_guessed(self):
        listed = self.read("google_gmail_capabilities_get")
        self.assertEqual([item["account_id"] for item in listed["accounts"]], [ACCOUNT, self.SECOND])
        self.assertEqual(self.ops.read_outside("google_gmail_capabilities_get", self.context(), {}), listed)
        self.read("google_gmail_messages_search", {"account_id": self.SECOND, "q": "x"})
        self.assertEqual(self.engine.calls, [("GET", f"/accounts/{self.SECOND}/messages", {"q": "x"}, None)])
        for args, code in (({"q": "x"}, "validation_error"), ({"account_id": "gother", "q": "x"}, "google_account_mismatch")):
            with self.assertRaises(DomainError) as refused:
                self.read("google_gmail_messages_search", args)
            self.assertEqual(refused.exception.code, code)

    def test_a_mail_goes_from_the_account_of_its_sender_through_review_job_and_receipt(self):
        args = {**COMPOSE, "from_address": self.SECOND_ADDRESS}
        plan = self.build("google_gmail_send", args)
        with self.uow() as uow:
            self.ops.validate_targets(self.context(), plan, uow)
        with self.rt.database.transaction() as uow:
            job_id = self.ops.apply(self.context(), plan, uow)["job_id"]
        with self.uow() as uow:
            self.assertEqual(self.ops.job_account(uow, job_id), self.SECOND)
        self.engine.calls.clear()
        self.read("google_gmail_receipt_get", {"request_id": job_id})
        self.assertEqual(self.engine.calls[0][1], f"/accounts/{self.SECOND}/actions/{job_id}")
        # An alias is no account's address: the account has to be named.
        with self.assertRaises(DomainError) as refused:
            self.build("google_gmail_send", {**COMPOSE, "from_address": "alias@example.com"})
        self.assertEqual(refused.exception.code, "validation_error")
        # The job of an account that was disconnected still says what became of it.
        self.host.further = []
        self.assertEqual(self.read("google_gmail_receipt_get", {"request_id": job_id})["job"]["state"], "queued")

    def test_the_program_sends_from_the_account_of_the_job(self):
        control = Control([], arguments={**COMPOSE, "account_id": self.SECOND})
        control.args["account_id"] = self.SECOND
        self.engine.routes[("POST", f"/accounts/{self.SECOND}/actions")] = lambda params, body: {
            "request_id": body["request_id"], "account_id": self.SECOND, "action": body["action"], "state": "completed",
            "updated_at": "t", "digest": digest_of(body), "result": {}}
        program = GmailMutationProgram(self.ops)
        program._authorize = lambda *args: None
        program.run(control, control.args)
        self.assertEqual([call[1] for call in self.engine.posts()], [f"/accounts/{self.SECOND}/actions"])


class WhatBecameOfAMailTests(Base):
    """The shared rules are tested with Fastmail; here that the Gmail tools are wired to them, old job names included."""
    database = True

    def test_a_queued_send_is_told_to_a_like_proposal_and_its_receipt_says_sent(self):
        with self.rt.database.transaction() as uow:
            job_id = self.ops.apply(self.context(), self.build("google_gmail_send"), uow)["job_id"]
        with self.uow() as uow:
            plan = self.rt.registry.get("google_gmail_send").prepare(self.context(), MUTATION_ARGS["google_gmail_send"], None, uow)
        (told,) = [fact for fact in plain(plan.preview)["facts"] if fact.get("answer")]
        self.assertEqual(told["text"], f"not sent yet, job {job_id}")
        self.engine.routes[("GET", path("actions/" + job_id))] = {
            "request_id": job_id, "state": "completed", "result": {"draft_id": "r9", "submission": {"emailId": "m9"}}}
        inside = self.read("google_gmail_receipt_get", {"request_id": job_id})
        self.assertEqual(inside, self.ops.read_outside("google_gmail_receipt_get", self.context(), {"request_id": job_id}))
        self.assertEqual((inside["mail"], inside["sent_id"]), ("sent", "m9"))


OLD_PROGRAM_DIGEST = "35816595f0e785b6f682be424408a3427ca02a43f634e07df255404655a1ce8a"
OLD_JOB_OPERATIONS = ["gmail_draft_create", "gmail_draft_update", "gmail_folder_create", "gmail_folder_delete", "gmail_folder_update",
                      "gmail_forward", "gmail_message_update", "gmail_reply", "gmail_send"]


class OldNameTests(Base):
    """A Signoff held or a job queued before the tools were renamed names the old tool, and must still be delivered once."""
    database = True

    def apply(self, plan):
        with self.rt.database.transaction() as uow:
            return self.ops.apply(self.context(), plan, uow)

    def jobs(self):
        with self.rt.database.read() as uow:
            return [dict(row) for row in uow.connection.execute("SELECT id, kind, state, arguments_json, definition_ref_json FROM jobs")]

    def test_the_program_keeps_the_definition_a_queued_job_froze(self):
        definition = self.rt.programs.require(PROGRAM).definition
        self.assertEqual(definition["digest"], OLD_PROGRAM_DIGEST)       # a job is refused at dispatch if this changes
        self.assertEqual(definition["input_schema"]["properties"]["operation"]["enum"], OLD_JOB_OPERATIONS)

    def test_a_proposal_under_the_old_name_is_an_exact_plan_that_names_the_old_tool_throughout(self):
        plan = self.build("gmail_send", MUTATION_ARGS["google_gmail_send"])
        self.assertEqual(plan.operation_name, "gmail_send")
        (job,) = [item for item in plan.changes if item.resource.resource_type == "jobs"]
        values = plain(job.values)
        self.assertEqual(values["arguments_json"]["operation"], "gmail_send")
        self.assertEqual(values["definition_ref_json"]["gmail_operation"], "gmail_send")
        self.assertEqual(plain(plan.preview)["title"], "Send Gmail message")

    def test_the_plan_of_an_old_name_and_of_the_new_name_differ_only_in_that_name(self):
        old = self.build("gmail_send", MUTATION_ARGS["google_gmail_send"])
        new = self.build("google_gmail_send")
        self.assertEqual(plain(old.arguments), plain(new.arguments))
        old_job, new_job = ([plain(item.values) for item in plan.changes if item.resource.resource_type == "jobs"][0] for plan in (old, new))
        self.assertEqual(old_job["arguments_json"], new_job["arguments_json"])

    def test_a_held_mail_under_the_old_name_still_matches_its_job_and_a_changed_job_does_not(self):
        plan = self.build("gmail_send", MUTATION_ARGS["google_gmail_send"])
        with self.rt.database.read() as uow:
            self.ops.validate_targets(agent_context(), plan, uow)
            forged = SimpleNamespace(operation_name=plan.operation_name, arguments={**plain(plan.arguments), "body": "Send money"},
                                     changes=plan.changes)
            with self.assertRaises(DomainError) as raised:
                self.ops.validate_targets(agent_context(), forged, uow)
        self.assertEqual(raised.exception.code, "invalid_plan")

    def test_approving_a_held_mail_under_the_old_name_queues_exactly_one_job_for_the_gmail_program(self):
        result = self.apply(self.build("gmail_send", MUTATION_ARGS["google_gmail_send"]))
        (row,) = self.jobs()
        self.assertEqual((row["id"], row["kind"], row["state"]), (result["job_id"], PROGRAM, "queued"))
        self.assertEqual(json.loads(row["arguments_json"])["operation"], "gmail_send")
        self.assertEqual(self.engine.posts(), [])

    def test_the_owner_revising_a_held_mail_under_the_old_name_keeps_the_old_name_the_amend_check_compares(self):
        plan = self.build("gmail_reply", MUTATION_ARGS["google_gmail_reply"])
        with self.rt.database.read() as uow:
            revised = self.ops.revise(agent_context(), plan, {"subject": "New subject"}, uow)
        self.assertEqual(revised.operation_name, "gmail_reply")
        self.assertEqual(plain(revised.arguments)["subject"], "New subject")
        (job,) = [item for item in revised.changes if item.resource.resource_type == "jobs"]
        self.assertEqual(plain(job.values)["arguments_json"]["operation"], "gmail_reply")

    def test_every_mutation_builds_under_its_old_name_too(self):
        for name, args in MUTATION_ARGS.items():
            old = name.removeprefix("google_")
            plan = self.build(old, args)
            self.assertEqual(plan.operation_name, old)
            (job,) = [item for item in plan.changes if item.resource.resource_type == "jobs"]
            self.assertEqual(plain(job.values)["arguments_json"]["operation"], old)

    def test_a_send_is_known_by_both_names_to_the_one_gate_for_sending(self):
        for name in ("gmail_send", "gmail_reply", "gmail_forward"):
            self.assertIn(name, ops.OLD_SENDING)
        self.assertEqual({ops.canonical(name) for name in ops.OLD_SENDING}, SENDING)
        self.assertEqual(ops.canonical("google_gmail_send"), "google_gmail_send")


if __name__ == "__main__":
    unittest.main()
