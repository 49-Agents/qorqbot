"""Ordubashy proposes one skill's rule, the owner approves its diff on a Signoff, and approval puts it in place.

One real installation, made from this checkout's last commit (``instance_template``): the real policy, resolver, Signoff
engine and agentic layer. The Signoff worker is not started, so each test runs the delivery itself."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import InvocationOptions, Principal, new_id, plain

from test_extension_runtime import REPOSITORY, _commit, remove_tree, stop_runtime

CALENDAR = "role/imported-role-skills/calendar"
REMINDERS = "role/imported-role-skills/reminders"
ORDUBASHY_ONLY = ("learning-applier", "session", "expert", "watcher", None)


class Cut(BaseException):
    """The process ends here. It is no ``Exception``, so nothing of the product handles it."""


class SkillRuleSignoffTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        commit = _commit()
        if commit is None:
            raise unittest.SkipTest("needs a Git checkout of the repository")
        from instance_template import seeded_instance
        from qorqut.background.integration import attach_background
        from qorqut.service.runtime import build_runtime
        root = Path(tempfile.mkdtemp()).resolve()
        cls.addClassCleanup(remove_tree, root)
        paths, created = seeded_instance(
            root / "instance", root / "export", repository=REPOSITORY, commit=commit,
            removed=("openrouter", "slack", "whatsapp", "google", "mail", "fastmail", "telegram"))
        cls.free_treg()
        cls.runtime = build_runtime(root / "export", paths=paths, make_tables=True)
        attach_background(cls.runtime, cls.runtime.programs).start = lambda: None
        cls.runtime.context_services.start = lambda: None
        cls.runtime.signoffs.start = lambda: None
        cls.runtime.start()
        cls.addClassCleanup(stop_runtime, cls.runtime)
        cls.owner, cls.ordubashy = created["owner_principal_id"], created["coordinator_id"]
        cls.layer = cls.runtime.agentic_layer

    @classmethod
    def free_treg(cls):
        """Another test file may have imported treg from this checkout's folder, as the whole suite in one process does.
        The runtime loads the export's copy, so its name and folder are free until the class ends (``RuntimeCase.setUp``)."""
        import sys

        def forget():
            return {name: sys.modules.pop(name) for name in list(sys.modules) if name.split(".")[0] == "qorqut_treg"}
        path, modules = list(sys.path), forget()
        own = (REPOSITORY / "qorqut-code" / "extensions" / "treg" / "code").resolve()

        def restore():
            sys.path[:] = path
            forget()
            sys.modules.update(modules)
        cls.addClassCleanup(restore)
        sys.path[:] = [entry for entry in sys.path if Path(entry).resolve() != own]

    def setUp(self):
        self.addCleanup(self.remove_rules)

    # The owner's editor, the agent's call and the owner's decision.

    def path(self, key):
        return f"user-preferences/scoped/skills/{key}.md"

    def rule(self, key):
        file = self.layer.root / self.path(key)
        return file.read_text(encoding="utf-8") if file.exists() else None

    def owner_writes(self, key, text):
        from qorqut.agentic import browse_http
        path, view = self.path(key), self.runtime.agentic_view
        if self.rule(key) is None:
            browse_http.create_file(self.layer, self.owner, {"path": path, "content": text}, view)
        else:
            current = browse_http.read_file(self.layer, path)["sha256"]
            browse_http.save_file(self.layer, self.owner,
                                  {"path": path, "content": text, "expected_sha256": current}, view)

    def remove_rules(self):
        from qorqut.agentic import browse_http
        for file in sorted((self.layer.root / "user-preferences/scoped").rglob("*.md")):
            path = str(file.relative_to(self.layer.root))
            current = browse_http.read_file(self.layer, path)["sha256"]
            browse_http.delete_file(self.layer, self.owner, {"path": path, "expected_sha256": current})

    def context(self, principal):
        with self.runtime.database.read() as uow:
            return self.runtime.policy.context_for(principal, project_id=None, review_project_id=None, uow=uow)

    def call(self, operation, args, principal=None):
        return self.runtime.application.invoke(self.context(principal or self.ordubashy), operation, args,
                                               InvocationOptions(idempotency_key=new_id()))

    def signoff(self, identity):
        with self.runtime.database.read() as uow:
            from qorqut_operations.storage.repositories import decode_row
            return decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (identity,)).fetchone())

    def propose(self, key, rule, **extra):
        result = self.call("skill_rule_set", {"key": key, "rule": rule, **extra})
        self.assertEqual(result.status, "signoff_required", result.to_dict())
        with self.runtime.database.read() as uow:
            return uow.connection.execute("SELECT id FROM signoffs ORDER BY rowid DESC LIMIT 1").fetchone()[0]

    def decide(self, identity, decision="approve", **extra):
        from qorqut.bootstrap.initialize import owner_context
        row = self.signoff(identity)
        return self.runtime.signoffs.review(
            owner_context(self.owner), identity, decision=decision, proposal_revision=row["proposal_revision"],
            payload_hash=row["payload_hash"], expected_status_revision=row["status_revision"],
            idempotency_key=new_id(), **extra)

    def approve_and_deliver(self, identity):
        answer = self.decide(identity)
        self.assertEqual(answer.status, "accepted", answer.to_dict())
        self.runtime.signoffs.run_one(identity)
        row = self.signoff(identity)
        self.assertEqual(row["state"], "applied", row["error_json"])
        return row["apply_result_json"]["data"]

    def commits(self):
        return int(self.layer.history.git.run(["rev-list", "--count", "HEAD"]).stdout)

    def message(self):
        return self.layer.history.git.run(["log", "-1", "--format=%B"]).stdout.decode()

    def status(self, key):
        from qorqut.agentic import skill_rules
        view = self.runtime.agentic_view
        report = view.consistent(lambda: skill_rules.rules_status(view))
        return next((row["status"] for row in report["rules"] if row["key"] == key), None)

    def skill(self, name):
        """The SKILL.md of Ordubashy's skill ``name`` as he is given it."""
        resolver, principal = self.runtime.resolver, Principal(self.ordubashy, "agent")
        config = resolver.resolve_agent_config(principal, include_preparation=False)
        data = plain(config.data)
        _, bodies = resolver.managed_skills(resolver.profile(principal)[0], selection=data["agentic_selection"],
                                            in_effect=data.get("extensions_in_effect", ()))
        return bodies[name]["SKILL.md"].decode("utf-8")

    def test_approval_commits_the_rule_and_the_agent_gets_it(self):
        identity = self.propose(CALENDAR, "Offer mornings first.\n", rationale="You asked for it.")
        preview = self.signoff(identity)["preview_json"]
        self.assertEqual((preview["title"], preview["rationale"]),
                         ("New rule for Calendar", "You asked for it."))
        self.assertEqual(preview["effects"], ["Applies to every agent with this skill from its next message."])
        [change] = preview["changes"]
        self.assertEqual((change["kind"], change["resource"]["label"], change["before"], change["after"]),
                         ("text", "Calendar", "", "Offer mornings first.\n"))
        self.assertIn("+Offer mornings first.", change["diff"])
        self.assertIsNone(self.rule(CALENDAR))  # nothing is written before the owner approves

        before = self.commits()
        applied = self.approve_and_deliver(identity)
        self.assertEqual(applied, {"key": CALENDAR, "path": self.path(CALENDAR), "status": "applied"})
        self.assertEqual((self.rule(CALENDAR), self.commits()), ("Offer mornings first.\n", before + 1))
        self.assertEqual(self.status(CALENDAR), "applied")
        self.assertTrue(self.skill("qorqut-role-calendar").endswith("ask the owner.\n\nOffer mornings first.\n"))
        self.assertTrue(self.layer.history.status()["clean"])
        self.assertIn(f"Skill rule proposed by Ordubashy ({self.ordubashy})", self.message())
        with self.layer.changes.ctx.store.reader() as conn:
            actor = conn.execute("SELECT actor_id, actor_kind FROM changes WHERE kind='apply' "
                                 "ORDER BY sequence DESC LIMIT 1").fetchone()
        self.assertEqual(tuple(actor), (self.ordubashy, "agent"))

        identity = self.propose(CALENDAR, "Offer mornings first.\nName the time zone.\n")
        preview = self.signoff(identity)["preview_json"]
        [change] = preview["changes"]
        self.assertEqual((preview["title"], change["before"]), ("Change the rule for Calendar", "Offer mornings first.\n"))
        self.assertEqual(change["diff"].split("\n")[3:], [" Offer mornings first.", "+Name the time zone."])
        shown = self.call("skill_rules_list", {"key": CALENDAR}).data
        self.assertEqual((shown["text"], [row["key"] for row in shown["rules"]]), ("Offer mornings first.\n", [CALENDAR]))
        self.approve_and_deliver(identity)
        self.assertTrue(self.skill("qorqut-role-calendar").endswith("Offer mornings first.\nName the time zone.\n"))

    def test_each_other_kind_of_skill_takes_a_rule(self):
        for key in ("core/cleanup-workflow/qorqut-cleanup", "extension/treg/treg",
                    "plugin/imported-email-management/email-management"):
            with self.subTest(key=key):
                self.assertEqual(self.approve_and_deliver(self.propose(key, "Keep it short.\n"))["status"], "applied")

    def test_a_removal(self):
        self.owner_writes(CALENDAR, "Offer mornings first.\n")
        identity = self.propose(CALENDAR, "")
        preview = self.signoff(identity)["preview_json"]
        self.assertEqual(preview["title"], "Remove the rule for Calendar")
        self.assertEqual((preview["changes"][0]["before"], preview["changes"][0]["after"]),
                         ("Offer mornings first.\n", ""))
        applied = self.approve_and_deliver(identity)
        self.assertEqual(applied["status"], "removed")
        self.assertIsNone(self.rule(CALENDAR))
        self.assertTrue(self.layer.history.status()["clean"])
        self.assertNotIn("## Owner preferences", self.skill("qorqut-role-calendar"))

    def test_rejection_and_a_file_changed_meanwhile_write_nothing(self):
        identity = self.propose(CALENDAR, "Offer mornings first.\n")
        before = self.commits()
        answer = self.decide(identity, "reject", feedback="Not this.")
        self.assertEqual(answer.status, "ok", answer.to_dict())
        self.assertEqual((self.signoff(identity)["state"], self.rule(CALENDAR), self.commits()),
                         ("rejected", None, before))

        # The owner edits the file between the proposal and the approval, then between the approval and the delivery.
        for late in (False, True):
            with self.subTest(after_approval=late):
                identity = self.propose(CALENDAR, "Offer mornings first.\n")
                if late:
                    self.assertEqual(self.decide(identity).status, "accepted")
                self.owner_writes(CALENDAR, f"My own text, edit {late}.\n")
                before = self.commits()
                if late:
                    self.runtime.signoffs.run_one(identity)
                else:
                    self.assertEqual(self.decide(identity).error["code"], "stale_signoff")
                row = self.signoff(identity)
                self.assertEqual(row["state"], "conflicted", row["error_json"])
                self.assertIn("changed after it was proposed", str(row["error_json"]))
                self.assertEqual((self.rule(CALENDAR), self.commits()), (f"My own text, edit {late}.\n", before))

    def test_a_delivery_cut_off_and_run_again_makes_one_commit(self):
        history = self.layer.history
        cuts = {"after the commit": mock.patch.object(self.runtime.application, "apply_prepared", side_effect=Cut),
                "before the commit": mock.patch.object(history, "commit", side_effect=Cut)}
        for number, (when, cut) in enumerate(cuts.items()):
            with self.subTest(cut=when):
                text = f"Offer mornings first, {number}.\n"
                identity = self.propose(CALENDAR, text)
                self.assertEqual(self.decide(identity).status, "accepted")
                before = self.commits()
                with cut, self.assertRaises(Cut):
                    self.runtime.signoffs.run_one(identity)
                self.assertEqual((self.rule(CALENDAR), self.signoff(identity)["state"]), (text, "approved"))
                self.runtime.signoffs.run_one(identity)
                row = self.signoff(identity)
                self.assertEqual(row["state"], "applied", row["error_json"])
                self.assertEqual((self.rule(CALENDAR), self.commits()), (text, before + 1))
                self.assertTrue(history.status()["clean"])

    def test_a_change_that_would_not_take_effect_is_refused_before_any_signoff(self):
        from qorqut.agentic import skill_rules
        self.owner_writes(REMINDERS, "x" * 200)
        refused = (
            ("unknown key", "role/imported-role-skills/missing", "Text.", None, "No installed skill has the key"),
            ("same text", REMINDERS, "x" * 200, None, "nothing would change"),
            ("only spacing differs", REMINDERS, "x" * 200 + "\n", None, "nothing would change"),
            ("no rule to remove", CALENDAR, "", None, "has no rule to remove"),
            ("too long", CALENDAR, "é" * 1025, None, "Rule exceeds 2048 bytes"),
            ("only spaces", CALENDAR, " \n", None, "Rule is empty"),
            ("a command", CALENDAR, "Run !`date`.", None, "substitutions are not supported"),
            # ``calendar`` sorts before ``reminders``: it would fit and push the rule that applies now out.
            ("pushes another out", CALENDAR, "y" * 100, 250, "push the rule of qorqut-role-reminders out"),
            ("over the total", "role/imported-role-skills/session-management", "y" * 100, 250,
             "Global rule text exceeds"),
        )
        before, rows = self.commits(), "SELECT COUNT(*) FROM signoffs"
        with self.runtime.database.read() as uow:
            staged = uow.connection.execute(rows).fetchone()[0]
        for name, key, text, limit, why in refused:
            with self.subTest(name), mock.patch.object(skill_rules, "MAX_TOTAL_BYTES",
                                                       limit or skill_rules.MAX_TOTAL_BYTES):
                result = self.call("skill_rule_set", {"key": key, "rule": text})
                self.assertEqual((result.status, (result.error or {}).get("code")), ("error", "validation_error"),
                                 result.to_dict())
                self.assertIn(why, result.error["message"])
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute(rows).fetchone()[0], staged)
        self.assertEqual(self.commits(), before)

    def test_only_ordubashy_may_call_it_and_nothing_takes_the_signoff_away(self):
        from qorqut.composition.policy import resolve_operation_policy
        registry = self.runtime.registry

        def mode(role, defaults=None, overrides=None):
            return resolve_operation_policy("skill_rule_set", defaults or {}, overrides or {}, registry,
                                            role_id=role, scope="global").mode

        allow = {"skill_rule_set": "allow"}
        for role in ORDUBASHY_ONLY:
            self.assertEqual(mode(role, allow, allow), "deny", role)
        for given in (None, allow):
            self.assertEqual(mode("ordubashy", given, given), "signoff")
        with self.runtime.database.read() as uow:
            applier = uow.connection.execute("SELECT agent_id FROM agent_profiles WHERE name='learning-applier'"
                                             ).fetchone()[0]
        result = self.call("skill_rule_set", {"key": CALENDAR, "rule": "Text."}, principal=applier)
        self.assertEqual(result.status, "error", result.to_dict())
        self.assertIn(result.error["code"], ("forbidden", "policy_denied"))
        self.assertIsNone(self.rule(CALENDAR))


if __name__ == "__main__":
    unittest.main()
