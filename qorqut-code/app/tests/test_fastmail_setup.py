"""The Fastmail set-up without a terminal: the private store, the check with Fastmail's JMAP session, what accepting a token
does (the worker, the grant, the account for the email engine) and what disconnecting takes back. Fastmail, the email engine and
the installation are fakes (``httpx.MockTransport`` and small objects); nothing contacts Fastmail or any network. Every token
here is an obvious fake."""
import json
import logging
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut.extension_private import PrivateFolder
from qorqut_operations.background import ProgramRegistry
from qorqut_operations.background.authority import BackgroundAuthority
from qorqut_operations.contracts import DomainError

from test_fastmail_support import ACCOUNT, ADDRESS, JMAP, TOKEN, FakeEngine, FakeFastmail, session

from qorqut_fastmail import setup, store

AGENT = "6f0d8a52-3f4e-4f43-9a0e-2a1f6c1c9b01"
OTHER = "0000000000000000"


class FakeRuntimeHost:
    def __init__(self, engine=None):
        self.events, self.engine_, self.agent = [], engine if engine is not None else FakeEngine(), AGENT
        self.reactivated, self.grants, self.revokes, self.retired = [], [], [], 0
        self.worker_failure = self.grant_failure = self.revoke_failure = self.retire_failure = None

    def coordinator(self):
        return self.agent

    def engine(self):
        return self.engine_

    def register_worker(self, reactivate=False):
        if self.worker_failure:
            raise self.worker_failure
        self.events.append("worker")
        self.reactivated.append(reactivate)

    def retire_worker(self):
        if self.retire_failure:
            raise self.retire_failure
        self.events.append("retire")
        self.retired += 1

    def grant(self, agent_id):
        if self.grant_failure:
            raise self.grant_failure
        self.events.append("grant")
        self.grants.append(agent_id)
        return True

    def revoke(self, agent_id):
        if self.revoke_failure:
            raise self.revoke_failure
        self.events.append("revoke")
        self.revokes.append(agent_id)
        return True


