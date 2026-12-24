"""The Learning Applier's two workflows over the real Signoff service: observations and their clusters, delta proposals
and the approval request each one gets, and what the owner's answer does to a proposal."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import subprocess
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationContext, InvocationOptions, PolicyDecision, Principal, new_id, plain

from qorqut.domains.owner_inputs import OwnerInputs
from qorqut.experience.operations import Experience
from qorqut.experience.runs import Runs
from qorqut.signoffs.ports import HostFocus, SignoffDomains

from private_thread_runtime import build_runtime

SUNDAY = datetime(2026, 11, 22, 3, 0, 30, tzinfo=timezone.utc)      # half a minute past the daily 03:00
EVENT = '0123456789abcdef0123456789abcdef'                         # a Trace event id: 32 hex characters


class Opener:
    """The session opener and its managed runtime, as ``Runs`` uses them: one agent, one conversation at a time."""

    def __init__(self):
        self.managed, self.wake, self.phase, self.conversation, self.opened, self.fail = self, True, 'idle', None, [], None

    def handle(self, agent_id):
        if self.conversation is None:
            return None
        return NS(client=NS(status=lambda: {'status': 'ok', 'state': 'ready', 'phase': self.phase, 'session_id': self.conversation}))

    def wakeable(self, agent_id):
        return self.wake

    def admitted(self):
        return nullcontext()

    def replace(self, profile, closing, compose, key):
        if self.fail:
            raise DomainError(self.fail, 'The session did not open')
        self.opened.append({'closing': closing, 'text': compose(), 'key': key})
        self.conversation = f'conversation-{len(self.opened)}'
        return self.conversation


class ExperienceCase(unittest.TestCase):
    """The tools registered on the private-thread test runtime, with a Learning Applier added. Holds no test of its own."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        runtime.registry = runtime.application.registry
        self.now, self.tick, self.archives, self.opener = SUNDAY, 0.0, {}, Opener()
        runtime.native_chat = NS(indexer=NS(archive=lambda profile: self.archives[profile['agent_id']]), opener=self.opener)
        runtime.application.attention = NS(legacy=NS(resolve=lambda ctx, found, uow: {**found, 'label': 'A record', 'project_slug': None}))
        OwnerInputs(runtime, clock=lambda: self.now).register()
        self.owner, self.lead, self.worker = (ctx.principal_id for ctx in (runtime.owner, runtime.coordinator, runtime.worker))
        self.applier = self.agent('learning-applier', 'Overseer')
        contexts = {ctx.principal_id: ctx for ctx in (runtime.owner, runtime.coordinator, runtime.worker, self.applier)}
        runtime.application.policy.context_for = lambda agent, **_: contexts[agent]
        # As the host's policy does (``composition.policy._experience``), the owner's check of a rule is always held.
        allow, self.held = runtime.application.policy.resolve, {'experience_rule_check'}
        runtime.application.policy.resolve = lambda ctx, descriptor, targets, uow: (
            PolicyDecision('signoff', 'test', {'global_capability': descriptor.global_capability})
            if descriptor.name in self.held else allow(ctx, descriptor, targets, uow))
        # The Signoff service tells the Focus port of every status change; the host adds the proposals' observer to it.
        domains = SignoffDomains().bind(focus_board=NS(release_signoff=lambda *a: None))
        runtime.signoffs.ports = replace(runtime.signoffs.ports, focus=HostFocus(domains))
        self.runs = Runs(runtime, clock=lambda: self.now, monotonic=lambda: self.tick,
                         spawn=lambda target, *args: target(*args), environ={}, zone='UTC')
        self.experience = Experience(runtime, clock=lambda: self.now, runs=self.runs).register()
        domains.observe(self.experience.signoff_updated)
        profile = patch('qorqut.native_chat.store.active_profile', lambda conn, agent, *a, **k: {'agent_id': agent})
        profile.start()
        self.addCleanup(profile.stop)

    # ----- fixtures --------------------------------------------------------------------------------------------------

    def agent(self, role, name):
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': name})
            uow.repository('agent_profiles', project_id=None).insert({
                'agent_id': identity, 'principal_id': identity, 'name': role, 'workspace': '/' + role,
                'status': 'active', 'profile_json': {'name': role, 'status': 'active', 'role': {'id': role}, 'runtime': 'claude-code',
                                                    'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})
        return InvocationContext(Principal(identity, 'agent'), source='mcp', profile_revision=1,
                                 global_capabilities={'read_global_context'})

    def call(self, operation, args=None, *, ctx=None):
        return self.runtime.application.invoke(ctx or self.applier, operation, {'scope': 'global', **(args or {})},
                                               InvocationOptions(idempotency_key=new_id()))

    def ok(self, operation, args=None, *, ctx=None):
        result = self.call(operation, args, ctx=ctx)
        self.assertEqual(result.status, 'ok', result.error and plain(result.error))
        return plain(result.data)

    def refused(self, operation, args=None, *, ctx=None, code='validation_error', says=''):
        result = self.call(operation, args, ctx=ctx)
        self.assertEqual((result.status, result.error and result.error['code']), ('error', code), result.error and plain(result.error))
        self.assertIn(says, result.error['message'])
        return plain(result.error)

    def pass_(self, seconds=100):
        """One look of the backend at the queue, later."""
        self.tick += seconds
        self.runs.step()

    def start(self, kind):
        """Queue a run of this kind now and start it; returns its id."""
        run = self.ok('experience_run_request', {'kind': kind}, ctx=self.runtime.owner)['run']
        self.pass_()        # marks it running and opens the fresh conversation
        self.pass_()        # records the conversation
        self.assertEqual(self.row(run['id'])['state'], 'running')
        return run['id']

    def row(self, run_id):
        with self.runtime.database.read() as uow:
            return uow.repository('experience_runs').get(run_id)

    def observation(self, text='Ordubashy said the invoice was sent; it was not.', **more):
        return {'text': text, 'kind': 'agent_failure', 'class': 'agent_failure', 'events': [EVENT], 'subject': 'Ordubashy',
                'evidence': [{'ref': 'chat:abc123', 'quote': 'sent'}], **more}

    def file(self, run, *observations):
        return self.ok('experience_observations_submit', {'run_id': run, 'observations': list(observations)})

    def signoff(self, identity, ctx=None):
        return self.ok('signoffs_get', {'signoff_id': identity}, ctx=ctx or self.runtime.owner)['signoff']

    def answer(self, signoff_id, **response):
        signoff = self.signoff(signoff_id)
        result = self.runtime.signoffs.respond(
            self.runtime.owner, signoff_id, proposal_revision=signoff['proposal_revision'], payload_hash=signoff['payload_hash'],
            expected_status_revision=signoff['status_revision'], idempotency_key=new_id(), **response)
        self.assertEqual(result.status, 'ok', result.error and plain(result.error))

    def proposal(self, identity):
        return self.ok('agentic_delta_proposal_get', {'proposal_id': identity})['proposal']

    def proposed(self, **more):
        """An extraction that filed two observations under one cluster, then a review that proposed a change for it."""
        extraction = self.start('extraction')
        filed = self.file(extraction, self.observation(new_cluster={'label': 'Ordubashy reports work done that is not done'}),
                          self.observation('Ordubashy told the owner the form was filed; the form was still a draft.',
                                           new_cluster={'label': 'ordubashy reports work done that is not done'}))
        self.ok('experience_run_finish', {'run_id': extraction, 'summary': 'Read one day.'})
        self.now += timedelta(hours=3)
        review = self.start('review')
        cluster = filed['observations'][0]['cluster']['id']
        made = self.ok('agentic_delta_proposal_submit', {
            'run_id': review, 'title': 'Check the record before reporting work as done',
            'problem': 'Ordubashy reports work as done from memory, and twice it was not done.',
            'change': 'In the Ordubashy brief, require reading the Task or the sent item before telling the owner it is done.',
            'target_kind': 'core', 'cluster_ids': [cluster], 'observation_ids': [filed['observations'][1]['id']], **more})['proposal']
        return review, cluster, made


class ObservationTests(ExperienceCase):
    def test_observations_are_filed_under_a_cluster_and_clusters_rank_by_how_often(self):
        run = self.start('extraction')
        first = self.file(run, self.observation(new_cluster={'label': 'Ordubashy reports work done that is not done',
                                                             'description': 'Says done before checking the record.'}),
                          self.observation('The owner had to send the file himself.', kind='owner_complaint',
                                           new_cluster={'label': 'Ordubashy hands work back to the owner'}))
        self.assertEqual((first['filed'], [cluster['label'] for cluster in first['new_clusters']]),
                         (2, ['Ordubashy reports work done that is not done', 'Ordubashy hands work back to the owner']))
        done, handed = (item['cluster']['id'] for item in first['observations'])
        # The same problem again: under the existing cluster by its id, and by a label that differs only in case and spacing.
        again = self.file(run, self.observation('Again reported as sent.', cluster_id=done),
                          self.observation('And again.', new_cluster={'label': 'ordubashy  reports work DONE that is not done'}))
        self.assertEqual((again['new_clusters'], [item['cluster'] for item in again['observations']][-1]),
                         ([], {'id': done, 'label': 'Ordubashy reports work done that is not done', 'observations': 3}))
        listed = self.ok('experience_clusters_list', ctx=self.runtime.coordinator)
        self.assertEqual([(cluster['rank'], cluster['id'], cluster['observations'], cluster['unaddressed']) for cluster in listed['clusters']],
                         [(1, done, 3, 3), (2, handed, 1, 1)])
        self.assertEqual((listed['clusters_total'], listed['observations_total']), (2, 4))
        one = self.ok('experience_cluster_get', {'cluster_id': handed}, ctx=self.runtime.owner)
        self.assertEqual([(item['kind'], item['subject'], item['text'], item['evidence']) for item in one['observations']],
                         [('owner_complaint', 'Ordubashy', 'The owner had to send the file himself.', [{'ref': 'chat:abc123', 'quote': 'sent'}])])
        self.assertEqual(self.ok('experience_run_get')['running']['filed_so_far'], {'observations_filed': 4, 'clusters_created': 2})

    def test_a_filing_is_refused_whole_with_every_reason(self):
        run = self.start('extraction')
        error = self.refused('experience_observations_submit', {'run_id': run, 'observations': [
            self.observation(), self.observation(cluster_id='missing'),
            self.observation(cluster_id='missing', new_cluster={'label': 'Both at once'}),
            self.observation(new_cluster={'label': 'A fine one'}, occurred_at='last Tuesday')]}, says='Nothing was filed.')
        self.assertEqual(len(error['details']['problems']), 4)
        self.assertEqual(self.ok('experience_clusters_list')['clusters'], [])

    def test_only_the_learning_applier_files_and_only_in_a_running_extraction(self):
        run = self.start('extraction')
        arguments = {'run_id': run, 'observations': [self.observation(new_cluster={'label': 'A problem'})]}
        for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker):
            self.refused('experience_observations_submit', arguments, ctx=ctx, code='forbidden')
        self.refused('experience_clusters_list', ctx=self.runtime.worker, code='forbidden')
        # An extraction ends with a summary alone: no report has to be read to its end first.
        finished = self.ok('experience_run_finish', {'run_id': run, 'summary': 'Read one quiet day.'})['run']
        self.assertEqual((finished['state'], finished['result']),
                         ('done', {'summary': 'Read one quiet day.', 'observations_filed': 0, 'clusters_created': 0}))
        self.refused('experience_observations_submit', arguments, code='invalid_transition', says='not running')
        review = self.start('review')
        self.refused('experience_observations_submit', {**arguments, 'run_id': review}, says='belongs to the experience extraction')


class ProposalTests(ExperienceCase):
    def test_a_delta_proposal_links_what_it_addresses_and_gets_an_approval_request_for_the_owner(self):
        review, cluster, made = self.proposed()
        self.assertEqual((made['number'], made['state'], made['addresses'], made['needs_revision']),
                         (1, 'waiting_for_approval', {'observations': 1, 'clusters': 1}, False))
        self.assertEqual(([item['label'] for item in made['clusters']], [item['text'] for item in made['observations']]),
                         (['Ordubashy reports work done that is not done'],
                          ['Ordubashy told the owner the form was filed; the form was still a draft.']))
        request = made['approval_request']
        self.assertEqual((request['state'], request['open'], request['requests_filed']), ('pending', True, 1))
        # The request is a Signoff of the Learning Applier's that the owner can open and decide.
        signoff = self.signoff(request['signoff_id'])
        self.assertEqual((signoff['category'], signoff['state'], signoff['proposer_principal_id'], signoff['actionable']),
                         ('input_request', 'pending', self.applier.principal_id, True))
        self.assertEqual(signoff['title'], 'Delta proposal 1: Check the record before reporting work as done')
        self.assertEqual(([choice['id'] for choice in signoff['input']['choices']], signoff['input']['response_policy']),
                         (['approve', 'reject'], 'owner_only'))
        self.assertEqual((signoff['attention']['notify'], signoff['attention']['urgent'], signoff['attention']['blocking']),
                         (True, False, False))
        for part in ('Problem\nOrdubashy reports work as done from memory', 'Proposed change\nIn the Ordubashy brief',
                     '- Cluster "Ordubashy reports work done that is not done" (2 observations)',
                     '- Observation on Ordubashy: Ordubashy told the owner the form was filed'):
            self.assertIn(part, signoff['input']['explanation'])
        # Both observations of the cluster are now addressed, and the cluster names the proposal.
        listed = self.ok('experience_clusters_list')['clusters'][0]
        self.assertEqual((listed['unaddressed'], [(item['number'], item['state']) for item in listed['delta_proposals']]),
                         (0, [(1, 'waiting_for_approval')]))
        self.assertEqual(self.ok('experience_run_get')['running']['filed_so_far'], {'delta_proposals_filed': 1})
        self.assertEqual(self.ok('experience_run_finish', {'run_id': review, 'summary': 'One proposal.'})['run']['state'], 'done')

    def test_review_approval_is_not_a_release_or_a_verification(self):
        _, _, proposal = self.proposed()
        self.answer(proposal['approval_request']['signoff_id'], selected_choices=['approve'])
        target = {'subject_kind': 'proposal', 'subject_id': proposal['id']}
        self.assertEqual(self.proposal(proposal['id'])['implementation'], 'awaiting_application')
        owner = self.runtime.owner
        current = self.ok('instruction_progress_get', target, ctx=owner)
        self.assertEqual(current['state'], 'approved')
        self.assertTrue(current['approved_at'])
        self.assertNotIn('published_at', current)
        self.assertNotIn('receipts', current)

    def test_only_unconditional_plugin_approval_queues_once_and_never_starts_application(self):
        from qorqut_agentic.layer import AgenticLayer
        from qorqut.experience.instructions import latest
        self.installation()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        layer = self.runtime.agentic_layer = AgenticLayer.initialize(root / 'agentic', root / 'state')
        review, cluster, core = self.proposed()
        def plugin(title):
            return self.ok('agentic_delta_proposal_submit', {
                'run_id': review, 'title': title, 'problem': 'A problem that was observed.',
                'change': 'A change to make to it.', 'target_kind': 'plugin', 'target_name': 'email-management',
                'cluster_ids': [cluster]})['proposal']
        first, second = plugin('Apply this'), plugin('This has conditions')
        self.answer(core['approval_request']['signoff_id'], selected_choices=['approve'])
        self.answer(first['approval_request']['signoff_id'], selected_choices=['approve'])
        self.answer(second['approval_request']['signoff_id'], selected_choices=['approve'], notes='Only if reviewed first.')
        self.assertTrue(self.proposal(second['id'])['needs_revision'])
        for _ in range(2):
            with self.runtime.database.transaction() as uow:
                self.experience.settle(uow)
        with self.runtime.database.read() as uow:
            self.assertIsNone(latest(uow, 'proposal', core['id']))
            self.assertIsNone(latest(uow, 'proposal', second['id']))
            approved = latest(uow, 'proposal', first['id'])
            self.assertEqual(approved['sequence'], 1)
            self.assertEqual(approved['state'], 'approved')
            app = layer.overseer.applications.get(approved['evidence_json']['application_id'])
            self.assertEqual(app['phase'], 'queued')
            self.assertIsNone(app['run_id'])

    def test_a_plugin_proposal_publishes_only_with_a_change_to_its_own_plugin(self):
        from qorqut.agentic.view import HostAgenticView
        from qorqut.experience.instructions import latest
        from qorqut.overseer.operations import OverseerOperations
        from test_stopped_publication_recovery import prepare_application, publishing_layer
        NOTE, TEXT = 'user-preferences/scoped/skills/role/imported-role-skills/owner-input.md', 'Synthetic note.\n'
        self.installation()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        rt = self.runtime
        layer = rt.agentic_layer = publishing_layer(root)
        view = rt.agentic_view = object.__new__(HostAgenticView)
        view._layer = layer
        view._bindings = {
            ('plugin', 'email-management'): {'package_id': 'imported-email-management', 'enabled': True, 'template': False},
            ('role', 'ordubashy'): {'enabled': True, 'template': False, 'skills': [
                {'native_skill_id': 'owner-input', 'canonical_entry': 'imported-role-skills/asset-e7fd82311103ade31a44'}]}}
        view._entries = {ref: layer.catalog.read_entry(ref)['entry']
                         for ref in ('imported-role-skills/asset-e7fd82311103ade31a44',)}
        rt.experience = self.experience
        rt.overseer = OverseerOperations(rt)
        rt.overseer.executor_ready = True
        for target, value in (('qorqut.overseer.operations.current_overseer', (rt.worker, None)),
                              ('qorqut.overseer.continuation.require_run', None)):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

        review, cluster, _ = self.proposed()

        def publish(files):
            made = self.ok('agentic_delta_proposal_submit', {
                'run_id': review, 'title': 'Change ' + new_id(), 'problem': 'A problem that was observed.',
                'change': 'A change to make to it.', 'target_kind': 'plugin', 'target_name': 'email-management',
                'cluster_ids': [cluster]})['proposal']
            self.answer(made['approval_request']['signoff_id'], selected_choices=['approve'])
            with rt.database.transaction() as uow:
                self.experience.settle(uow)
            with rt.database.read() as uow:
                application = latest(uow, 'proposal', made['id'])['evidence_json']['application_id']
            prepared = prepare_application(layer, self.applier.principal_id, application, files)
            args = {'application_id': application, 'expected_revision': prepared['revision'], 'operation_id': new_id()}
            return made['id'], args, lambda: rt.overseer.mutate('overseer_application_publish', self.applier, args)

        def receipts(identity):
            with rt.database.read() as uow:
                return [row['state'] for row in uow.connection.execute(
                    "SELECT state FROM instruction_receipts WHERE subject_id=? ORDER BY sequence", (identity,))]

        def git(*args):
            return subprocess.run(['git', '-C', str(layer.root), *args], capture_output=True, check=True).stdout

        # Neither a skill rule alone nor a lookalike folder is a change to the plugin the owner approved.
        skill = '---\nname: email\ndescription: Email.\n---\nRead the thread first.\n'
        for files in ({NOTE: TEXT}, {'plugins/imported-email-management-2/SKILL.md': skill}):
            identity, args, call = publish(files)
            head = git('rev-parse', 'HEAD')
            with self.assertRaises(DomainError) as refused:
                call()
            self.assertEqual(refused.exception.code, 'validation_error')
            self.assertIn('plugins/imported-email-management/', refused.exception.message)
            self.assertEqual((git('rev-parse', 'HEAD'), git('status', '--porcelain', '--untracked-files=all')), (head, b''))
            self.assertFalse((layer.root / NOTE).exists())
            self.assertEqual(receipts(identity), ['approved'])
            app = layer.overseer.applications.get(args['application_id'])
            self.assertEqual((app['phase'], app['merge']), ('prepared', None))
            with layer._ctx.store.reader() as conn:
                self.assertIsNone(conn.execute('SELECT 1 FROM overseer_publications WHERE application_id=?',
                                               (args['application_id'],)).fetchone())

        identity, _, call = publish({NOTE: TEXT, 'plugins/imported-email-management/SKILL.md': skill})
        call()
        call()  # the same operation again
        self.assertEqual((layer.root / NOTE).read_text(), TEXT)
        self.assertEqual(receipts(identity), ['approved', 'published'])

    def test_a_signoff_note_can_contain_a_separate_future_instruction(self):
        _, _, proposal = self.proposed()
        signoff = proposal['approval_request']['signoff_id']
        note = 'No. Use bullet points for reports.'
        self.answer(signoff, selected_choices=['reject'], notes=note)
        with self.runtime.database.read() as uow:
            row = uow.connection.execute("SELECT id, json_extract(decision_json,'$.message_id') AS note_id "
                                         "FROM signoff_submissions WHERE signoff_id=?", (signoff,)).fetchone()
            submission = row['id']
        args = {'source_id': 'submission:' + submission, 'scope_hint': 'reports',
                'clause_start': 4, 'clause_end': len(note)}
        captured = self.ok('owner_directive_capture', args, ctx=self.runtime.owner)
        self.assertTrue(captured['created'])
        alias = {**args, 'source_id': 'signoff-note:' + row['note_id']}
        duplicate = self.ok('owner_directive_capture', alias, ctx=self.runtime.owner)
        self.assertEqual(duplicate, {'created': False, 'directive_id': captured['directive_id']})
        self.refused('owner_directive_capture', {**alias, 'scope_hint': 'unrelated'}, ctx=self.runtime.owner, code='conflict')
        self.assertEqual(self.proposal(proposal['id'])['implementation'], 'rejected')
        self.assertEqual(self.ok('owner_directives_list', ctx=self.runtime.owner)['directives'][0]['state'], 'pending')

    def test_capture_uses_the_original_comment_feedback_or_answer_notes(self):
        _, _, proposal = self.proposed()
        signoff = proposal['approval_request']['signoff_id']
        owner, service = self.runtime.owner, self.runtime.signoffs
        note = 'Use bullet points for reports.'
        args = {'scope_hint': 'reports', 'clause_start': 0, 'clause_end': len(note)}
        for kind, payload, selector in (
                ('comment', {'text': note}, ''),
                ('decision', {'decision': 'reject', 'feedback': note}, ''),
                ('response', {'answers': [{'question_id': 'a'}, {'question_id': 'b', 'notes': note}]}, ':answer:1')):
            with self.subTest(kind=kind):
                with self.runtime.database.transaction() as uow:
                    row = uow.repository('signoffs', project_id=None).get(signoff)
                    message = ('Format? Other. ' if selector else '') + note
                    note_id = service.notes.decision_message(owner, row, message, uow)
                    decision = {'message_id': note_id}
                    if selector:
                        decision = {'answers': [{}, decision]}
                    saved = service.submissions.capture(owner, row, payload, decision, uow, kind=kind)
                source = 'submission:' + saved['submission_id']
                selection = {**args, 'source_id': source + selector}
                record = self.ok('owner_directive_capture', selection, ctx=owner)
                self.assertTrue(record['created'])
                alias = {**args, 'source_id': 'signoff-note:' + note_id}
                if selector:
                    self.refused('owner_directive_capture', alias, ctx=owner)
                    for suffix in ('', ':answer:0', ':answer:01', ':answer:2'):
                        self.refused('owner_directive_capture', {**args, 'source_id': source + suffix}, ctx=owner)
                else:
                    duplicate = self.ok('owner_directive_capture', alias, ctx=owner)
                    self.assertEqual(duplicate, {'created': False, 'directive_id': record['directive_id']})
        self.assertEqual(len(self.ok('owner_directives_list', ctx=owner)['directives']), 3)

    def test_the_owners_choice_sets_the_proposal_approved_or_rejected(self):
        _, _, first = self.proposed()
        self.answer(first['approval_request']['signoff_id'], selected_choices=['approve'], notes='Yes, do it.')
        approved = self.proposal(first['id'])
        self.assertEqual((approved['state'], approved['needs_revision'], approved['approval_request']['state']),
                         ('approved', False, 'answered'))
        self.assertTrue(approved['decided_at'])
        self.assertEqual(approved['owner'][0]['decision'], {'choices': ['approve'], 'at': approved['decided_at'], 'note': 'Yes, do it.'})
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.repository('agentic_delta_proposals').get(first['id'])['decided_by'], self.owner)
        # A decided proposal is not revised.
        self.refused('agentic_delta_proposal_revise', {'proposal_id': first['id'], 'title': 'Another title'},
                     code='invalid_transition', says='approved')
        review = self.row(first['run_id'])['id']
        second = self.ok('agentic_delta_proposal_submit', {
            'run_id': review, 'title': 'A second one', 'problem': 'The same problem, seen from the tool side.',
            'change': 'Rename the tool so its name says what it does.', 'target_kind': 'core',
            'observation_ids': [first['observations'][0]['id']]})['proposal']
        self.answer(second['approval_request']['signoff_id'], selected_choices=['reject'])
        self.assertEqual([(item['number'], item['state']) for item in self.ok('agentic_delta_proposals_list', ctx=self.runtime.owner)['proposals']],
                         [(2, 'rejected'), (1, 'approved')])
        self.assertEqual(self.ok('agentic_delta_proposals_list', {'state': 'rejected'})['counts'],
                         {'waiting_for_approval': 0, 'approved': 1, 'rejected': 1})
        # A rejected proposal no longer addresses anything; a new proposal may name it as the one it replaces.
        self.refused('agentic_delta_proposal_submit', {
            'run_id': review, 'title': 'Third', 'problem': 'The problem again.', 'change': 'Another way to solve it.',
            'target_kind': 'core', 'observation_ids': [first['observations'][0]['id']], 'replaces_id': 'missing'},
            says='names no delta proposal')

    def test_an_answer_in_words_leaves_the_proposal_waiting_until_it_is_revised(self):
        _, cluster, made = self.proposed()
        old = made['approval_request']['signoff_id']
        self.answer(old, notes='Not the brief. Put it in the skill instead.')
        waiting = self.proposal(made['id'])
        self.assertEqual((waiting['state'], waiting['needs_revision'], waiting['approval_request']['open']),
                         ('waiting_for_approval', True, False))
        self.assertEqual(waiting['owner'][0]['decision']['note'], 'Not the brief. Put it in the skill instead.')
        revised = self.ok('agentic_delta_proposal_revise', {
            'proposal_id': made['id'], 'change': 'In the reporting skill, require reading the Task before telling the owner it is done.',
            'cluster_ids': [cluster], 'observation_ids': [], 'note': 'Moved from the brief to the skill, as the owner asked.'})['proposal']
        fresh = revised['approval_request']
        self.assertEqual((fresh['open'], fresh['requests_filed'], fresh['signoff_id'] != old, revised['addresses']),
                         (True, 2, True, {'observations': 0, 'clusters': 1}))
        explanation = self.signoff(fresh['signoff_id'])['input']['explanation']
        self.assertIn('What changed in this revision\nMoved from the brief to the skill, as the owner asked.', explanation)
        self.assertIn('In the reporting skill', explanation)
        self.assertEqual([entry['signoff_id'] for entry in revised['owner']], [old, fresh['signoff_id']])
        # Revising while the request is open withdraws it and files another; nothing to change is refused.
        self.refused('agentic_delta_proposal_revise', {'proposal_id': made['id']}, says='Nothing changes')
        again = self.ok('agentic_delta_proposal_revise', {'proposal_id': made['id'], 'title': 'Check the record first'})['proposal']
        self.assertEqual((self.signoff(fresh['signoff_id'])['state'], again['approval_request']['requests_filed']), ('cancelled', 3))
        self.answer(again['approval_request']['signoff_id'], selected_choices=['approve'])
        self.assertEqual(self.proposal(made['id'])['state'], 'approved')

    def test_a_proposal_names_real_observations_and_is_filed_only_in_a_running_review(self):
        review, cluster, made = self.proposed()
        base = {'run_id': review, 'title': 'Another', 'problem': 'A problem that was observed.', 'change': 'A change to make to it.',
                'target_kind': 'core'}
        self.refused('agentic_delta_proposal_submit', base, says='at least one observation or cluster')
        self.refused('agentic_delta_proposal_submit', {**base, 'cluster_ids': ['missing'], 'observation_ids': ['gone']},
                     says='No observation has the id gone. No cluster has the id missing.')
        self.refused('agentic_delta_proposal_submit', {**base, 'cluster_ids': [cluster], 'replaces_id': made['id']},
                     says='still waiting for approval')
        self.refused('agentic_delta_proposal_submit', {**base, 'cluster_ids': [cluster]}, ctx=self.runtime.coordinator, code='forbidden')
        self.ok('experience_run_finish', {'run_id': review, 'summary': 'One proposal.'})
        self.refused('agentic_delta_proposal_submit', {**base, 'cluster_ids': [cluster]}, code='invalid_transition')
        self.assertEqual(len(self.ok('agentic_delta_proposals_list')['proposals']), 1)

    def installation(self):
        """Two plugins (one is an extension's own plugin part), the extensions the owner selected and the ones a folder holds."""
        with self.runtime.database.transaction() as uow:
            for name in ('email-management', 'treg'):
                uow.connection.execute("INSERT INTO artifacts(kind,artifact_id,version,digest,stored_path,created_at) "
                                       "VALUES('plugin',?,'1.0.0',?,'/p','now')", (name, name))
        self.runtime.selection = NS(ids=('slack', 'whatsapp'))
        self.runtime.extension_registry = NS(list=lambda connection: [NS(id='treg', folder='/e/treg'), NS(id='offered', folder=None)])

    def test_a_proposal_has_one_target_that_the_reads_and_the_owner_s_card_show(self):
        self.installation()
        review, cluster, core = self.proposed()
        base = {'run_id': review, 'title': 'Another', 'problem': 'A problem that was observed.', 'change': 'A change to make to it.',
                'cluster_ids': [cluster]}
        submit = lambda kind, name: self.ok('agentic_delta_proposal_submit', {**base, 'target_kind': kind, 'target_name': name})['proposal']
        plugin, whatsapp, treg = (submit('plugin', 'email-management'), submit('extension', 'whatsapp'), submit('extension', 'treg'))
        shown = lambda found: (found['target_kind'], found['target_name'])
        self.assertEqual([shown(found) for found in (core, plugin, whatsapp, treg)],
                         [('core', None), ('plugin', 'email-management'), ('extension', 'whatsapp'), ('extension', 'treg')])
        # Both reads return the two fields, the list newest first.
        self.assertEqual([shown(found) for found in self.ok('agentic_delta_proposals_list', ctx=self.runtime.owner)['proposals']],
                         [('extension', 'treg'), ('extension', 'whatsapp'), ('plugin', 'email-management'), ('core', None)])
        self.assertEqual(shown(self.proposal(plugin['id'])), ('plugin', 'email-management'))
        with self.runtime.database.read() as uow:
            row = uow.repository('agentic_delta_proposals').get(core['id'])
        self.assertEqual((row['target_kind'], row['target_name']), ('core', None))
        # The owner's card names the target on its first line, under the title.
        for found, line in ((core, 'Target: core'), (plugin, 'Target: plugin · email-management'),
                            (whatsapp, 'Target: extension · whatsapp'), (treg, 'Target: extension · treg')):
            explanation = self.signoff(found['approval_request']['signoff_id'])['input']['explanation']
            self.assertEqual(explanation.split('\n')[0], line)
            self.assertTrue(explanation.split('\n\n')[1].startswith('The Learning Applier proposes this change'))

    def test_a_target_is_refused_unless_its_kind_and_name_fit_what_this_installation_has(self):
        self.installation()
        review, cluster, made = self.proposed()
        base = {'run_id': review, 'title': 'Another', 'problem': 'A problem that was observed.', 'change': 'A change to make to it.',
                'cluster_ids': [cluster]}
        # A kind is always required.
        self.assertEqual(self.refused('agentic_delta_proposal_submit', base)['field_errors'],
                         {'$': "'target_kind' is a required property"})
        self.assertIn('target_kind', self.refused('agentic_delta_proposal_submit', {**base, 'target_kind': 'engine'})['field_errors'])
        self.refused('agentic_delta_proposal_submit', {**base, 'target_kind': 'core', 'target_name': 'whatsapp'},
                     says='The target core is Qorqbot itself and takes no target_name')
        for kind in ('plugin', 'extension'):
            self.refused('agentic_delta_proposal_submit', {**base, 'target_kind': kind}, says=f'The target {kind} needs target_name')
            self.refused('agentic_delta_proposal_submit', {**base, 'target_kind': kind, 'target_name': 'nothing'},
                         says=f'No {kind} has the id "nothing"')
        self.refused('agentic_delta_proposal_submit', {**base, 'target_kind': 'plugin', 'target_name': 'nothing'},
                     says='The plugins of this installation: email-management.')
        self.refused('agentic_delta_proposal_submit', {**base, 'target_kind': 'extension', 'target_name': 'nothing'},
                     says='The extensions of this installation: slack, treg, whatsapp.')
        # Each name belongs to one kind: an extension's own plugin part is the extension's, and an extension folder with no code
        # selected is still installed; an index entry with no folder is not.
        self.refused('agentic_delta_proposal_submit', {**base, 'target_kind': 'plugin', 'target_name': 'treg'},
                     says='"treg" is an extension: use target_kind extension.')
        self.refused('agentic_delta_proposal_submit', {**base, 'target_kind': 'extension', 'target_name': 'email-management'},
                     says='"email-management" is a plugin: use target_kind plugin.')
        self.refused('agentic_delta_proposal_submit', {**base, 'target_kind': 'extension', 'target_name': 'offered'},
                     says='No extension has the id "offered"')
        # Nothing was filed by any of them.
        self.assertEqual([item['id'] for item in self.ok('agentic_delta_proposals_list')['proposals']], [made['id']])

    def test_a_revision_keeps_names_or_changes_the_target_and_a_proposal_without_one_must_name_it(self):
        self.installation()
        _, _, made = self.proposed()
        revise = lambda **more: self.ok('agentic_delta_proposal_revise', {'proposal_id': made['id'], **more})['proposal']
        # The target is kept when the revision does not name one.
        self.assertEqual((revise(title='Check the record first')['target_kind'], self.proposal(made['id'])['target_name']), ('core', None))
        moved = revise(target_kind='plugin', target_name='email-management', note='This belongs in the plugin.')
        self.assertEqual((moved['target_kind'], moved['target_name']), ('plugin', 'email-management'))
        self.assertEqual(self.signoff(moved['approval_request']['signoff_id'])['input']['explanation'].split('\n')[0],
                         'Target: plugin · email-management')
        # A name alone changes it within the kind the proposal has; a kind alone names the whole target again.
        self.assertEqual(revise(target_name='treg', target_kind='extension')['target_name'], 'treg')
        self.assertEqual(revise(target_name='whatsapp')['target_name'], 'whatsapp')
        self.refused('agentic_delta_proposal_revise', {'proposal_id': made['id'], 'target_name': 'nothing'}, says='No extension has the id')
        self.refused('agentic_delta_proposal_revise', {'proposal_id': made['id'], 'target_kind': 'plugin'}, says='needs target_name')
        self.assertEqual(revise(target_kind='core')['target_name'], None)
        self.refused('agentic_delta_proposal_revise', {'proposal_id': made['id'], 'target_name': 'whatsapp'}, says='takes no target_name')
        # Nothing to change is still refused, with the target now part of what may change.
        self.refused('agentic_delta_proposal_revise', {'proposal_id': made['id'], 'target_kind': 'core'}, says='Nothing changes')
        # A proposal filed before targets existed has none; its revision names one.
        with self.runtime.database.transaction() as uow:
            uow.connection.execute('UPDATE agentic_delta_proposals SET target_kind=NULL, target_name=NULL WHERE id=?', (made['id'],))
        old = self.proposal(made['id'])
        self.assertEqual((old['target_kind'], old['target_name']), (None, None))
        self.refused('agentic_delta_proposal_revise', {'proposal_id': made['id'], 'title': 'A fresh title'},
                     says='names where its change lands')
        fixed = revise(title='A fresh title', target_kind='extension', target_name='slack')
        self.assertEqual((fixed['target_kind'], fixed['target_name']), ('extension', 'slack'))
        # The database refuses a target that is half given, whatever the tools do.
        for sql in ("UPDATE agentic_delta_proposals SET target_kind='plugin', target_name=NULL",
                    "UPDATE agentic_delta_proposals SET target_kind='core', target_name='slack'",
                    "UPDATE agentic_delta_proposals SET target_kind=NULL, target_name='slack'",
                    "UPDATE agentic_delta_proposals SET target_kind='engine', target_name=NULL"):
            with self.assertRaises(DomainError) as refusal, self.runtime.database.transaction() as uow:
                uow.connection.execute(sql)
            self.assertIn('data constraint', refusal.exception.message)

    def test_a_decision_the_observer_missed_is_made_up_for(self):
        _, _, made = self.proposed()
        with patch.object(self.experience, 'settle', side_effect=RuntimeError('storage hiccup')), \
                self.assertLogs('qorqut.experience.operations', 'WARNING'):
            self.answer(made['approval_request']['signoff_id'], selected_choices=['reject'], notes='No.')
        # The owner's answer stood although the proposal did not follow it.
        self.assertEqual((self.signoff(made['approval_request']['signoff_id'])['state'], self.proposal(made['id'])['state']),
                         ('answered', 'waiting_for_approval'))
        with self.runtime.database.transaction() as uow:
            self.assertEqual(self.experience.settle(uow), [made['id']])
        self.assertEqual(self.proposal(made['id'])['state'], 'rejected')


class PolicyTests(ExperienceCase):
    def decision(self, name, role, *, defaults=None, overrides=None):
        from qorqut.composition.policy import resolve_operation_policy
        return resolve_operation_policy(name, defaults or {}, overrides or {}, self.runtime.registry, role_id=role, scope='global').mode

    def test_the_tools_of_a_run_are_the_learning_appliers_and_the_reads_also_the_coordinators(self):
        from qorqut.composition.policy import (EXPERIENCE_FILING, EXPERIENCE_READS, EXPERIENCE_RULE_CHECK, EXPERIENCE_WORK,
                                                TRACE_READS)
        # ``experience_conversations`` and ``experience_message_get`` are retired: their names stay declared, nothing handles them.
        retired = {'experience_conversations', 'experience_message_get'}
        # The full service registers skill_rules_list with the other domains; this test runtime does not.
        from qorqut.domains.skill_rules import SkillRules
        SkillRules(None).register(self.runtime.registry)
        registered = {entry.name for entry in self.runtime.registry.entries()
                      if (entry.name.startswith(('experience_', 'agentic_delta_proposal', 'instruction_at'))
                          or entry.name in {'flare_raise', 'flare_close', 'flare_get', 'flares_list', 'skill_rules_list'})
                      and entry.name not in retired}
        # The four trace_* read tools are in the same set; ``test_trace_tools`` registers and checks them.
        trace_tools = TRACE_READS - {'instruction_at'}
        self.assertEqual(registered, (EXPERIENCE_WORK - trace_tools) | EXPERIENCE_READS | EXPERIENCE_FILING | {EXPERIENCE_RULE_CHECK, 'flare_raise'})
        for name in EXPERIENCE_WORK - trace_tools:
            self.assertEqual([self.decision(name, role) for role in ('learning-applier', 'ordubashy', 'session', None)],
                             ['allow', 'deny', 'deny', 'deny'], name)
        for name in EXPERIENCE_READS:
            self.assertEqual([self.decision(name, role) for role in ('learning-applier', 'ordubashy', 'session', None)],
                             ['allow', 'allow', 'deny', 'deny'], name)
        # No role file and no override gives a tool to another role; a deny in either is respected.
        self.assertEqual(self.decision('experience_tool_problems', 'ordubashy', overrides={'experience_tool_problems': 'allow'}), 'deny')
        self.assertEqual(self.decision('experience_clusters_list', 'session', defaults={'experience_clusters_list': 'allow'}), 'deny')
        self.assertEqual(self.decision('experience_clusters_list', 'ordubashy', overrides={'experience_clusters_list': 'deny'}), 'deny')
        self.assertEqual(self.decision('experience_run_finish', 'learning-applier', defaults={'experience_run_finish': 'deny'}), 'deny')


class RetiredFilingTests(ExperienceCase):
    def test_retirement_runs_on_the_first_reconcile_pass_only(self):
        from qorqut.service.runtime import once
        calls = []
        retire = once(lambda uow: calls.append(uow))
        retire('first pass')
        retire('second pass')
        self.assertEqual(calls, ['first pass'])

    def test_every_agent_gets_the_exact_retirement_message_and_no_rows_are_created(self):
        from qorqut.composition.policy import resolve_operation_policy
        from qorqut.experience.operations import RETIRED_FILE
        for role in ('session', 'ordubashy', 'learning-applier', None):
            self.assertEqual(resolve_operation_policy('experience_observation_file', {}, {}, self.runtime.registry,
                                                      role_id=role, scope='global').mode, 'allow')
        for ctx in (self.runtime.worker, self.runtime.coordinator, self.applier):
            for args in ({}, {'kind': 'owner_complaint', 'subject': 'all agents', 'text': 'A rule from the owner.'},
                         {'kind': 'invalid', 'events': ['invalid']}):
                result = self.call('experience_observation_file', args, ctx=ctx)
                self.assertEqual((result.status, result.error['code'], result.error['message']),
                                 ('error', 'operation_unavailable', RETIRED_FILE))
        with self.runtime.database.read() as uow:
            for table in ('experience_observations', 'experience_clusters', 'signoffs'):
                self.assertEqual(uow.connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)

    def test_rule_check_remains_hidden_and_cannot_be_staged(self):
        from qorqut.composition.policy import resolve_operation_policy
        from qorqut.transport.mcp import RegisteredAgentCaller
        self.assertFalse(RegisteredAgentCaller.exposes(self.runtime.registry.get('experience_rule_check')))
        self.assertTrue(RegisteredAgentCaller.exposes(self.runtime.registry.get('experience_observation_file')))
        for role in ('ordubashy', 'learning-applier', None):
            self.assertEqual(resolve_operation_policy('experience_rule_check', {}, {}, self.runtime.registry,
                                                      role_id=role, scope='global').mode, 'signoff')
        self.refused('experience_rule_check', {'observation_id': 'old', 'text': 'A rule'}, ctx=self.runtime.worker,
                     code='operation_unavailable', says='Retired:')

    def test_retire_pass_withdraws_pending_cards_and_preserves_history_and_observations(self):
        with self.runtime.database.transaction() as uow:
            uow.repository('experience_clusters').insert({
                'id': 'old-cluster', 'label': 'Filed by agents', 'description': '',
                'created_by': self.worker, 'created_at': '2026-11-01T00:00:00Z'})
            uow.repository('experience_observations').insert({
                'id': 'old-rule', 'cluster_id': 'old-cluster', 'kind': 'owner_complaint', 'subject': 'all agents',
                'text': 'A rule from the owner.', 'created_by': self.worker, 'created_at': '2026-11-01T00:00:00Z',
                'owner_check': 'unchecked', 'check_signoff_id': 'pending'})
            for identity, state, operation in (('pending', 'pending', 'experience_rule_check'),
                                                ('applied', 'applied', 'experience_rule_check'),
                                                ('rejected', 'rejected', 'experience_rule_check'),
                                                ('other', 'pending', 'another_operation')):
                uow.repository('signoffs', project_id=None).insert({
                    'id': identity, 'review_scope_kind': 'global', 'proposer_principal_id': self.worker,
                    'operation_name': operation, 'operation_version': 1, 'proposal_revision': 1,
                    'payload_hash': identity, 'change_set': b'{}', 'preview_json': {'title': 'Approve proposed learning'},
                    'expected_targets_json': [], 'policy_binding_json': {'operations': {'rule': {'binding': {
                        'global_capability': 'read_global_context'}}}}, 'affected_scope_json': {'kind': 'global'},
                    'state': state, 'updated_sequence': uow.next_sequence('signoffs'),
                    'created_at': '2026-11-01T00:00:00Z', 'updated_at': '2026-11-01T00:00:00Z'})
        before = {identity: self.signoff(identity) for identity in ('pending', 'applied', 'rejected', 'other')}
        with self.runtime.database.read() as uow:
            observation = dict(uow.connection.execute("SELECT * FROM experience_observations WHERE id='old-rule'").fetchone())
        with self.runtime.database.transaction() as uow:
            self.assertEqual(self.experience.retire_checks(uow), ['pending'])
        after = {identity: self.signoff(identity) for identity in before}
        self.assertEqual(after['pending']['state'], 'cancelled')
        self.assertEqual(after['pending']['status_revision'], before['pending']['status_revision'] + 1)
        self.assertGreater(after['pending']['updated_sequence'], before['pending']['updated_sequence'])
        for identity in ('applied', 'rejected', 'other'):
            self.assertEqual(after[identity], before[identity])
        with self.runtime.database.transaction() as uow:
            self.assertEqual(self.experience.retire_checks(uow), [])
            self.assertEqual(dict(uow.connection.execute("SELECT * FROM experience_observations WHERE id='old-rule'").fetchone()), observation)
        self.assertEqual(self.signoff('pending'), after['pending'])


if __name__ == '__main__':
    unittest.main()
