"""Historical brief Signoffs remain readable after their writer is removed."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import unittest

from qorqut.signoffs.ports import PrivateSignoffVisibility
from qorqut_operations.contracts import canonical_bytes, canonical_hash, new_id, plain
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.records.public_ids import public_id
import test_signoff_sources as fixture
import test_signoff_acknowledge as agents


# Synthetic copy of a pre-removal input, including its saved form and immutable
# change-set structure. Tests bind fixture identities to their isolated database;
# no installed operation builds or submits a brief.
FROZEN_ARGUMENTS = {
    'scope': 'global', 'source': {'type': 'task', 'id': 'work', 'project_id': None},
    'request_key': 'spec-turn-17', 'kind': 'spec', 'title': 'Garden shed quotes',
    'owner_ask': 'Find the original quotes and compare the two sheds separately.',
    'summary': 'Two sheds were offered; the second quote has not been read.',
    'prompt': 'Start with the first quote, then check the Task.',
    'sources': [{'layer': 'context', 'label': 'First quote', 'reference': 'project:research/notes/quote.md',
                 'purpose': 'Find the sizes and prices', 'location': 'lines 7-15', 'status': 'inspected'}],
    'missing_sources': ['Operations: Task thread not accessible.', 'Context: Second quote unavailable.'],
}
FROZEN_TEXT = """## Owner's request
Find the original quotes and compare the two sheds separately.

## Background and developments
Source Task · `tasks_get` `{"task_id": "work", "response_detail": "full", "scope": "global"}`

Two sheds were offered; the second quote has not been read.

## Where to start
Start with the first quote, then check the Task.

## Context

### First quote
Find the sizes and prices

- project:research/notes/quote.md · lines 7-15
- Inspected. Owner must include the original before handing off.