class Base(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "instance"
        self.root.mkdir(mode=0o700)
        self.folder = PrivateFolder(self.root, "fastmail")
        self.fastmail, self.host = FakeFastmail(), FakeRuntimeHost()
        self.setup = setup.FastmailSetup(self.folder, setup.FIELDS, host=self.host, transport=self.fastmail.transport())

    def give(self, token=TOKEN):
        return self.setup.accept({"api_token": token})

    def files(self):
        return sorted(item.name for item in self.folder.path.iterdir()) if self.folder.path.exists() else []

    def connect(self):
        self.assertEqual(self.give().state, "ready")
        self.host.events.clear()
        self.fastmail.seen.clear()


class RefusedTokenTest(Base):
    def test_the_card_says_when_fastmail_refuses_the_saved_token(self):
        self.connect()
        account_id = self.setup.connection()["account_id"]
        for state, note in (("reconnect_required", setup.REFUSED), ("ready", "")):
            self.host.engine_ = NS(accounts=lambda: [{"account_id": account_id, "state": state}])
            self.assertEqual((self.setup.status().state, self.setup.status().note), ("ready", note))


class FreshTest(Base):
    def test_nothing_is_saved_or_contacted_before_a_token_is_handed_in(self):
        self.assertEqual((self.setup.status().state, self.setup.connection(), self.setup.accounts()), ("not_set_up", None, ()))
        self.assertEqual((self.files(), self.fastmail.seen, self.host.events), ([], [], []))
        self.assertFalse((self.root / "private").exists())

    def test_the_one_field_is_a_secret_api_token(self):
        [field] = setup.FIELDS
        self.assertEqual((field.id, field.label, field.secret), ("api_token", "Fastmail API token", True))
        self.assertEqual(self.setup.fields, ("api_token",))


class AcceptTest(Base):
    def test_a_token_fastmail_accepts_is_saved_with_the_address_and_the_account_it_named(self):
        status = self.give()
        self.assertEqual((status.state, status.note), ("ready", ""))
        self.assertEqual(self.files(), ["connection.json", "setup.json"])
        self.assertEqual(json.loads(self.folder.read("setup.json")), {"api_token": TOKEN})
        self.assertEqual(json.loads(self.folder.read("connection.json")), {"address": ADDRESS, "jmap_account_id": JMAP})
        for name in self.files():
            self.assertEqual(stat.S_IMODE(os.stat(self.folder.path / name).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.folder.path).st_mode), 0o700)

    def test_the_session_is_read_once_from_fastmails_own_address_with_the_token_as_a_bearer(self):
        self.give()
        self.assertEqual(self.fastmail.seen, [(setup.SESSION, "Bearer " + TOKEN)])
        self.assertEqual(setup.SESSION, "https://api.fastmail.com/jmap/session")

    def test_the_worker_is_made_active_and_the_grant_is_made_before_anything_is_saved(self):
        order = []
        original = self.folder.write
        self.folder.write = lambda name, data: (order.append("write " + name), original(name, data))[1]
        self.host.register_worker = lambda reactivate=False: order.append(("worker", reactivate))
        self.host.grant = lambda agent_id: order.append(("grant", agent_id))
        self.give()
        self.assertEqual(order, [("worker", True), ("grant", AGENT), "write setup.json", "write connection.json"])

    def test_the_connection_is_public_and_the_account_for_the_engine_has_exactly_three_keys(self):
        self.give()
        self.assertEqual(self.setup.connection(), {"address": ADDRESS, "jmap_account_id": JMAP, "account_id": ACCOUNT})
        self.assertNotIn(TOKEN, json.dumps(self.setup.connection()))
        self.assertEqual(self.setup.accounts(), ({"kind": "fastmail", "account_id": ACCOUNT, "api_token": TOKEN},))
        self.assertEqual(ACCOUNT, "f" + __import__("hashlib").sha256(JMAP.encode()).hexdigest()[:16])
        self.assertEqual(len(ACCOUNT), 17)

    def test_the_account_is_handed_to_the_engine_at_once_and_a_refusal_there_is_not_the_owners_trouble(self):
        self.give()
        self.assertEqual(self.host.engine_.put, [{"kind": "fastmail", "account_id": ACCOUNT, "api_token": TOKEN}])
        self.setup.disconnect()
        self.host.engine_.put_failure = DomainError("validation_error", "refused")
        with self.assertLogs("qorqut_fastmail.setup", logging.INFO) as logged:
            self.assertEqual(self.give().state, "ready")
        self.assertNotIn(TOKEN, "\n".join(logged.output))

    def test_a_token_that_replaces_another_account_takes_the_old_one_out_of_the_engine(self):
        self.give()
        self.fastmail.body = session(primaryAccounts={setup.MAIL: "unew"}, accounts={"unew": session()["accounts"][JMAP]})
        self.give("fake-fastmail-token-0002-abcdefghijklmnop")
        self.assertEqual(self.host.engine_.deleted, [ACCOUNT])
        self.assertEqual(self.setup.connection()["jmap_account_id"], "unew")

    def test_the_same_account_with_a_new_token_is_not_taken_out_of_the_engine(self):
        self.give()
        self.give("fake-fastmail-token-0002-abcdefghijklmnop")
        self.assertEqual(self.host.engine_.deleted, [])
        self.assertEqual(len(self.host.engine_.put), 2)
        self.assertEqual(self.setup.accounts()[0]["api_token"], "fake-fastmail-token-0002-abcdefghijklmnop")


