"""The Watcher sees the Signoff cards Ordubashy sees, and can do nothing to them (docs/WATCHER.md §2).

The seeded installation of ``test_watcher_together``, with the real engine and policy resolver. Ordubashy holds the mail
capability, and the WhatsApp and Gmail ``visible`` rules are the extensions' own, bound to Ordubashy. The cards are made-up
rows written to the store: a WhatsApp send, a mail send, a brief, an ordinary card and a send of an extension that is not
installed.
"""
import unittest
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut_google.gmail.hooks import Gmail
from qorqut_operations.contracts import DomainError, InvocationContext, InvocationOptions, Principal, new_id, plain
from qorqut_whatsapp.extension import WhatsApp

from qorqut.signoffs.ports import PrivateSignoffVisibility

import test_google_gmail_support as gmail_support
from test_watcher_together import seeded_installation

PRIVATE = ("whatsapp", "mail", "brief")
AT = "2026-12-01T09:00:00.000000Z"


class WatcherCards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime, cls.database, created, close = seeded_installation()
        cls.addClassCleanup(close)
        agents = created["agents"]
        cls.watcher, cls.ordubashy, cls.applier = agents["watcher"], agents["ordubashy"], agents["learning-applier"]
        cls.signoffs = cls.runtime.application.signoffs
        cls.session = new_id()
        with cls.database.transaction() as uow:
            # The grant that setting Gmail up makes on the coordinator's profile.
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_insert(profile_json,"
                                   "'$.scope.global_capabilities[#]','manage_gmail') WHERE agent_id=?", (cls.ordubashy,))
            uow.repository("principals").insert({"id": cls.session, "kind": "agent", "display_name": "Session"})
            uow.repository("agent_profiles", project_id=None).insert({
                "agent_id": cls.session, "principal_id": cls.session, "name": "session", "workspace": "/session",
                "status": "active", "profile_json": {
                    "name": "session", "status": "active", "role": {"id": "session"}, "runtime": "claude-code",
                    "scope": {"kind": "ecosystem", "global_capabilities": ["read_global_context"]}}})
        whatsapp = WhatsApp()
        whatsapp.operations = NS(bound_agent=lambda uow: cls.ordubashy)
        rules = {"whatsapp_send": whatsapp.visible,
                 "google_gmail_send": Gmail(NS(agent_id=lambda: cls.ordubashy)).visible}
        rule = patch.object(cls.signoffs, "ports",
                            replace(cls.signoffs.ports, narrowing=PrivateSignoffVisibility(rules)))
        rule.start()
        cls.addClassCleanup(rule.stop)
        with cls.runtime.owned_preparation():
            made = cls.runtime.application.invoke(
                cls.context(cls.ordubashy), "tasks_create", {"scope": "global", "title": "Order the blue paint"},
                InvocationOptions(idempotency_key=new_id()))
        assert made.status == "ok", plain(made.error)
        cls.task = plain(made.data)["task"]["id"]
        cls.cards = {
            "whatsapp": cls.card("whatsapp_send", "read_global_context"),
            "mail": cls.card("google_gmail_send", "manage_gmail"),
            "brief": cls.card("brief_submit", "read_global_context", category="input_request"),
            "ordinary": cls.card("tasks_update", "read_global_context"),
        }
        # Slack is not installed here: its card is hidden from every agent.
        cls.slack = cls.card("slack_send", "read_global_context", link=False)

    @classmethod
    def context(cls, agent_id):
        return cls.runtime.agent_context(Principal(agent_id, "agent"))

    @classmethod
    def card(cls, operation, capability, *, category="internal_change", link=True):
        identity = new_id()
        title = f"A pending {operation} card"
        form = {"title": title, "explanation": "Made up for this test.", "kind": "request", "selection_mode": "none",
                "response_policy": "owner_only"}
        with cls.database.transaction() as uow:
            uow.repository("signoffs", project_id=None).insert({
                "id": identity, "category": category, "request_key": identity, "review_scope_kind": "global",
                "proposer_principal_id": cls.ordubashy, "proposer_agent_id": cls.ordubashy,
                "initiated_by_principal_id": None, "operation_name": operation, "operation_version": 1,
                "proposal_revision": 1, "payload_hash": "0" * 64, "change_set": b"x",
                "preview_json": {"title": title, **({"input": form} if category == "input_request" else {})},
                "expected_targets_json": [], "affected_scope_json": {"kind": "global"},
                "policy_binding_json": {"operations": {operation: {"binding": {"global_capability": capability}}}},
                "state": "pending", "updated_sequence": uow.next_sequence("signoffs"), "created_at": AT})
            if link:
                cls.signoffs.sources.link(cls.context(cls.ordubashy), identity,
                                          {"type": "task", "id": cls.task, "project_id": None}, uow)
        return identity

    def ids(self, *names):
        return {self.cards[name] for name in names}

    def ok(self, agent_id, operation, arguments):
        result = self.runtime.application.invoke(self.context(agent_id), operation, {"scope": "global", **arguments})
        self.assertEqual(result.status, "ok", f"{operation}: {plain(result.error) if result.error else ''}")
        return plain(result.data)

    def pending(self, agent_id):
        return {item["id"] for item in self.ok(agent_id, "signoffs_list", {"states": ["pending"]})["items"]}

    @contextmanager
    def changed(self, sql, undo):
        with self.database.transaction() as uow:
            uow.connection.execute(sql)
        try:
            yield
        finally:
            with self.database.transaction() as uow:
                uow.connection.execute(*undo)

    def test_the_watcher_reads_the_cards_ordubashy_reads(self):
        everything = self.ids(*PRIVATE, "ordinary")
        self.assertEqual(self.pending(self.ordubashy), everything)
        self.assertEqual(self.pending(self.watcher), everything)
        for identity in everything:
            self.assertEqual(self.ok(self.watcher, "signoffs_get", {"signoff_id": identity})["signoff"]["id"], identity)
        linked = self.ok(self.watcher, "tasks_get", {"task_id": self.task})["task"]["input_requests"]
        self.assertEqual({entry.get("id") for entry in linked}, everything)
        self.assertEqual([entry for entry in linked if entry.get("unavailable")], [])

    def test_every_other_agent_sees_what_it_saw_before(self):
        self.assertEqual(self.pending(self.applier), self.ids("ordinary"))
        session = InvocationContext(Principal(self.session, "agent"), global_capabilities={"read_global_context"},
                                    profile_revision=1)
        with self.database.read() as uow:
            clause, params = self.signoffs._visibility(session, uow)
            seen = {row["id"] for row in uow.connection.execute(f"SELECT s.id FROM signoffs s WHERE {clause}", params)}
        self.assertEqual(seen, self.ids("ordinary"))

    def test_without_an_active_coordinator_the_watcher_sees_what_it_saw_before(self):
        for name, sql, undo in (
                ("none configured", "UPDATE installation SET management_coordinator_id=NULL WHERE id='service'",
                 ("UPDATE installation SET management_coordinator_id=? WHERE id='service'", (self.ordubashy,))),
                ("inactive", f"UPDATE agent_profiles SET status='inactive' WHERE agent_id='{self.ordubashy}'",
                 ("UPDATE agent_profiles SET status='active' WHERE agent_id=?", (self.ordubashy,)))):
            with self.subTest(coordinator=name), self.changed(sql, undo):
                self.assertEqual(self.pending(self.watcher), self.ids("ordinary"))

    def test_the_watcher_can_write_nothing_on_a_card_and_call_no_mail_tool(self):
        self.assertIn(self.cards["whatsapp"], self.pending(self.watcher))
        context = self.context(self.watcher)
        self.assertEqual(context.global_capabilities, frozenset({"read_global_context"}))
        registry, policy = self.runtime.application.registry, self.runtime.application.policy
        writes = [entry.name for entry in registry.entries()
                  if entry.name.startswith("signoffs_") and entry.effect_kind != "read"]
        self.assertIn("signoffs_comment", writes)
        mail = gmail_support.bare(gmail_support.FakeHost()).registry
        tools = [entry.name for entry in mail.entries() if entry.name.startswith("google_gmail_")]
        self.assertIn("google_gmail_send", tools)
        with self.database.read() as uow:
            for name in writes:
                try:
                    descriptor = registry.get(name)
                except DomainError:
                    continue  # A catalog name this installation has no handler for.
                self.assertEqual(policy.resolve(context, descriptor, (), uow).mode, "deny", name)
            for name in tools:
                with self.assertRaises(DomainError, msg=name) as refused:
                    policy.resolve(context, mail.get(name), (), uow)
                self.assertEqual(refused.exception.code, "forbidden", name)
        with self.runtime.owned_preparation():
            comment = self.runtime.application.invoke(
                context, "signoffs_comment", {"scope": "global", "signoff_id": self.cards["whatsapp"], "text": "No."},
                InvocationOptions(idempotency_key=new_id()))
            decision = self.signoffs.review(
                context, self.cards["mail"], decision="approve", proposal_revision=1, payload_hash="0" * 64,
                expected_status_revision=1, idempotency_key=new_id())
        self.assertEqual(plain(comment.error)["code"], "policy_denied")
        self.assertEqual(plain(decision.error)["code"], "forbidden")


if __name__ == "__main__":
    unittest.main()
