"""Preparation interrupted by a busy storage refusal after writing skills rolls back so the retry succeeds."""
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.bootstrap import preparation
from qorqut_agentic.behavior import workspace as behavior_workspace
from qorqut.catalog.packages import content_hash, files_digest
from qorqut.instance_paths import InstancePaths
from qorqut.native_chat.chat import NativeChat
from qorqut_operations.contracts import DomainError, Principal

from test_preparation_modes import Fixture as PreparationFixture

AGENT_ID = "11111111-1111-4111-8111-111111111111"
REAL_SKILL_PROJECTION = preparation.skill_projection
REAL_DOCUMENTS = behavior_workspace.documents


class _FakeRepo:
    def __init__(self, rows, *, on_write=None):
        self.rows = rows
        self.on_write = on_write

    def list(self, *, filters=None, limit=None):
        found = [dict(row) for row in self.rows
                 if not filters or all(row.get(k) == v for k, v in filters.items())]
        return found[:limit] if limit is not None else found

    def get(self, key, required=False):
        for row in self.rows:
            if row["id"] == key:
                return dict(row)
        if required:
            raise DomainError("not_found", f"Missing {key}")
        return None

    def insert(self, values):
        if self.on_write is not None:
            self.on_write()
        row = dict(values, revision=1)
        self.rows.append(row)
        return dict(row)

    def update(self, key, values, *, expected_revision=None):
        if self.on_write is not None:
            self.on_write()
        for row in self.rows:
            if row["id"] == key:
                if expected_revision is not None and row["revision"] != expected_revision:
                    raise DomainError("revision_conflict", "Stale revision")
                row.update(values)
                row["revision"] += 1
                return dict(row)
        raise DomainError("not_found", f"Missing {key}")


