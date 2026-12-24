"""WhatsApp reading and sending on a real store with the real Signoff path: who may read, propose and see the approval, the
proposal that sends nothing, approval that queues one job, the program that sends once, and a send already made that is not
made again. The connector is a stand-in in memory; nothing contacts WhatsApp."""
from dataclasses import replace
import json
import unittest

from qorqut.extensions import ExtensionSet
from qorqut.signoffs.ports import PrivateSignoffVisibility
from qorqut_operations.background.programs import ProgramPending, ProgramResult
from qorqut_operations.contracts import DomainError, new_id, plain

from whatsapp_runtime import CHAT, READ, OPERATION, REF, TEXT, Env, request_id
from qorqut_whatsapp.extension import WhatsApp
from qorqut_whatsapp.operations import NOT_SET_UP


def other_contexts(env):
    return (("owner", env.owner), ("general worker", env.worker), ("other ordubashy", env.rt.other),
            ("project scope", replace(env.coordinator, project_id=new_id())),
            ("delegated", replace(env.coordinator, delegation_binding_id=new_id(), delegation_assignment_id=new_id(),
                                  delegation_generation=1)))


class AccessTest(unittest.TestCase):
    def test_only_the_bound_global_ordubashy_passes(self):
        env = Env(self)
        self.assertEqual(env.access(env.coordinator)["agent_id"], env.coordinator.principal_id)
        for who, ctx in other_contexts(env):
            with self.subTest(who), self.assertRaises(DomainError) as raised:
                env.access(ctx)
            self.assertEqual(raised.exception.code, "forbidden")

    def test_without_a_binding_it_is_one_fixed_refusal_and_nothing_is_asked(self):
        env = Env(self, linked=False)
        for name, args in ((OPERATION, {"chat_id": CHAT, "text": TEXT}), (READ, {"action": "status"})):
            result = env.invoke(name, args)
            self.assertEqual((plain(result.error)["code"], plain(result.error)["message"]), ("operation_unavailable", NOT_SET_UP))
        self.assertEqual((env.world["calls"], env.world["reads"]), ([], []))
        self.assertNotIn("whatsapp_setup", NOT_SET_UP)
        self.assertIn("extensions_setup", NOT_SET_UP)

    def test_the_binding_decides_who_is_bound(self):
        env = Env(self)
        with env.rt.database.read() as uow:
            self.assertEqual(env.operations.bound_agent(uow), env.coordinator.principal_id)
        with env.rt.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET status='inactive' WHERE agent_id=?", (env.coordinator.principal_id,))
        with env.rt.database.read() as uow:
            self.assertIsNone(env.operations.bound_agent(uow))
        self.assertNotEqual(env.code(READ, {"action": "status"}), "ok")
        self.assertEqual(env.world["reads"], [])

    def test_a_binding_that_cannot_be_read_hides_everything(self):
        env = Env(self)
        from qorqut_whatsapp import binding
        binding.root_binding(env.root).chmod(0o644)
        with env.rt.database.read() as uow:
            self.assertIsNone(env.operations.bound_agent(uow))
        self.assertEqual(env.world["calls"], [])


