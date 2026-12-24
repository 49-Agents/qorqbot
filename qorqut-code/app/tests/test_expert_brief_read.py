"""A copied brief ID through /mcp/expert, including the real transport's size and naming passes."""
from types import SimpleNamespace as NS
import json
import unittest

import yaml

from qorqut.expert_agents import credentials
from qorqut.transport.auth import Authentication
from qorqut.transport.expert_mcp import ExpertSessionCaller
from qorqut.transport.mcp import MCPTransport
from qorqut.transport.mcp_presentation import RESULT_CHARACTER_BUDGET
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.signoffs.service import BRIEF_PAGE_CHARACTERS
import test_expert_mcp as expert
import test_research_spec_request as briefs
import test_signoff_sources as sources


class ExpertBriefReadTests(unittest.IsolatedAsyncioTestCase):
    agent = briefs.ResearchSpecRequestTests.agent
    payload = briefs.ResearchSpecRequestTests.payload
    historical = briefs.ResearchSpecRequestTests.historical
    ok = briefs.ResearchSpecRequestTests.ok
    invoke = sources.SignoffSourceTests.invoke

    def setUp(self):
        briefs.ResearchSpecRequestTests.setUp(self)
        # Reuse the Expert HTTP client against the real Signoff operations in the isolated owner fixture.
        self.client = expert.Harness()
        runtime = NS(database=self.db, registry=self.registry, application=self.app, policy=self.policy,
                     resolver=expert.Resolver(["signoffs_get", "tasks_create"]),
                     require_authority=lambda: None, timeline_delivery=expert.Delivery())
        auth = Authentication(self.db, NS(runtime=self.root / "runtime"))
        self.client.bearer = "Bearer " + credentials.issue(self.db, expert.SESSION, expert.CLASS)
        self.session = {"id": expert.SESSION, "class": expert.CLASS, "archived": False, "name": ""}
        caller = ExpertSessionCaller(runtime, auth, session_lookup=lambda _: self.session,
                                     class_lookup=lambda _: expert.class_of())
        self.client.transport = MCPTransport(runtime, auth, NS(validate=lambda request: None), caller=caller)

    async def read(self, post, identity, **kwargs):
        response = await post(self.client.call("signoffs_get", {"signoff_id": identity, **kwargs}))
        self.assertEqual(response.status_code, 200)
        text = response.json()["result"]["content"][0]["text"]
        self.assertLessEqual(len(text), RESULT_CHARACTER_BUDGET)
        return yaml.safe_load(text) if text.startswith("response_detail: text") else json.loads(text)

    def long_card(self, excerpt, **changes):
        args = self.payload(request_key=new_id(), **changes)
        text = briefs.FROZEN_TEXT + "\n" + excerpt * 4
        text += "x" * (20_000 - len(text))
        card = self.historical(args, text=text)["signoff"]
        self.assertEqual(len(card["input"]["explanation"]), 20_000)
        return card

    async def reconstruct(self, post, identity, detail, original):
        parts, cursor, offset = [], "start", 0
        while cursor:
            result = await self.read(post, identity, response_detail=detail, brief_cursor=cursor)
            self.assertEqual(result["status"], "ok", result.get("error"))
            self.assertNotIn("result_cut", result)
            self.assertEqual(set(result["data"]), {"brief_page"})
            page = result["data"]["brief_page"]
            self.assertEqual(page["operation_name"], "brief_submit")
            self.assertEqual(page["signoff_id"], identity)
            self.assertEqual((page["offset"], page["total_characters"]), (offset, len(original)))
            self.assertTrue(page["brief_text"])
            self.assertNotIn("decision", page)
            parts.append(page["brief_text"])
            offset += len(parts[-1])
            self.assertLessEqual(offset, len(original))
            cursor = page["next_cursor"]
        self.assertEqual("".join(parts), original)

    async def test_cut_text_and_escaped_json_reconstruct_exactly_from_the_card_id(self):
        async with self.client.session() as post:
            for detail, excerpt in (("text", "x\n" * 2099 + "xx"), ("text", "😀\x85" * 2100),
                                    ("compact", "😀" * 4200),
                                    ("full", "😀\t" * 2100)):
                with self.subTest(detail=detail):
                    card = self.long_card(excerpt)
                    result = await self.read(post, card["id"], response_detail=detail)
                    self.assertEqual(result["result_cut"]["retry"], {"brief_cursor": "start"})
                    identity = result["data"]["signoff"]["id"]
                    self.assertNotEqual(identity, card["id"])
                    await self.reconstruct(post, identity, detail, card["input"]["explanation"])

    async def test_answered_project_brief_keeps_original_text_and_a_final_literal_uuid(self):
        args = self.payload(scope="project", source={"type": "task", "id": "project-work", "project_id": self.project})
        literal = new_id()
        text = briefs.FROZEN_TEXT
        text += "x" * (BRIEF_PAGE_CHARACTERS - len(text)) + literal
        card = self.historical(args, text=text)["signoff"]
        async with self.client.session() as post:
            full = await self.read(post, card["id"], response_detail="text")
            self.assertNotIn("result_cut", full)
            returned = full["data"]["signoff"]
            self.assertEqual(returned["input"]["explanation"], card["input"]["explanation"])
            first = await self.read(post, returned["id"], brief_cursor="start")
            cursor = first["data"]["brief_page"]["next_cursor"]
            self.ok(self.signoffs.respond(self.ctx, card["id"], proposal_revision=card["proposal_revision"],
                payload_hash=card["payload_hash"], expected_status_revision=card["status_revision"],
                idempotency_key=new_id(), notes="Additional decision."))
            last = await self.read(post, card["id"], response_detail="text", brief_cursor=cursor)
            page = last["data"]["brief_page"]
            self.assertEqual((page["state"], page["brief_text"], page["next_cursor"]), ("answered", literal, None))
            answered = await self.read(post, card["id"], response_detail="text")
            self.assertEqual(answered["data"]["signoff"]["decision"]["notes"], "Additional decision.")
            await self.reconstruct(post, returned["id"], "compact", card["input"]["explanation"])

    async def test_bad_cursors_unrelated_cards_and_unauthorized_readers(self):
        a, b = self.long_card("A" * 4200), self.long_card("B" * 4200)
        question = sources.SignoffSourceTests.create(self)["signoff"]
        async with self.client.session() as post:
            listed = await post({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
            names = {item["name"] for item in listed.json()["result"]["tools"]}
            self.assertIn("signoffs_get", names)
            self.assertNotIn("brief_submit", names)
            result = await self.read(post, a["id"], brief_cursor="start")
            cursor = result["data"]["brief_page"]["next_cursor"]
            missing = await self.read(post, a["id"][:8], brief_cursor="start")
            self.assertEqual(missing["error"]["code"], "not_found")
            for identity, extra in [(b["id"], {"brief_cursor": cursor}), (question["id"], {"brief_cursor": "start"}),
                    (a["id"], {"brief_cursor": "bad"}), (a["id"], {"brief_cursor": cursor, "submission_id": new_id()}),
                    (a["id"], {"brief_cursor": "start", "draft_history_before": 1})]:
                bad = await self.read(post, identity, **extra)
                self.assertEqual(bad["error"]["code"], "validation_error")
            for operation, code in (("brief_submit", "operation_unavailable"), ("tasks_create", "forbidden")):
                denied = await post(self.client.call(operation))
                self.assertEqual(self.client.wire(denied)["error"]["code"], code)
        worker = self.agent("session")
        for caller, code in ((worker, "not_found"), (self.coordinator, "validation_error")):
            denied = self.app.invoke(caller, "signoffs_get", {"signoff_id": a["id"], "scope": "global",
                                                             "brief_cursor": cursor})
            self.assertEqual(denied.error["code"], code)

    async def test_named_cancelled_brief_survives_a_replacement_and_rechecks_the_body(self):
        original = self.long_card("A" * 4200)
        self.ok(self.app.invoke(self.coordinator, "signoffs_input_cancel",
                                {"scope": "global", "signoff_id": original["id"]}, {"idempotency_key": new_id()}))
        replacement = self.historical(self.payload(request_key="revision-2"), text="Saved replacement evidence.")["signoff"]
        async with self.client.session() as post:
            first = await self.read(post, original["id"], brief_cursor="start")
            page = first["data"]["brief_page"]
            self.assertEqual(page["state"], "cancelled")
            self.assertEqual(page["brief_text"], original["input"]["explanation"][:BRIEF_PAGE_CHARACTERS])
            other = await self.read(post, replacement["id"], response_detail="text")
            self.assertEqual(other["data"]["signoff"]["input"]["explanation"], replacement["input"]["explanation"])
            with self.db.read() as uow:
                row = self.signoffs._row(self.ctx, original["id"], uow)
            # Simulate a stale snapshot without rewriting any stored history.
            row["preview_json"]["input"]["explanation"] += "different"
            with self.assertRaisesRegex(DomainError, "Cursor does not match"):
                self.signoffs._brief_page(self.ctx, row, page["next_cursor"])