class PreparationBusyRetryTests(PreparationFixture):
    def setUp(self):
        super().setUp()
        self.data["agent_id"] = AGENT_ID
        self.data["role"] = {"id": "session"}
        self.resolver.paths = InstancePaths(self.root, {})
        self.resolver.locks = SimpleNamespace(recovery=self.root / "recovery.lock")
        self.registrations: list[dict] = []
        self.credentials: list[dict] = []
        self.tx_hook = None

        @contextmanager
        def read():
            yield SimpleNamespace(
                connection=self.connection,
                repository=lambda name: _FakeRepo({"machine_registrations": self.registrations,
                                                 "credentials": self.credentials}[name]),
            )

        @contextmanager
        def transaction():
            if self.tx_hook is not None:
                self.tx_hook()
            yield SimpleNamespace(
                connection=self.connection,
                repository=lambda name: _FakeRepo({"machine_registrations": self.registrations,
                                                 "credentials": self.credentials}[name]),
            )

        self.resolver.database = SimpleNamespace(read=read, transaction=transaction)
        self.resolver.resolve_agent_config = lambda principal: SimpleNamespace(
            to_dict=lambda: {**self.data, "preparation": {}}, effective_config_id="cfg-1"
        )
        self.resolver.profile = lambda principal, connection=None: (SimpleNamespace(revision=self.data["profile_revision"]), {})
        for target, replacement in (
                ("qorqut_operations.application.Application.ensure_writes_open", lambda uow: None),
                ("qorqut.bootstrap.preparation.seed_instance_guidance", lambda resolver, data: {}),
                ("qorqut.bootstrap.preparation.runtime_compatibility", lambda runtime, version: {"supported": True}),
                ("qorqut.bootstrap.preparation.checkpoint_protocols", lambda reports: {}),
                ("qorqut.bootstrap.preparation.service_url", lambda endpoint: endpoint)):
            patch = mock.patch(target, replacement)
            patch.start()
            self.addCleanup(patch.stop)

    def _projection_for(self, skills: dict[str, bytes]) -> preparation.Projection:
        files = {
            ".claude/settings.json": b'{"permissions":{"allow":[]}}\n',
            ".claude/settings.local.json": b'{"permissions":{"allow":[]}}\n',
            ".mcp.json": b'{"mcpServers":{}}\n',
            ".codex/config.toml": b"[features]\n",
            ".codex/hooks.json": b"{}\n",
            "AGENTS.md": b"# Agent\n",
            "CLAUDE.md": b"@AGENTS.md\n",
            ".qorqut/registration.json": b'{"schema_version":1}\n',
        }
        selected = {}
        for skill_name, skill_body in skills.items():
            selected[skill_name] = content_hash(skill_body)
            files[f".claude/skills/{skill_name}/SKILL.md"] = skill_body
            files[f".agents/skills/{skill_name}/SKILL.md"] = skill_body
        metadata = {
            "schema_version": 1,
            "files": {name: content_hash(body) for name, body in sorted(files.items())},
            "selected_skills": selected,
            "prepared_connections": [],
            "connection_status": {},
            "settings_digest": files_digest({name: files[name] for name in (".mcp.json", ".claude/settings.json", ".claude/settings.local.json")}),
            "skills_digest": files_digest({name: body for name, body in files.items() if name.startswith(".claude/skills/")}),
        }
        return preparation.Projection(files, metadata)

    def _prepare(self, skills: dict[str, bytes]):
        projection = self._projection_for(skills)
        with mock.patch.object(preparation, "build_projection", return_value=projection):
            return preparation.prepare_agent(
                self.resolver, Principal(AGENT_ID, "agent"),
                endpoint="http://127.0.0.1:1096", versions={"claude-code": "2.1.0"}, interpreter=sys.executable,
            )

    def test_first_preparation_busy_after_writing_skills_rolls_back_so_retry_succeeds(self):
        (self.workspace / "BRIEF.md").write_text("Run scheduled task.\n", encoding="utf-8")
        (self.workspace / "session.json").write_text(json.dumps({"id": AGENT_ID}) + "\n", encoding="utf-8")
        skills = {"qorqut-role-session": b"---\nname: qorqut-role-session\n---\nSession rules.\n"}

        seen_skills_before_busy = []

        def busy_after_skills():
            if not seen_skills_before_busy:
                seen_skills_before_busy.append((
                    (self.workspace / ".claude/skills/qorqut-role-session/SKILL.md").is_file(),
                    (self.workspace / ".agents/skills/qorqut-role-session/SKILL.md").is_file(),
                ))
                raise DomainError("busy", "Operational storage is busy; retry with the same idempotency key", retryable=True)

        self.tx_hook = busy_after_skills
        with self.assertRaises(DomainError) as caught:
            self._prepare(skills)
        self.assertEqual((caught.exception.code, caught.exception.retryable), ("busy", True))
        self.assertEqual(seen_skills_before_busy, [(True, True)])
        self.assertEqual(sorted(p.name for p in self.workspace.iterdir()), ["BRIEF.md", "session.json"])
        self.assertEqual(self.registrations, [])
        self.assertEqual(self.credentials, [])

        self.tx_hook = None
        result = self._prepare(skills)
        self.assertEqual(result["agent_id"], AGENT_ID)
        self.assertTrue((self.workspace / ".claude/skills/qorqut-role-session/SKILL.md").is_file())
        self.assertTrue((self.workspace / ".agents/skills/qorqut-role-session/SKILL.md").is_file())
        self.assertTrue((self.workspace / ".qorqut/credential").is_file())
        self.assertEqual(len(self.registrations), 1)
        self.assertEqual(len(self.credentials), 1)

    def test_repreparation_busy_after_adding_and_removing_skills_restores_previous_state_and_retries(self):
        old_skills = {"qorqut-old-skill": b"---\nname: qorqut-old-skill\n---\nOld.\n"}
        self._prepare(old_skills)
        old_cred_bytes = (self.workspace / ".qorqut/credential").read_bytes()
        old_gitignore = (self.workspace / ".gitignore").read_bytes()
        (self.workspace / ".gitignore").write_bytes(old_gitignore + b"# custom entry\n")
        expected_gitignore = (self.workspace / ".gitignore").read_bytes()
        # Force credential rotation during re-prepare as well by clearing the local credential hash match.
        self.credentials[0]["revoked_at"] = "2026-01-02T00:00:00Z"

        new_skills = {"qorqut-new-skill": b"---\nname: qorqut-new-skill\n---\nNew.\n"}
        attempts = []

        def busy_once():
            if not attempts:
                attempts.append((
                    (self.workspace / ".claude/skills/qorqut-new-skill/SKILL.md").is_file(),
                    (self.workspace / ".claude/skills/qorqut-old-skill/SKILL.md").exists(),
                ))
                raise DomainError("busy", "Operational storage is busy; retry with the same idempotency key", retryable=True)

        self.tx_hook = busy_once
        with self.assertRaises(DomainError) as caught:
            self._prepare(new_skills)
        self.assertEqual(caught.exception.code, "busy")
        self.assertEqual(attempts, [(True, False)])
        self.assertTrue((self.workspace / ".claude/skills/qorqut-old-skill/SKILL.md").is_file())
        self.assertTrue((self.workspace / ".agents/skills/qorqut-old-skill/SKILL.md").is_file())
        self.assertFalse((self.workspace / ".claude/skills/qorqut-new-skill").exists())
        self.assertFalse((self.workspace / ".agents/skills/qorqut-new-skill").exists())
        self.assertEqual((self.workspace / ".qorqut/credential").read_bytes(), old_cred_bytes)
        self.assertEqual((self.workspace / ".gitignore").read_bytes(), expected_gitignore)
        self.assertEqual(len(self.registrations), 1)
        self.assertEqual(len(self.credentials), 1)
        self.assertEqual(self.registrations[0]["revision"], 1)

        self.tx_hook = None
        self._prepare(new_skills)
        self.assertFalse((self.workspace / ".claude/skills/qorqut-old-skill").exists())
        self.assertTrue((self.workspace / ".claude/skills/qorqut-new-skill/SKILL.md").is_file())
        self.assertNotEqual((self.workspace / ".qorqut/credential").read_bytes(), old_cred_bytes)
        self.assertEqual(len(self.credentials), 2)
        self.assertEqual(self.registrations[0]["revision"], 2)

    def test_mapped_busy_open_failure_is_retryable_with_busy_original_code(self):
        mapped = NativeChat._open_failure(DomainError("busy", "Operational storage is busy; retry with the same idempotency key", retryable=True))
        self.assertEqual((mapped.code, mapped.retryable, mapped.original_code), ("driver_unavailable", True, "busy"))

    def test_owner_rule_edits_refresh_skill_files_without_repreparation(self):
        from qorqut.agents.resolver import AgentConfigResolver
        name = 'qorqut-calendar'
        old = b'---\nname: qorqut-calendar\n---\nOriginal.\n'
        self._prepare({name: old})
        registration_id = self.registrations[0]['id']
        for runtime in ('claude-code', 'codex'):
            body = old + ('Owner rule for ' + runtime).encode()
            files = {f'{root}/skills/{name}/SKILL.md': body for root in ('.claude', '.agents')}
            selected = {name: content_hash(body)}
            data = {**self.data, 'skills': [{'name': name, 'owner_rules': {'key': 'role/test/calendar',
                                                                           'hash': content_hash(body)}}],
                    'context_refresh_required': False, 'mandatory_context': {'rendered': 'Context.'}}

            def resolve(*args, **kwargs):
                projection = self.registrations[0]['projection_json']
                drift = [] if projection['selected_skills'] == selected else ['selected_skills_changed']
                status = {'ready': not drift, 'projection_drift': drift, 'compatibility': {'supported': True}}
                data['preparation'] = {'ready': not drift, 'runtimes': {runtime: status}}
                return SimpleNamespace(effective_config_id='config', to_dict=lambda: data)

            self.resolver.resolve_agent_config = resolve
            with (mock.patch.object(preparation, 'skill_projection', return_value=(files, selected)),
                  mock.patch('qorqut.bootstrap.tool_permissions.refresh', return_value=False),
                  mock.patch('qorqut.agents.resolver.start_briefing', return_value={})):
                result = AgentConfigResolver._bootstrap(self.resolver, Principal(AGENT_ID, 'agent'),
                    registration_id=registration_id, session_id='one', event='prompt',
                    last_effective_config_id='config', runtime=runtime)
            self.assertTrue(result['ready'], result)
            self.assertEqual(result['owner_rules'], {name: content_hash(body)})
            for path in files:
                self.assertEqual((self.workspace / path).read_bytes(), body)
            self.assertEqual(self.registrations[0]['projection_json']['selected_skills'], selected)

    def test_always_loaded_originals_survive_rule_changes_in_both_runtimes(self):
        from qorqut.agentic import skill_rules
        from qorqut.agentic.view import HostAgenticView
        from qorqut.agents import cleanup_workflow
        from qorqut.agents.resolver import AgentConfigResolver
        from qorqut.bootstrap.claude_session import owner_rules_context
        from qorqut_agentic.behavior.instructions import ALWAYS_SKILLS
        from qorqut_agentic.layer import AgenticLayer

        tree = self.root / 'authored'
        layer = AgenticLayer.initialize(tree, self.root / 'state')
        pref = tree / 'user-preferences'
        pref.mkdir(parents=True)
        (pref / 'agentic.yaml').write_text('schema_version: 1\nid: user-preferences\nname: Preferences\ndescription: Preferences.\nentries:\n  - id: preferences\n    kind: skill\n    description: Preferences.\n    when_to_use: Always.\n    path: SKILL.md\n')
        (pref / 'SKILL.md').write_text('---\nname: preferences\ndescription: Preferences.\n---\nPreferences.\n')
        rule = pref / 'scoped/skills/role/imported-role-skills/owner-input.md'
        rule.parent.mkdir(parents=True)
        rule.write_text('Initial unique rule.')
        instructions = self.resolver.require_agentic_view().runtime_instructions()
        view = HostAgenticView.__new__(HostAgenticView)
        view._layer = layer
        ids = [name.removeprefix('qorqut-role-') for name in ALWAYS_SKILLS]
        view._bindings = {('role', 'ordubashy'): {'skills': [
            {'native_skill_id': item, 'canonical_entry': 'imported-role-skills/' + item} for item in ids]}}
        originals = {name: ('---\nname: ' + name + '\ndescription: Test.\n---\n'
                            '## Owner preferences\nOriginal body of ' + name + '.\n').encode() for name in ALWAYS_SKILLS}
        view.skill_files = lambda kind, package, skill_id, **kw: {'SKILL.md': originals['qorqut-role-' + skill_id]}
        view.runtime_instructions = lambda: instructions
        role = SimpleNamespace(kind='role', id='ordubashy', version='1', digest='role',
                               skills=[{'id': item, 'name': 'qorqut-role-' + item} for item in ids])
        profile = SimpleNamespace(data={}, scope=SimpleNamespace(global_capabilities=()))
        self.resolver.require_agentic_view = lambda: view
        self.resolver.packages_for_profile = lambda profile: [role]
        self.resolver._extension_skills = lambda *args, **kwargs: []
        self.resolver.managed_skills = lambda *args, **kwargs: AgentConfigResolver.managed_skills(self.resolver, *args, **kwargs)
        self.data.update(role={'id': 'ordubashy'}, context_refresh_required=False,
                         mandatory_context={'rendered': 'Context.', 'instructions': '', 'context': 'Context.'})

        def resolve(*args, **kwargs):
            metadata, _ = self.resolver.managed_skills(profile, selection={})
            self.data['skills'] = metadata
            self.data['agentic_catalog_revision'] = view.catalog_revision
            selected = {item['name']: item['materialization_hash'] for item in metadata}
            saved = self.registrations[0]['projection_json']['selected_skills'] if self.registrations else selected
            drift = [] if selected == saved else ['selected_skills_changed']
            status = {'ready': not drift, 'projection_drift': drift, 'compatibility': {'supported': True}}
            self.data['preparation'] = {'ready': not drift, 'runtimes': {name: dict(status) for name in ('claude-code', 'codex')}}
            return SimpleNamespace(effective_config_id='config', to_dict=lambda: self.data)

        self.resolver.resolve_agent_config = resolve
        cleanup = {'SKILL.md': b'---\nname: cleanup\ndescription: Test.\n---\nCleanup.\n'}
        principal = Principal(AGENT_ID, 'agent')
        with (mock.patch.object(preparation, 'skill_projection', REAL_SKILL_PROJECTION),
              mock.patch('qorqut_agentic.behavior.workspace.documents', REAL_DOCUMENTS),
              mock.patch('qorqut.management.identity.configured_ordubashy', return_value=AGENT_ID),
              mock.patch('qorqut.agents.resolver.AgentProfile', return_value=profile),
              mock.patch.object(cleanup_workflow, 'skill_metadata', return_value={'name': 'cleanup'}),
              mock.patch.object(cleanup_workflow, 'skill_files', return_value=cleanup),
              mock.patch('qorqut.bootstrap.qorqbot_guide.skill_files', return_value={}),
              mock.patch('qorqut.bootstrap.tool_permissions.refresh', return_value=False),
              mock.patch('qorqut.agents.resolver.start_briefing', return_value={})):
            preparation.prepare_agent(self.resolver, principal, endpoint='http://127.0.0.1:1096',
                                      versions={'claude-code': '2.1.0'}, interpreter=sys.executable)
            registration_id = self.registrations[0]['id']
            name = 'qorqut-role-owner-input'
            for index, body in enumerate(('Initial unique rule.', 'Edited unique rule.', None, 'Added unique rule.')):
                if body is None:
                    rule.unlink()
                else:
                    rule.write_text(body)
                for runtime in ('claude-code', 'codex'):
                    session = f'{runtime}-{index}'
                    result = AgentConfigResolver._bootstrap(self.resolver, principal, registration_id=registration_id,
                        session_id=session, event='startup', last_effective_config_id='config', runtime=runtime)
                    self.assertTrue(result['ready'], result)
                    agents = (self.workspace / 'AGENTS.md').read_text()
                    self.assertEqual(agents.count(originals[name].decode().strip()), 1)
                    for marker in ('Initial unique rule.', 'Edited unique rule.', 'Added unique rule.'):
                        self.assertNotIn(marker, agents)
                    for root in ('.claude', '.agents'):
                        text = (self.workspace / root / 'skills' / name / 'SKILL.md').read_text()
                        for marker in ('Initial unique rule.', 'Edited unique rule.', 'Added unique rule.'):
                            self.assertEqual(marker in text, marker == body)
                    notice = owner_rules_context(result, self.workspace, session, False, runtime, SimpleNamespace(), 400)
                    self.assertEqual(name in notice, body is not None)
                    # With the composed start file and the installed skill, the block holds exactly the rule, although
                    # the skill's own text has a preferences heading too.
                    if runtime == 'claude-code':
                        block = owner_rules_context(result, self.workspace, session + '-start', False, runtime,
                                                    SimpleNamespace(), 400, block_room=9500)
                        self.assertEqual(f'ask the owner.\n\n{body}\n\nEnd of preferences for {name}.' in block,
                                         body is not None)

            # A workspace prepared without a rule also receives one added later.
            rule.unlink()
            shutil.rmtree(self.workspace)
            self.workspace.mkdir(parents=True)
            self.registrations.clear()
            self.credentials.clear()
            preparation.prepare_agent(self.resolver, principal, endpoint='http://127.0.0.1:1096',
                                      versions={'claude-code': '2.1.0'}, interpreter=sys.executable)
            agents = (self.workspace / 'AGENTS.md').read_bytes()
            rule.write_text('Rule added after preparation.')
            for runtime in ('claude-code', 'codex'):
                session = 'rule-free-' + runtime
                result = AgentConfigResolver._bootstrap(self.resolver, principal,
                    registration_id=self.registrations[0]['id'], session_id=session, event='startup',
                    last_effective_config_id='config', runtime=runtime)
                self.assertTrue(result['ready'], result)
                self.assertEqual((self.workspace / 'AGENTS.md').read_bytes(), agents)
                for root in ('.claude', '.agents'):
                    self.assertIn('Rule added after preparation.',
                                  (self.workspace / root / 'skills' / name / 'SKILL.md').read_text())
                self.assertIn(name, owner_rules_context(result, self.workspace, session, False, runtime,
                                                       SimpleNamespace(), 400))


if __name__ == "__main__":
    unittest.main()