class ReadTest(unittest.TestCase):
    def test_the_bound_ordubashy_reads_through_the_binding_socket_and_nobody_else_does(self):
        env = Env(self)
        answer = env.ok(READ, {"action": "messages", "chat_id": CHAT, "limit": 5})
        self.assertEqual(answer["echo"], {"action": "messages", "chat_id": CHAT, "limit": 5})
        [(socket, _)] = env.world["reads"]
        self.assertEqual(socket, str(env.root / "run" / "wa" / "read.sock"))
        self.assertEqual(env.code(READ, {"action": "status"}, env.worker), "policy_denied")
        self.assertEqual(env.code(READ, {"action": "status"}, env.rt.other), "forbidden")
        self.assertNotEqual(env.code(READ, {"action": "status"}, env.owner), "ok")
        self.assertEqual(len(env.world["reads"]), 1)

    def test_search_preview_and_full_read_recheck_current_visibility(self):
        from unittest.mock import Mock
        from qorqut_whatsapp import privacy

        env = Env(self)
        msg = {"id": "M1", "chat_id": CHAT, "sent_at": 10, "text": "x" * 900 + " address"}
        client = Mock()
        client.read.return_value = {"messages": [msg], "next_before": "older"}
        env.operations.reader_factory = lambda socket: client
        found = env.ok(READ, {"action": "messages", "chat_id": CHAT, "query": "address", "sent_from": 5, "sent_until": 11})
        preview, = found["messages"]
        self.assertIn("address", preview["text"])
        self.assertTrue(preview["text_truncated"])
        self.assertNotIn("sent_until", client.read.call_args.args[0])
        exact = {"action": "messages", "chat_id": CHAT, "message_id": preview["id"], "sent_at": preview["sent_at"]}
        self.assertEqual(env.ok(READ, exact), {"messages": [msg]})
        self.assertEqual(client.read.call_args.args[0]["limit"], 1)
        self.assertEqual(env.code(READ, exact, env.worker), "policy_denied")
        for mode in ("hidden", "send_only"):
            privacy.write(env.root, [{"chat_id": CHAT, "aliases": [], "mode": mode, "name": "Test"}])
            self.assertEqual(env.ok(READ, exact), {"messages": []})

    def test_a_read_only_binding_reads_and_does_not_send(self):
        env = Env(self, version=1)
        self.assertEqual(env.ok(READ, {"action": "status"})["echo"], {"action": "status"})
        self.assertEqual(env.code(OPERATION, {"chat_id": CHAT, "text": TEXT}), "operation_unavailable")

    def test_the_read_is_read_only_global_and_for_the_agent_tool_server(self):
        env = Env(self)
        descriptor = env.rt.application.registry.get(READ)
        self.assertEqual((descriptor.effect_kind, descriptor.supports_signoff, set(descriptor.exposure), set(descriptor.scope_kinds)),
                         ("read", False, {"mcp"}, {"global"}))
        self.assertEqual(sorted(plain(descriptor.input_schema)["properties"]),
                         ["action", "after", "after_chat", "before", "chat_id", "full_text", "limit",
                          "message_id", "query", "sent_at", "sent_from", "sent_until", "since", "text_offset"])
        self.assertEqual(plain(descriptor.input_schema)["required"], ["action"])
        self.assertIn("This tool never sends", descriptor.description)

    def test_the_policy_keeps_the_read_to_ordubashy(self):
        from qorqut_whatsapp.extension import read_policy
        self.assertIsNone(read_policy(READ, {}, {}, None, role_id="ordubashy", scope="global", resolve=None))
        for role in ("global-worker", "learning-applier"):
            decision = read_policy(READ, {READ: "allow"}, {READ: "allow"}, None, role_id=role, scope="global", resolve=None)
            self.assertEqual(decision.mode, "deny", role)


class ProposalTest(unittest.TestCase):
    def test_a_proposal_creates_a_signoff_and_sends_nothing(self):
        env = Env(self)
        row = env.propose()
        self.assertEqual((row["operation_name"], row["state"]), (OPERATION, "pending"))
        self.assertEqual(env.world["sent"], [])
        self.assertEqual([name for name, _ in env.world["calls"]], ["account", "chat"])
        text = json.dumps({key: row[key] for key in ("title", "summary", "effects_json") if key in row}, default=str)
        for private in (TEXT, CHAT, "Dana"):
            self.assertNotIn(private, text)

    def test_an_unknown_chat_a_changed_account_and_a_bad_text_are_refused_and_send_nothing(self):
        env = Env(self)
        self.assertEqual(env.code(OPERATION, {"chat_id": "19990000000@s.whatsapp.net", "text": TEXT}), "not_found")
        env.world["ref"] = "cd" * 32
        self.assertEqual(env.code(OPERATION, {"chat_id": CHAT, "text": TEXT}), "forbidden")
        env.world["ref"] = REF
        self.assertEqual(env.code(OPERATION, {"chat_id": CHAT, "text": "  "}), "validation_error")
        self.assertEqual(env.world["sent"], [])

    def test_without_the_program_worker_nothing_can_be_proposed(self):
        env = Env(self, workers=False)
        self.assertEqual(env.code(OPERATION, {"chat_id": CHAT, "text": TEXT}), "operation_unavailable")

    def test_the_owner_and_others_cannot_propose(self):
        env = Env(self)
        for who, ctx in other_contexts(env):
            if who != "project scope":
                self.assertNotEqual(env.code(OPERATION, {"chat_id": CHAT, "text": TEXT}, ctx), "signoff_required", who)
        self.assertEqual(env.world["calls"], [])


class ApprovalTest(unittest.TestCase):
    def test_approval_queues_exactly_one_job_and_sends_nothing(self):
        env = Env(self)
        job = env.approve(env.propose())
        self.assertEqual(len(env.jobs()), 1)
        self.assertEqual((job["kind"], job["arguments_json"]["account_ref"], job["arguments_json"]["chat_id"]),
                         ("whatsapp.send", REF, CHAT))
        self.assertEqual(env.world["sent"], [])

    def test_a_binding_changed_after_the_proposal_blocks_the_approval(self):
        env = Env(self)
        row = env.propose()
        from qorqut_whatsapp import binding
        value = json.loads(binding.root_binding(env.root).read_text())
        value["managed_send"]["account_ref"] = "cd" * 32
        binding.root_binding(env.root).write_text(json.dumps(value))
        result = env.rt.signoffs.review(env.owner, row["id"], decision="approve", **env.binding_of(row))
        env.rt.signoffs.run_one(row["id"])
        self.assertNotEqual(env.signoff(row["id"])["state"], "applied", result.status)
        self.assertEqual(env.jobs(), [])