class RefusalTest(Base):
    def refused(self, token=TOKEN, note=None, code=None):
        before = {name: self.folder.read(name) for name in self.files()}
        status = self.give(token)
        self.assertEqual(status.state, "needs_attention")
        if note is not None:
            self.assertEqual(status.note, note)
        self.assertEqual({name: self.folder.read(name) for name in self.files()}, before, "a refused token changes nothing")
        self.assertEqual(self.host.engine_.put, [])
        return status

    def test_fastmail_not_accepting_the_token_is_one_fixed_sentence_and_nothing_is_saved(self):
        self.fastmail.status = 401
        status = self.refused(note=setup.NOT_ACCEPTED)
        self.assertNotIn(TOKEN, status.note)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.host.events, [])

    def test_a_token_that_is_not_one_line_of_printable_characters_never_reaches_fastmail(self):
        for token in ("short", "has a space inside-0001", "line\nbreak-0001-abcdefgh", "tab\tseparated-0001", "x" * 513, "ünïcode-token-0001-abcdefgh"):
            self.refused(token, note=setup.WRONG_KIND)
        self.assertEqual(self.fastmail.seen, [])

    def test_a_read_only_token_or_one_without_sending_is_refused(self):
        read_only = session()
        read_only["accounts"][JMAP]["isReadOnly"] = True
        no_submission = session()
        no_submission["accounts"][JMAP]["accountCapabilities"].pop(setup.SUBMISSION)
        no_core = session()
        no_core["capabilities"].pop(setup.CORE)
        no_mail_account = session(primaryAccounts={})
        for body in (read_only, no_submission, no_core, no_mail_account, session(accounts={}), session(capabilities="x")):
            self.fastmail.body = body
            self.refused(note=setup.ACCESS_REQUIRED)

    def test_a_session_without_an_address_is_refused(self):
        for body in (session(username=""), session(username="no-at-sign"), session(username=None)):
            self.fastmail.body = body
            self.refused(note=setup.NO_IDENTITY)

    def test_a_fastmail_that_cannot_be_reached_or_answers_badly_is_unreachable_not_a_wrong_token(self):
        self.fastmail.unreachable = True
        self.refused(note=setup.UNREACHABLE)
        self.fastmail.unreachable = False
        for status, body in ((500, "{}"), (503, "{}"), (200, "not json"), (200, "[]"), (302, "{}")):
            self.fastmail.status, self.fastmail.body = status, body
            self.refused(note=setup.UNREACHABLE)

    def test_no_ordubashy_to_connect_it_for_is_refused_before_anything_is_saved(self):
        self.host.agent = None
        self.refused(note=setup.NO_ORDUBASHY)
        self.assertEqual(self.host.events, [])

    def test_a_worker_or_grant_that_fails_leaves_the_old_connection_untouched(self):
        self.connect()
        before = {name: self.folder.read(name) for name in self.files()}
        for name in ("worker_failure", "grant_failure"):
            setattr(self.host, name, DomainError("operation_unavailable", "x"))
            status = self.give("fake-fastmail-token-0002-abcdefghijklmnop")
            self.assertEqual(status.state, "needs_attention")
            self.assertEqual({item: self.folder.read(item) for item in self.files()}, before)
            setattr(self.host, name, None)

    def test_a_connection_that_was_ready_stays_ready_when_new_values_are_refused(self):
        self.connect()
        self.fastmail.status = 401
        status = self.give("fake-fastmail-token-0002-abcdefghijklmnop")
        self.assertEqual(status.state, "needs_attention")
        self.assertEqual(self.setup.status().state, "ready")
        self.assertEqual(self.setup.accounts()[0]["api_token"], TOKEN)

    def test_no_note_or_log_line_holds_the_token(self):
        with self.assertLogs("qorqut_fastmail.setup", logging.INFO) as logged:
            self.fastmail.status = 401
            notes = [self.give().note]
            self.fastmail.status = 200
            self.host.engine_.put_failure = RuntimeError(TOKEN)
            self.give()
            self.setup.disconnect()
        self.assertFalse([item for item in [*notes, *logged.output] if item and TOKEN in item])


