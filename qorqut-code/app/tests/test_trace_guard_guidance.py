"""Guarded write hints at MCP discovery/receipt and the actual offline outcome entry point."""
import copy
import unittest

from qorqut.transport.mcp import tool_schema
from qorqut.transport.mcp_presentation import present
from qorqut_operations.projects.archive import ProjectArchive
from qorqut_operations.contracts import plain
from task_harness import Harness


class Capture:
    def __init__(self):
        self.by_name = {}
    def register(self, descriptor):
        self.by_name[descriptor.name] = descriptor
    def get(self, name):
        return self.by_name[name]


class ArchiveDiscoveryTests(unittest.TestCase):
    def test_mcp_names_required_revision_and_owner_review_without_changing_domain_fields(self):
        registry = Capture()
        ProjectArchive(None).register(registry)
        descriptor = registry.get('project_archive')
        before = plain(descriptor.input_schema)
        shown = tool_schema(registry, 'project_archive')
        self.assertIn('expected_revision', shown['required'])
        self.assertIn('idempotency_key', shown['required'])
        self.assertIn('project_config_get', shown['properties']['expected_revision']['description'])
        self.assertIn('same project_id', shown['properties']['expected_revision']['description'])
        self.assertIn('owner approval', shown['properties']['expected_revision']['description'])
        # This is transport metadata, not a new domain argument or a relaxed guard.
        self.assertEqual(plain(descriptor.input_schema), before)
        self.assertNotIn('expected_revision', descriptor.input_schema['properties'])
        self.assertNotIn('expected_revision', tool_schema(registry, 'project_archived_list')['properties'])


class SignoffReceiptTests(unittest.TestCase):
    def test_claim_shows_the_exact_persisted_clauses_and_dispositions(self):
        dispositions = [
            {'clause_id': 's:0', 'kind': 'no_action', 'reason': 'Informational update only.'},
            {'clause_id': 's:1', 'kind': 'answered', 'ref': {'type': 'task', 'id': 'T1'}, 'reply_id': 'M1'},
        ]
        clauses = [{'id': 's:0', 'kind': 'informational', 'text': 'FYI', 'followup_key': 's:0'},
                   {'id': 's:1', 'kind': 'question', 'text': 'Which?', 'followup_key': 's:1'}]
        source = {'status': 'ok', 'data': {'submission': {'id': 's', 'signoff_id': 'sg',
            'input_kind': 'response', 'payload': {'notes': 'FYI; which?'},
            'processing': {'status': 'processing', 'generation': 3, 'lease_until': 'later',
                           'clauses': clauses, 'dispositions': dispositions}}}}
        before = copy.deepcopy(source)
        compact = present('signoffs_submission_claim', source, 'compact')['data']['submission']
        self.assertEqual(compact['processing']['clauses'], clauses)
        self.assertEqual(compact['processing']['dispositions'], dispositions)
        self.assertEqual(source, before)
        self.assertEqual(present('signoffs_submission_claim', source, 'full'), source)

    def test_handle_receipt_keeps_required_no_action_reason(self):
        disposition = {'clause_id': 's:0', 'kind': 'no_action', 'reason': 'Already recorded.'}
        source = {'status': 'ok', 'data': {'submission': {'id': 's', 'signoff_id': 'sg',
            'processing': {'status': 'handled', 'generation': 1, 'dispositions': [disposition]}}}}
        handled = present('signoffs_submission_handle', source, 'compact')['data']['submission']
        self.assertEqual(handled['processing']['dispositions'], [disposition])


class OutcomeGuidanceTests(Harness):
    def setUp(self):
        super().setUp()
        self.task_record = self.task(None)
        added = self.ok(self.invoke(self.lead, 'tasks_outcome_add', {
            'task_id': self.task_record['id'], 'outcome_key': 'billing', 'description': 'Check billing',
            'source_ref': 'submission:1', 'evidence_key': 'provider:billing/v1',
            'evidence_requirement': 'Read back exact billing', 'next_actor_id': self.worker,
            'next_check_at': '2099-01-01T00:00:00Z'}, None))
        self.item = added['outcomes'][0]

    def report(self, **changes):
        args = {'task_id': self.task_record['id'], 'outcome_id': self.item['id'],
                'expected_outcome_revision': self.item['revision'], 'evidence_key': self.item['evidence_key'],
                'reference': 'Provider check', 'label': 'worker_reported',
                'next_actor_id': self.worker, 'next_check_at': '2099-01-01T00:00:00Z'}
        args.update(changes)
        args = {key: value for key, value in args.items() if value is not None}
        return self.invoke(self.worker, 'tasks_outcome_report', args, None)

    def test_only_missing_followup_field_is_identified_and_no_effect_is_written(self):
        result = self.report(next_actor_id=None)
        self.assertEqual(result.status, 'error', result.to_dict())
        self.assertIn('missing: next_actor_id.', result.error['message'])
        self.assertEqual(self.rows('SELECT * FROM task_outcome_evidence'), [])
        self.assertEqual(self.report().status, 'ok')

    def test_wrong_evidence_key_refuses_and_points_to_current_task_read(self):
        result = self.report(evidence_key='wrong')
        self.assertEqual(result.status, 'error', result.to_dict())
        self.assertIn('tasks_get', result.error['message'])
        self.assertIn('evidence_requirement', result.error['message'])
        self.assertEqual(self.rows('SELECT * FROM task_outcome_evidence'), [])
        self.assertEqual(self.report().status, 'ok')


# The discovered schema above is not the authorization guard: exercise the real
# MCP dispatch and the same archive policy rule with synthetic records too.
import asyncio
from dataclasses import replace
from types import SimpleNamespace as NS
from qorqut_operations.contracts import ArtifactRef, InvocationOptions, new_id
from qorqut_operations.projects.archive import archive_approval_rule
from test_mcp_public_ids import transport
from test_project_hierarchy import Fixture as ProjectFixture


class ArchiveTransportTests(ProjectFixture):
    def test_revision_is_enforced_and_owner_review_rule_stays(self):
        project = self.create('Fixture')
        project_id = project['id']
        current = self.row(project_id)['revision']
        args = {'project_id': project_id, 'rationale': 'Done', 'idempotency_key': new_id()}
        ctx = replace(self.coordinator, role_artifact_ref=ArtifactRef('ordubashy', '1', '0'*64))
        caller = transport(self.db, self.app.registry, self.app, ctx)
        actor = NS(principal=NS(id=self.coordinator_id, kind='agent'))
        missing = asyncio.run(caller._single_result('project_archive', args, actor))
        self.assertEqual((missing['status'], missing['error']['code']), ('error', 'revision_conflict'))
        self.assertIsNone(self.row(project_id)['archived_at'])
        stale = self.app.invoke(self.owner, 'project_archive', {'project_id': project_id, 'rationale': 'Done'},
            InvocationOptions(idempotency_key=new_id(), expected_revision=current + 1))
        self.assertEqual((stale.status, stale.error['code']), ('error', 'revision_conflict'))
        self.assertIsNone(self.row(project_id)['archived_at'])
        decision = archive_approval_rule('project_archive', {'project_archive':'allow'}, {}, None,
            role_id='ordubashy', scope='global', resolve=None)
        self.assertEqual(decision.mode, 'signoff')
