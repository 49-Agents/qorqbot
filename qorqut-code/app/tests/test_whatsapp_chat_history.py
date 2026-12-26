"""A WhatsApp chat search says what Qorqbot itself sent to each chat it offers: only confirmed sends, with their Tasks, on
the real Signoff path. The connector is a stand-in in memory; nothing contacts WhatsApp."""
from dataclasses import replace
import unittest

from private_thread_runtime import report_task
from whatsapp_runtime import OPERATION, READ, Env, Reader
from qorqut.extensions import ExtensionSet
from qorqut.signoffs.ports import PrivateSignoffVisibility
from qorqut_operations.contracts import InvocationOptions, new_id
from qorqut_whatsapp.extension import WhatsApp

NONE = "no confirmed send here"
PLAIN, ALIAS, OTHER = "15551230002@s.whatsapp.net", "15551230002@lid", "15551230003@s.whatsapp.net"


class Chats(Reader):
    """The connector's chat list: two people whose names both hold "sam", one of them under two ids."""

    def read(self, args):
        if args["action"] != "chats":
            return {"messages": []}
        rows = [{"id": PLAIN, "name": "Sam", "last_message_at": 20, "aliases": [ALIAS]},
                {"id": ALIAS, "name": "Sam", "last_message_at": 10, "aliases": [PLAIN]},
                {"id": OTHER, "name": "Sam Reed", "last_message_at": 5, "aliases": []}]
        return {"chats": [row for row in rows if args.get("query", "") in ("", row["id"])]}