class StatusTest(Base):
    def test_one_of_the_two_files_alone_needs_the_token_handed_in_again(self):
        self.connect()
        self.folder.remove("connection.json")
        self.assertEqual(self.setup.status().state, "needs_attention")
        self.assertEqual((self.setup.connection(), self.setup.accounts()), (None, ()))
        self.folder.write("connection.json", json.dumps({"address": ADDRESS, "jmap_account_id": JMAP}).encode())
        self.folder.remove("setup.json")
        self.assertEqual(self.setup.status().state, "needs_attention")

    def test_a_record_that_does_not_read_as_exactly_the_keys_needs_attention_and_is_never_used(self):
        self.connect()
        for bad in (b"not json", b"[]", json.dumps({"address": ADDRESS}).encode(),
                    json.dumps({"address": ADDRESS, "jmap_account_id": JMAP, "extra": "x"}).encode(),
                    json.dumps({"address": "", "jmap_account_id": JMAP}).encode()):
            self.folder.write("connection.json", bad)
            self.assertEqual(self.setup.status().state, "needs_attention")
            self.assertEqual((self.setup.connection(), self.setup.accounts()), (None, ()))

    def test_a_file_that_is_not_private_is_refused_and_never_read(self):
        self.connect()
        os.chmod(self.folder.path / "setup.json", 0o644)
        self.assertEqual(self.setup.status().state, "needs_attention")
        self.assertEqual(self.setup.accounts(), ())

    def test_status_alone_reads_no_network_and_asks_nothing_of_the_host(self):
        self.connect()
        self.setup.status()
        self.setup.connection()
        self.setup.accounts()
        self.assertEqual((self.fastmail.seen, self.host.events), ([], []))


class DisconnectTest(Base):
    def test_disconnecting_takes_back_the_engine_account_the_grant_and_the_worker_and_removes_both_files(self):
        self.connect()
        status = self.setup.disconnect()
        self.assertEqual(status.state, "not_set_up")
        self.assertEqual(self.files(), [])
        self.assertEqual(self.host.engine_.deleted, [ACCOUNT])
        self.assertEqual((self.host.revokes, self.host.retired), ([AGENT], 1))
        self.assertEqual((self.setup.connection(), self.setup.accounts()), (None, ()))

    def test_a_step_that_fails_does_not_stop_the_others_or_the_removal(self):
        self.connect()
        self.host.engine_.delete_failure = DomainError("operation_unavailable", "x")
        self.host.revoke_failure = RuntimeError(TOKEN)
        with self.assertLogs("qorqut_fastmail.setup", logging.INFO) as logged:
            self.assertEqual(self.setup.disconnect().state, "not_set_up")
        self.assertEqual((self.files(), self.host.retired), ([], 1))
        self.assertNotIn(TOKEN, "\n".join(logged.output))

    def test_a_record_that_cannot_be_read_is_still_removed(self):
        self.connect()
        self.folder.write("connection.json", b"not json")
        self.assertEqual(self.setup.disconnect().state, "not_set_up")
        self.assertEqual((self.files(), self.host.engine_.deleted), ([], []))

    def test_connecting_again_makes_the_retired_worker_active_again(self):
        self.connect()
        self.setup.disconnect()
        self.host.events.clear()
        self.host.reactivated.clear()
        self.give()
        self.assertEqual(self.host.reactivated, [True])

    def test_disconnecting_when_nothing_is_connected_is_harmless(self):
        self.assertEqual(self.setup.disconnect().state, "not_set_up")
        self.assertEqual(self.host.engine_.deleted, [])


class StoreTest(unittest.TestCase):
    def test_the_registry_id_is_f_and_sixteen_hex_characters_of_the_jmap_id_hash(self):
        self.assertEqual(store.registry_id("u1"), "f" + __import__("hashlib").sha256(b"u1").hexdigest()[:16])
        self.assertNotEqual(store.registry_id("u1"), store.registry_id("U1"))
        self.assertRegex(store.registry_id(JMAP), r"^f[0-9a-f]{16}$")

    def test_public_names_no_secret(self):
        record = {"address": ADDRESS, "jmap_account_id": JMAP, "api_token": TOKEN}
        self.assertEqual(sorted(store.public(record)), ["account_id", "address", "jmap_account_id"])