class ProgramTest(unittest.TestCase):
    def test_the_program_sends_once_and_a_second_run_does_not(self):
        env = Env(self)
        job = env.approve(env.propose())
        result = env.run(job)
        self.assertIsInstance(result, ProgramResult)
        self.assertEqual(env.world["sent"], [(CHAT, TEXT)])
        self.assertEqual(result.data["receipt"]["state"], "accepted")
        again = env.run(job, attempts=2)
        self.assertIsInstance(again, ProgramResult)
        self.assertEqual(len(env.world["sent"]), 1)

    def test_a_send_the_connector_already_made_under_the_jobs_request_id_is_not_made_again(self):
        # What a start finds after a move of the files: the connector's receipts are in its moved index, so a job whose
        # message went out just before it asks again, under the same request id, and gets the first receipt.
        env = Env(self)
        job = env.approve(env.propose())
        env.world["calls"].clear()
        env.world["connected"] = True
        env.operations.client(env.operations.settings()).send(request_id(job), CHAT, TEXT, REF)
        self.assertEqual(len(env.world["sent"]), 1)
        result = env.run(job)
        self.assertIsInstance(result, ProgramResult)
        self.assertEqual(len(env.world["sent"]), 1)
        self.assertEqual(result.data["receipt"]["message_id"], "MSG1")

    def test_a_disconnected_phone_is_pending_and_sends_nothing(self):
        env = Env(self)
        job = env.approve(env.propose())
        env.world["connected"] = False
        self.assertIsInstance(env.run(job), ProgramPending)
        self.assertEqual(env.world["sent"], [])

    def test_a_job_not_backed_by_an_approved_signoff_is_refused(self):
        env = Env(self)
        job = env.approve(env.propose())
        args = job["arguments_json"]

        def refused(control, arguments):
            with self.assertRaises(DomainError) as raised:
                env.program.run(control, arguments)
            self.assertEqual(raised.exception.code, "forbidden")
        control = env.control(job)
        control.job["definition_ref_json"] = {}
        refused(control, args)                                                    # no marker
        refused(env.control(job), {**args, "text": "Something else entirely"})   # not what was approved
        control = env.control(job)
        control.job["initiated_by_principal_id"] = env.worker.principal_id
        refused(control, args)                                                    # a different proposer
        self.assertEqual(env.world["sent"], [])

    def test_the_program_keeps_its_queue_digest_inputs_and_cannot_be_a_routine(self):
        env = Env(self)
        program = next(p for p in env.rt.programs if p.id == "whatsapp.send")
        self.assertEqual((program.version, program.background_queue, program.routine_allowed, program.external,
                          program.timeout_seconds, tuple(program.scope_kinds)), (1, "whatsapp", False, True, 300, ("global",)))
        self.assertTrue(callable(program.recover))


class VisibilityTest(unittest.TestCase):
    def rule(self, env):
        extension = WhatsApp()
        extension.operations = env.operations
        return extension, PrivateSignoffVisibility(ExtensionSet((extension,)).private_signoffs)

    def test_only_the_owner_and_the_bound_ordubashy_see_the_approval(self):
        env = Env(self)
        extension, visibility = self.rule(env)
        env.propose()
        with env.rt.database.read() as uow:
            self.assertTrue(extension.visible(env.coordinator, uow))
            for who, ctx in other_contexts(env):
                if who not in ("owner", "project scope"):
                    with self.subTest(who):
                        self.assertFalse(extension.visible(ctx, uow))
                        self.assertIn(OPERATION, visibility.narrow(ctx, uow)[1])
            self.assertNotIn(OPERATION, visibility.narrow(env.coordinator, uow)[1])
            self.assertEqual(visibility.narrow(env.owner, uow), ("", []))

    def test_with_no_binding_nobody_but_the_owner_sees_one(self):
        env = Env(self, linked=False)
        extension, visibility = self.rule(env)
        with env.rt.database.read() as uow:
            self.assertFalse(extension.visible(env.coordinator, uow))
            self.assertIn(OPERATION, visibility.narrow(env.coordinator, uow)[1])


if __name__ == "__main__":
    unittest.main()