class ChatHistory(unittest.TestCase):
    def setUp(self):
        self.env = env = Env(self)
        extension = WhatsApp()      # its own rule decides who reads a send card, as on an installation
        extension.operations = env.operations
        env.rt.signoffs.ports = replace(env.rt.signoffs.ports, narrowing=PrivateSignoffVisibility(
            ExtensionSet((extension,)).private_signoffs))
        env.operations.reader_factory = lambda socket: Chats(env.world, socket)
        env.world["chats"].update({PLAIN: "Sam", ALIAS: "Sam", OTHER: "Sam Reed"})
        for task in ("quote", "invoice"):
            report_task(env.rt, task)
        self.sends = 0

    def send(self, chat, *, about=(), state="succeeded", decision="approve"):
        """One card for ``chat`` as the owner decided it, its send job ended as ``state``; each send a day later."""
        env, self.sends = self.env, self.sends + 1
        result = env.rt.application.invoke(env.coordinator, OPERATION, {"chat_id": chat, "text": f"Message {self.sends}"},
                                           InvocationOptions(idempotency_key=new_id(), about_tasks=list(about)))
        self.assertEqual(result.status, "signoff_required", result.error)
        row = env.signoff(result.signoff["id"])
        if decision == "approve":
            job = env.approve(row)
            with env.rt.database.transaction() as uow:
                uow.connection.execute("UPDATE jobs SET state=?, updated_at=? WHERE id=?",
                                       (state, f"2026-11-{self.sends:02}T12:00:00.000000Z", job["id"]))
        elif decision == "reject":
            env.rt.signoffs.review(env.owner, row["id"], decision="reject", feedback="no", **env.binding_of(row))
        return row

    def search(self, **args):
        answer = self.env.ok(READ, {"action": "chats", "query": "sam", **args})
        return {chat["id"]: chat["qorqbot_sent"] for chat in answer["chats"]}

    def test_only_confirmed_sends_count_and_the_task_asked_about_is_marked(self):
        self.send(OTHER, about=["quote"])
        self.send(OTHER, about=["quote"], state="failed")
        self.send(PLAIN, about=["quote"], state="failed")
        self.send(PLAIN, about=["quote"], state="queued")
        self.send(PLAIN, about=["quote"], decision="reject")
        self.send(PLAIN, about=["quote"], decision="none")
        found = self.search(about_tasks=["quote"])
        self.assertEqual(found[PLAIN], NONE)
        self.assertEqual(found[OTHER], {"count": 1, "last": "2026-11-01", "tasks": [{"id": "quote", "title": "Report work"}],
                                        "sent_for_about_tasks": True})
        self.assertNotIn("sent_for_about_tasks", self.search()[OTHER])

    def test_a_task_sent_to_two_of_them_says_which_came_later_and_an_alias_counts(self):
        self.send(ALIAS, about=["quote"])
        first = self.search()
        self.assertNotIn("also", first[PLAIN]["tasks"][0])
        self.assertEqual(first[OTHER], NONE)
        self.send(OTHER, about=["quote"])
        found = self.search()
        self.assertEqual(found[PLAIN]["tasks"][0]["also"], "sent for this Task to another chat here, later")
        self.assertEqual(found[OTHER]["tasks"][0]["also"], "sent for this Task to another chat here, earlier")
        self.assertEqual(found[PLAIN]["count"], 1)

    def test_both_kinds_of_link_count_and_a_task_the_caller_cannot_read_is_left_out(self):
        row = self.send(OTHER, about=["quote"])
        with self.env.rt.database.transaction() as uow:
            project = new_id()
            uow.connection.execute("INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) "
                "VALUES(?,'closed','closed','Closed','2026-11-01','2026-11-01')", (project,))
            uow.connection.execute("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) "
                "VALUES(?,'secret','Secret work','open',?,'2026-11-01','2026-11-01')", (project, self.env.owner.principal_id))
            uow.connection.execute("INSERT INTO signoff_about_tasks(id,signoff_id,task_id,created_by,created_at) "
                "VALUES(?,?,'secret',?,'2026-11-01')", (new_id(), row["id"], self.env.owner.principal_id))
            uow.connection.execute("INSERT INTO signoff_source_links(id,signoff_id,source_type,source_id,source_project_id,"
                "source_namespace,created_by,created_at) VALUES(?,?,'task','invoice',NULL,'global',?,'2026-11-01')",
                (new_id(), row["id"], self.env.owner.principal_id))
        found = self.search()[OTHER]
        self.assertEqual({task["id"] for task in found["tasks"]}, {"quote", "invoice"})
        self.assertNotIn("Secret", str(found))
        self.assertNotIn("more_tasks", found)

    def test_more_tasks_than_shown_are_counted_and_the_chats_id_lists_all(self):
        for number in range(5):
            report_task(self.env.rt, f"job{number}")
            self.send(OTHER, about=[f"job{number}"])
        found = self.search()[OTHER]
        self.assertEqual(([task["id"] for task in found["tasks"]], found["more_tasks"]), (["job4", "job3", "job2"], 2))
        listed = self.search(about_tasks=["job0"])[OTHER]
        self.assertEqual(([task["id"] for task in listed["tasks"]], listed["more_tasks"]), (["job4", "job3", "job0"], 2))
        every = self.env.ok(READ, {"action": "chats", "query": OTHER})["chats"][0]["qorqbot_sent"]
        self.assertEqual((len(every["tasks"]), every["count"]), (5, 5))

    def test_near_spellings_say_it_too_and_about_tasks_goes_with_a_search_only(self):
        self.send(OTHER)
        near = self.env.ok(READ, {"action": "chats", "query": "Riid"})["near_spellings"]["words"][0]["in"]
        self.assertEqual(near, [{"id": OTHER, "name": "Sam Reed",
                                 "qorqbot_sent": {"count": 1, "last": "2026-11-01"}}])
        self.env.ok(READ, {"action": "status", "about_tasks": []})      # as on a card: [] names no Task
        for args in ({"action": "chats", "about_tasks": ["quote"]}, {"action": "status", "about_tasks": ["quote"]},
                     {"action": "chats", "query": "sam", "about_tasks": ["nothing"]}):
            self.assertEqual(self.env.code(READ, args), "validation_error", args)


if __name__ == "__main__":
    unittest.main()