class RuntimeHostTest(unittest.TestCase):
    """What connecting needs from the running installation: the program's worker and the owner's grant on Ordubashy's profile."""

    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from private_thread_runtime import build_runtime
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.rt = build_runtime(Path(directory.name))
        self.addCleanup(self.rt.database.close)
        self.calls, self.answer = [], NS(status="ok", error=None)
        self.programs = ProgramRegistry()
        from qorqut_fastmail import program
        program.register(self.programs, object())
        self.programs.freeze()
        self.authority = BackgroundAuthority(self.rt.database, self.programs)
        self.runtime = NS(database=self.rt.database, programs=self.programs, registry=NS(extension_global_capabilities=frozenset({"manage_fastmail"})),
                          application=NS(invoke=lambda *args: self.calls.append(args) or self.answer))
        self.host = setup.RuntimeHost(self.runtime)
        self.agent = self.rt.coordinator.principal_id

    def worker(self):
        with self.rt.database.read() as uow:
            identity = self.authority.worker_id("fastmail.account_mutation", uow)
            row = uow.repository("principals").get(identity)
        return None if row is None else bool(row["active"])

    def scope(self, capabilities):
        with self.rt.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.scope.global_capabilities',json(?)) "
                                   "WHERE agent_id=?", (json.dumps(capabilities), self.agent))

    def test_the_configured_ordubashy_is_the_one_it_is_connected_for(self):
        self.assertEqual(self.host.coordinator(), self.agent)

    def test_the_worker_is_created_once_retired_on_disconnect_and_made_active_only_when_asked(self):
        self.assertIsNone(self.worker())
        self.host.register_worker()
        self.assertTrue(self.worker())
        self.assertTrue(self.host.retire_worker())
        self.assertFalse(self.worker())
        self.assertFalse(self.host.retire_worker())                      # nothing left to retire
        self.host.register_worker()
        self.assertFalse(self.worker(), "an inactive worker stays inactive unless connecting asks for it again")
        self.host.register_worker(reactivate=True)
        self.assertTrue(self.worker())

    def test_the_owner_adds_the_capability_through_agents_update_at_the_profiles_revision(self):
        self.scope(["read_global_context"])
        self.assertTrue(self.host.grant(self.agent))
        (context, operation, arguments, options), = self.calls
        self.assertEqual(operation, "agents_update")
        self.assertEqual(arguments, {"agent_id": self.agent, "changes": {"scope": {"kind": "ecosystem",
                                     "global_capabilities": ["manage_fastmail", "read_global_context"]}}})
        with self.rt.database.read() as uow:
            revision = uow.connection.execute("SELECT revision FROM agent_profiles WHERE agent_id=?", (self.agent,)).fetchone()[0]
            owner = uow.repository("installation").get("service")["owner_principal_id"]
        self.assertEqual((options.expected_revision, context.principal_id, context.principal_kind), (revision, owner, "human"))
        self.assertIn("manage_fastmail", context.global_capabilities)
        self.assertIn(self.agent, options.idempotency_key)

    def test_a_profile_that_has_it_is_left_alone_and_a_capability_the_installation_does_not_know_is_not_asked_for(self):
        self.scope(["read_global_context", "manage_fastmail"])
        self.assertFalse(self.host.grant(self.agent))
        self.scope(["read_global_context"])
        self.runtime.registry.extension_global_capabilities = frozenset()
        self.assertFalse(self.host.grant(self.agent))
        self.assertEqual(self.calls, [])

    def test_taking_it_back_keeps_every_other_capability_and_ignores_a_profile_without_it(self):
        self.scope(["read_global_context", "manage_fastmail"])
        self.assertTrue(self.host.revoke(self.agent))
        self.assertEqual(self.calls[0][2]["changes"]["scope"]["global_capabilities"], ["read_global_context"])
        self.calls.clear()
        self.scope(["read_global_context"])
        self.assertFalse(self.host.revoke(self.agent))
        self.assertEqual(self.calls, [])

    def test_a_refusal_is_a_fixed_error_and_a_missing_profile_is_not_found(self):
        self.scope(["read_global_context"])
        self.answer = NS(status="rejected", error=NS(message="x " + TOKEN))
        with self.assertRaises(DomainError) as caught:
            self.host.grant(self.agent)
        self.assertNotIn(TOKEN, str(caught.exception))
        with self.assertRaises(DomainError) as caught:
            self.host.grant(OTHER)
        self.assertEqual(caught.exception.code, "not_found")


if __name__ == "__main__":
    unittest.main()