## Gaps and access limits
- Operations: Task thread not accessible.
- Context: Second quote unavailable."""
FROZEN_FORM = {'kind': 'request', 'title': 'Garden shed quotes', 'explanation': FROZEN_TEXT,
               'selection_mode': 'none', 'selection_required': False, 'choices': [], 'notes_required': True,
               'response_policy': 'owner_only'}
FROZEN_ATTENTION = {'notify': True, 'urgent': False, 'blocking': False, 'reason': '', 'deadline': None}
FROZEN_BINDING = {'operations': {'brief_submit': {'binding': {'global_capability': 'read_global_context'},
                                                   'mode': 'allow', 'provenance': 'synthetic'}},
                  'policy_revision': None, 'profile_revision': 1}
FROZEN_RESOURCE = {'namespace': None, 'project_id': None, 'resource_id': '00000000-0000-4000-8000-000000000000',
                   'resource_type': 'signoffs'}
FROZEN_PREVIEW_RESOURCE = {'label': '00000000-0000-4000-8000-000000000000',
                           'resource_id': '00000000-0000-4000-8000-000000000000', 'resource_type': 'signoffs'}
FROZEN_PLAN = {
    'affected_scope': {'kind': 'global'}, 'arguments': FROZEN_ARGUMENTS,
    'changes': [{'action': 'input_create', 'kind': 'record', 'operation_name': None, 'resource': FROZEN_RESOURCE,
                 'values': {'attention': FROZEN_ATTENTION, 'form': FROZEN_FORM, 'request_key': 'brief:placeholder'}}],
    'encoding_version': 2,
    'expected_targets': [{'content_hash': None, 'exists': False, 'resource': FROZEN_RESOURCE, 'revision': None}],
    'initiated_by_principal_id': None, 'operation_name': 'brief_submit', 'operation_version': 1,
    'policy_binding': FROZEN_BINDING,
    'preview': {'affected_scope': {'kind': 'global'}, 'changes': [
        {'fields': [{'after': FROZEN_ATTENTION, 'before': None, 'path': 'attention'},
                    {'after': FROZEN_FORM, 'before': None, 'path': 'form'},
                    {'after': 'brief:placeholder', 'before': None, 'path': 'request_key'}],
         'kind': 'structured', 'resource': FROZEN_PREVIEW_RESOURCE}], 'effects': [], 'rationale': '',
        'resources': [FROZEN_PREVIEW_RESOURCE], 'title': 'Submit an owner-only brief'},
    'principal_id': '00000000-0000-4000-8000-000000000000',
    'proposer_agent_id': '00000000-0000-4000-8000-000000000000', 'review_project_id': None,
    'review_scope': {'kind': 'global'}, 'target_namespace': 'global',
}


class ResearchSpecRequestTests(unittest.TestCase):
    task = fixture.SignoffSourceTests.task
    invoke = fixture.SignoffSourceTests.invoke
    agent = agents.AcknowledgeTests.agent

    def setUp(self):
        fixture.SignoffSourceTests.setUp(self)
        self.coordinator = agents.AcknowledgeTests.coordinator(self)
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=? WHERE id='service'",
                                   (self.coordinator.principal_id,))

    def payload(self, **changes):
        return {**deepcopy(FROZEN_ARGUMENTS), 'source': dict(self.source), **changes}

    def historical(self, args=None, *, text=None):
        """Insert one frozen pre-removal row into the isolated test database."""
        args = deepcopy(args or self.payload())
        source = args['source']
        project = source['project_id']
        identity = new_id()
        key = 'brief:' + canonical_hash([source['id'], args['request_key']])
        form = {**deepcopy(FROZEN_FORM), 'title': args['title'],
                'explanation': FROZEN_TEXT if text is None else text}
        scope = {'kind': 'project', 'project_id': project} if project else {'kind': 'global'}
        resource = {**FROZEN_RESOURCE, 'resource_id': identity, 'project_id': project}
        plan = deepcopy(FROZEN_PLAN)
        plan.update(arguments=args, affected_scope=scope, review_scope=scope, review_project_id=project,
                    principal_id=self.coordinator.principal_id, proposer_agent_id=self.coordinator.principal_id,
                    target_namespace='project:' + project if project else 'global')
        plan['changes'][0].update(resource=resource,
            values={'attention': deepcopy(FROZEN_ATTENTION), 'form': form, 'request_key': key})
        plan['expected_targets'][0]['resource'] = resource
        plan['preview']['affected_scope'] = scope
        preview_resource = {**FROZEN_PREVIEW_RESOURCE, 'label': identity, 'resource_id': identity}
        plan['preview']['changes'][0]['resource'] = preview_resource
        plan['preview']['resources'] = [preview_resource]
        for field in plan['preview']['changes'][0]['fields']:
            field['after'] = {'attention': FROZEN_ATTENTION, 'form': form, 'request_key': key}[field['path']]
        raw = canonical_bytes(plan)
        ctx = replace(self.coordinator, project_id=project, review_project_id=project)
        with self.db.transaction() as uow:
            row = uow.repository('signoffs', project_id=project).insert({
                'id': identity, 'category': 'input_request', 'request_key': key,
                'review_scope_kind': 'project' if project else 'global',
                'proposer_principal_id': self.coordinator.principal_id, 'proposer_agent_id': self.coordinator.principal_id,
                'initiated_by_principal_id': None, 'operation_name': 'brief_submit', 'operation_version': 1,
                'proposal_revision': 1, 'payload_hash': hashlib.sha256(raw).hexdigest(), 'change_set': raw,
                'preview_json': {'title': form['title'], 'explanation': form['explanation'], 'input': form},
                'expected_targets_json': [], 'policy_binding_json': deepcopy(FROZEN_BINDING),
                'affected_scope_json': scope, 'state': 'pending',
                'updated_sequence': uow.next_sequence('signoffs'), 'created_at': self.signoffs.clock()})
            self.signoffs.inputs.attention(identity, deepcopy(FROZEN_ATTENTION), uow, actor_id=ctx.principal_id)
            link = self.signoffs.sources.link(ctx, identity, source, uow)
            card = self.signoffs._dto(row, uow, ctx=ctx)
        return {'signoff': card, 'link': link}

    def ok(self, result):
        self.assertEqual(result.status, 'ok', result.error)
        return plain(result.data)

    def count(self, table):
        with self.db.read() as uow:
            return uow.connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    def test_removed_writer_is_absent_from_registry_and_invocation(self):
        self.assertFalse(self.registry.known('brief_submit'))
        self.assertNotIn('brief_submit', {entry.name for entry in self.registry.entries()})
        self.assertNotIn('brief_submit', {descriptor.name for descriptor in self.registry.installed()})
        result = self.app.invoke(self.coordinator, 'brief_submit', self.payload(), {'idempotency_key': new_id()})
        self.assertEqual(result.error['code'], 'operation_unavailable')
        self.assertEqual(self.count('signoffs'), 0)
        self.assertTrue(self.registry.known('signoffs_input_create'))

    def test_removed_operations_use_stored_signoff_projection(self):
        brief = self.historical()['signoff']
        for operation in ('agents_create', 'agent_terminal_start'):
            with self.subTest(operation=operation):
                self.assertFalse(self.registry.known(operation))
                with self.db.transaction() as uow:
                    repo = uow.repository('signoffs', project_id=None)
                    original = repo.get(brief['id'])
                    identity, title = new_id(), 'Previously approved action'
                    row = repo.insert({**original, 'id': identity, 'operation_name': operation,
                        'category': 'internal_change', 'request_key': None, 'state': 'applied',
                        'preview_json': {'title': title, 'changes': [], 'effects': []},
                        'decision_json': {'kind': 'approve', 'by': self.owner},
                        'apply_result_json': {'status': 'ok', 'data': {'saved': True}},
                        'updated_sequence': uow.next_sequence('signoffs')})
                    uow.connection.execute(
                        'INSERT INTO apply_receipts '
                        '(id,principal_id,target_namespace,operation_name,payload_hash,change_set,signoff_id,state,'
                        'result_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                        (identity, self.coordinator.principal_id, 'global', operation, row['payload_hash'],
                         row['change_set'], identity, 'applied', '{"status":"ok","data":{"saved":true}}',
                         row['created_at'], row['updated_at']))
                    public_id(uow.connection, 'receipt', identity)
                shown = self.invoke('signoffs_get', {'signoff_id': identity})['signoff']
                self.assertEqual((shown['title'], shown['state'], shown['decision']['kind']), (title, 'applied', 'approve'))
                self.assertEqual(shown['apply_result']['data'], {'saved': True})
                self.assertNotIn('receipt_id', shown)
                listed = self.invoke('signoffs_list', {'operation_name': operation})['items']
                self.assertIn(identity, {item['id'] for item in listed})
        self.assertEqual(self.invoke('signoffs_get', {'signoff_id': brief['id']})['signoff']['input'], brief['input'])

    def check_update_replay(self, operation, project):
        visibility = PrivateSignoffVisibility({
            'brief_submit': lambda ctx, uow: is_coordinator(uow.connection, ctx.principal_id),
        })
        self.signoffs.ports = replace(self.signoffs.ports, narrowing=visibility)
        payload = self.payload()
        if project:
            payload['scope'] = 'project'
            payload['source'] = {'type': 'task', 'id': 'project-work', 'project_id': project}
        brief = self.historical(payload)['signoff']
        target = {'signoff_id': brief['id']}
        if not project:
            target['scope'] = 'global'
        args = {**target, 'attention': {'notify': False}} if operation == 'signoffs_attention_set' else target

        def update(key):
            return self.app.invoke(self.coordinator, operation, args, {'project_id': project, 'idempotency_key': key})

        nonce = new_id()
        saved = self.ok(update(nonce))
        self.assertIn(payload['owner_ask'], saved['signoff']['input']['explanation'])
        if operation == 'signoffs_attention_set':
            self.assertFalse(saved['signoff']['attention']['notify'])
            current = self.invoke(operation, {**target, 'attention': {'notify': True, 'reason': 'Private reminder'}},
                                  project=project)
        else:
            self.assertEqual(saved['signoff']['state'], 'cancelled')
            current = saved
        receipts = self.count('idempotency_receipts')
        self.assertEqual(self.ok(update(nonce)), saved)
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=NULL WHERE id='service'")
        for key in (nonce, new_id()):
            with self.subTest(cached=key == nonce):
                result = update(key)
                self.assertEqual(result.error['code'], 'not_found')
                self.assertIsNone(result.data)
                for private in (brief['id'], payload['title'], payload['owner_ask'], payload['summary'], 'Private reminder'):
                    self.assertNotIn(private, str(result.to_dict()))
        current.pop('notification', None)      # said by the write alone
        self.assertEqual(self.invoke('signoffs_get', target, project=project), current)
        self.assertEqual(self.count('idempotency_receipts'), receipts)
        self.assertEqual(self.count('signoffs'), 1)
        self.assertEqual(self.count('signoff_source_links'), 1)

    def test_global_attention_replay_rechecks_visibility(self):
        self.check_update_replay('signoffs_attention_set', None)

    def test_project_attention_replay_rechecks_visibility(self):
        self.check_update_replay('signoffs_attention_set', self.project)

    def test_global_cancellation_replay_rechecks_visibility(self):
        self.check_update_replay('signoffs_input_cancel', None)

    def test_project_cancellation_replay_rechecks_visibility(self):
        self.check_update_replay('signoffs_input_cancel', self.project)
