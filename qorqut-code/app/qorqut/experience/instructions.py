"""An instruction is an approved delta proposal; directives remain only as recorded reviews."""
import copy
import logging
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from qorqut_operations.contracts import DomainError, canonical_hash, utc_now
from qorqut_agentic.errors import AgenticError
from qorqut.catalog.packages import native_skill_frontmatter
from qorqut.extension_package import package_id as extension_package_id
from qorqut.management.identity import installation_owner

from .schema import DIRECTIVES, PROPOSALS, RECEIPTS

LOG = logging.getLogger(__name__)
FIELDS = ('id', 'state', 'signoff_id', 'decided_at', 'decided_by', 'target_kind', 'target_name',
          'title', 'problem', 'change', 'requests')


def key(*values):
    return str(uuid5(NAMESPACE_URL, 'qorqut:instruction:' + canonical_hash(list(values))))


def latest(uow, kind, identity, *, state=None):
    row = uow.connection.execute(
        'SELECT id FROM instruction_receipts WHERE subject_kind=? AND subject_id=? '
        'AND (? IS NULL OR state=?) ORDER BY sequence DESC LIMIT 1',
        (kind, identity, state, state)).fetchone()
    return uow.repository(RECEIPTS).get(row['id']) if row else None


def progress(uow, proposal):
    if proposal['state'] != 'approved':
        return proposal['state']
    receipt = latest(uow, 'proposal', proposal['id'])
    return receipt['state'] if receipt else 'awaiting_application'


def _delivered_skill(runtime, view, key):
    """The files agents receive for a skill key; raises when no agent would be handed the skill."""
    from qorqut.agentic import skill_rules
    from qorqut.agents import cleanup_workflow
    from qorqut.agents.resolver import retired_skill
    from qorqut.bootstrap import email_guidance
    if key == skill_rules.CLEANUP_KEY:
        files = cleanup_workflow.skill_files(agentic_view=view)
        native_skill_frontmatter('core', cleanup_workflow.SKILL_NAME, files)
        return files
    kind, package, skill_id = key.split('/', 2)
    if kind == 'extension':
        # The extension's reader: one refused skill takes every skill of the extension away.
        identity = extension_package_id(package)
        skills, problem = view.extension_skills(identity, selection={'package_ids': [identity]})
        files = next((files for _, _, entry, files in skills if entry['entry_id'] == skill_id), None)
        if files is None:
            raise DomainError('invalid_agentic_skill', problem or 'The extension does not offer this skill')
        return files
    name = f'qorqut-{kind}-{skill_id}'
    if retired_skill(kind, {'id': skill_id, 'name': name}):
        raise DomainError('invalid_agentic_skill', 'This skill is retired and is given to no agent')
    native_id = next(native_id for (bound, native_id), binding in view._bindings.items()
                     if bound == kind and binding['enabled'] and not binding['template']
                     for item in binding.get('skills', ())
                     if skill_rules.native_key(view, kind, native_id, item['native_skill_id']) == key)
    native = SimpleNamespace(kind=kind, id=native_id, skills=({'id': skill_id},))
    files = view.skill_files(kind, native, skill_id, selection={'package_ids': [package]})
    if kind == 'plugin' and native_id == email_guidance.PLUGIN_ID:
        # As the resolver gives it out, with the guide's folder in the active layer filled in.
        files = {path: email_guidance.render(data, runtime.paths, agentic_view=runtime.agentic_view)
                 for path, data in files.items()}
    native_skill_frontmatter(kind, name, files)
    return files


def _enqueue(uow, layer, signoff, subject):
    from qorqut.overseer.inputs import canonical_response
    # Stable identities and operation IDs also cover a retry after only the portable store committed.
    overseer, sid = layer.overseer, signoff['id']
    proposal, delta = key(sid, 'proposal'), key(sid, 'delta')
    namespace = {'kind': 'global', 'project_id': None}
    request = {'provider': 'qorqut_signoff', 'signoff_id': sid, 'proposal_revision': signoff['proposal_revision'],
               'payload_hash': signoff['payload_hash']}
    intake = {'schema_version': 1, 'id': key(sid, 'review'), 'run_id': key(sid, 'intake'),
              'purpose': 'review', 'owner_scope': namespace, 'request_key': signoff['request_key'],
              'request_ref': request, 'choice_actions': {'approve': 'accept', 'reject': 'reject'},
              'targets': {'delta_id': delta, 'delta_revision': 1, 'application_id': None, 'plan_revision': None}}

    def resolve(binding, reference):
        if binding != intake or signoff['decision_json'].get('message_id'):
            raise DomainError('stale_revision', 'Expected the original unconditional approval')
        return canonical_response(uow, signoff, binding, reference, None)

    reference = {**request, 'status_revision': signoff['status_revision']}
    answer = resolve(intake, reference)
    if answer['selected_choice_ids'] != ['approve']:
        raise DomainError('invalid_transition', 'Only an approved change may enter the application queue')
    form = signoff['preview_json']['input']
    direct = 'scope_hint' in subject
    location = subject['scope_hint'] if direct else subject['target_name']
    scope = {'description': location, 'project_ids': [], 'work_types': [], 'workflow_refs': [],
             'conditions': [], 'exceptions': []}
    source = {'provider': 'operations', 'kind': 'signoff_response', 'record_id': sid, 'revision': str(reference['status_revision']),
              'content_hash': request['payload_hash'], 'origin_event_id': sid, 'episode_id': None,
              'actor_id': answer['owner_principal_id'], 'actor_kind': 'human', 'occurred_at': answer['answered_at'],
              'locator': {'signoff_id': sid}, 'scope': scope, 'namespace': namespace, 'availability': 'available',
              'provenance': {'producer_id': answer['owner_principal_id'], 'original_refs': [], 'overseer_origin': False}}
    change = form['explanation'] if direct else subject['change']
    common = {'schema_version': 1, 'summary': form['title'], 'change_direction': change, 'scope': scope,
              'target_refs': [] if direct else [location],
              'created_at': answer['answered_at'], 'created_by': signoff['proposer_principal_id']}
    overseer.proposals.record({
        **common, 'id': proposal, 'extraction_run_id': intake['run_id'],
        'observed_fact': 'Owner approved this change in Signoff ' + sid, 'interpretation': change,
        'origin_type': 'direct_instruction' if direct else 'decision',
        'sources': [{'ref': source, 'role': 'supporting'}]}, key(sid, 'record'))
    overseer.deltas.create({
        **common, 'delta_id': delta, 'revision': 1, 'proposal_ids': [proposal], 'uncertainties': [],
        'ranking_reason': 'Owner approval',
        'support_summary': {'proposal_count': 1, 'event_count': 1, 'episode_count': 0,
                            'event_refs': [sid], 'episode_refs': []}}, key(sid, 'create'))
    overseer.inputs.bind(intake, key(sid, 'bind'))
    result = overseer.apply_owner_response(intake['id'], {'reference': reference, 'interpretation': None},
                                           operation_id=key(sid, 'accept'),
                                           gateway=SimpleNamespace(resolve_response=resolve))
    if result['status'] != 'applied' or result['action'] != 'accept':
        raise DomainError('invalid_transition', 'The owner response did not accept this change')
    return {'instance_id': layer.instance_id, 'application_id': result['application_id'],
            'delta_id': delta, 'accepted_revision': 1}


class Instructions:
    def __init__(self, experience):
        self.experience, self.runtime = experience, experience.runtime

    def _subject(self, uow, kind, identity):
        """The immutable subject, for the journal only; never expose it to the publisher."""
        owner = installation_owner(uow)
        if kind == 'directive':
            row = uow.repository(DIRECTIVES).get(identity)
            if row and row['owner_id'] == owner:
                return row
        elif kind == 'proposal':
            row = uow.repository(PROPOSALS).get(identity)
            if row and row['state'] == 'approved' and row['decided_by'] == owner and row['target_kind'] == 'plugin':
                return {**{name: row[name] for name in FIELDS}, 'links': self.experience.links_of(uow, identity)}
        raise DomainError('not_found', 'No eligible instruction for this review')

    @staticmethod
    def _append(uow, link, state, actor, when, evidence):
        kind, identity = link['subject_kind'], link['subject_id']
        last = latest(uow, kind, identity)
        sequence = last['sequence'] + 1 if last else 1
        uow.repository(RECEIPTS).insert({
            'id': key(kind, identity, sequence), 'sequence': sequence, 'subject_kind': kind,
            'subject_id': identity, 'subject_hash': link['subject_hash'], 'actor_id': actor,
            'recorded_at': when, 'state': state, 'evidence_json': evidence})

    def settle(self, uow):
        rows = uow.connection.execute("""
            SELECT 'directive' AS kind, r.subject_id AS id, s.id AS signoff_id
            FROM instruction_receipts r JOIN signoffs s ON s.id=json_extract(r.evidence_json,'$.signoff_id')
            WHERE r.subject_kind='directive' AND r.state='pending' AND s.state='answered'
              AND NOT EXISTS (SELECT 1 FROM instruction_receipts n WHERE n.subject_kind='directive'
                              AND n.subject_id=r.subject_id AND n.sequence>r.sequence)
            UNION ALL
            SELECT 'proposal', p.id, p.signoff_id FROM agentic_delta_proposals p
            WHERE p.state='approved' AND p.target_kind='plugin' AND p.decided_by=?
              AND NOT EXISTS (SELECT 1 FROM instruction_receipts r WHERE r.subject_kind='proposal' AND r.subject_id=p.id)
            """, (installation_owner(uow),)).fetchall()
        for row in rows:
            try:
                self._decide(uow, row)
            except (AgenticError, DomainError):
                LOG.warning('Could not queue instruction %s. Will retry.', row['id'], exc_info=True)

    def _decide(self, uow, row):
        kind, identity = row['kind'], row['id']
        subject = self._subject(uow, kind, identity)
        signoff = uow.repository('signoffs', project_id=None).get(row['signoff_id'])
        decision = signoff['decision_json'] or {}
        if signoff['state'] != 'answered' or signoff['superseded_by_id'] or decision.get('by') != installation_owner(uow):
            return
        choice = tuple(decision.get('selected_choices') or ())
        if choice not in (('approve',), ('reject',)) or (choice == ('approve',) and decision.get('message_id')):
            return  # Never infer that a conditional answer permits application.
        evidence = {'signoff_id': signoff['id']}
        link = {'subject_kind': kind, 'subject_id': identity, 'subject_hash': canonical_hash(subject)}
        if kind == 'directive':
            pending = latest(uow, kind, identity)
            request_key = f"owner-directive:{identity}:{pending['sequence']}"
            if pending['subject_hash'] != link['subject_hash'] or signoff['request_key'] != request_key:
                raise DomainError('stale_revision', 'The instruction changed before approval')
            evidence['replaces_id'] = pending['evidence_json']['replaces_id']
        state = 'rejected'
        if choice == ('approve',):
            layer = getattr(self.runtime, 'agentic_layer', None)
            if not layer:
                return
            evidence.update(_enqueue(uow, layer, signoff, subject))
            state = 'approved'
        self._append(uow, link, state, decision['by'], decision['at'], evidence)

    @staticmethod
    def _approval(uow, application_id):
        found = uow.connection.execute(
            """SELECT id FROM instruction_receipts WHERE state='approved'
               AND json_extract(evidence_json, '$.application_id')=?""", (application_id,)).fetchone()
        return found and uow.repository(RECEIPTS).get(found['id'])

    def require_publishable(self, application):
        if application['phase'] != 'prepared' or application['merge']:
            return  # publish itself refuses another phase, and a finished publication is only replayed
        with self.runtime.database.read() as uow:
            approval = self._approval(uow, application['id'])
            if not approval:
                return
            subject = self._subject(uow, approval['subject_kind'], approval['subject_id'])
        changes = application['plan']['changes']
        if approval['subject_kind'] == 'proposal':
            self._require_plugin_change(subject, [change['path'] for change in changes])
        written = [change['path'] for change in changes
                   if change['action'] != 'delete' and change['path'].startswith('user-preferences/scoped/skills/')]
        if written:
            self._require_applied_rules(application, written)

    def _require_applied_rules(self, application, written):
        """Each skill rule written must reach its skill, and no rule that does now may stop fitting."""
        from qorqut.agentic import skill_rules
        view = self.runtime.agentic_view
        applications = self.runtime.agentic_layer.overseer.applications
        with applications.ctx.store.lock(exclusive=True):
            with applications.ctx.store.reader() as conn:
                execution = applications._last_execution(conn, application['id'], application['plan_revision'])
            candidate = copy.copy(view)  # the same installation, reading the integrated candidate
            layer = candidate._layer = applications._check_layer(execution, 'pre_merge')

        def judged_is_published():
            # A check checkout is reused: it must hold exactly the commit that publication merges.
            applications._check_clean(layer, execution['candidate_commit'], execution['candidate_tree'])

        judged_is_published()
        held = {row['path'] for row in skill_rules.rules_status(view)['rules'] if row['status'] == 'applied'}

        def skipped(path, problem):
            raise DomainError('validation_error', f'Nothing was published: {path} would be skipped. {problem}')

        def check():
            rows = {row['path']: row for row in skill_rules.rules_status(candidate)['rules']}
            skills = {}
            for path in [*written, *sorted(path for path in held if rows.get(path, {}).get('status') == 'over_limit')]:
                row = rows.get(path)
                if not row or row['status'] != 'applied':
                    skipped(path, row['reason'] if row else 'It is not read as a rule')
                try:
                    skills[row['key']] = _delivered_skill(self.runtime, candidate, row['key'])
                except (DomainError, UnicodeDecodeError) as error:
                    if getattr(error, 'code', None) == 'agentic_revision_conflict':
                        raise
                    skipped(path, getattr(error, 'message', str(error)))
            output, statuses = skill_rules.apply_rules(candidate, skills)
            for name, (_, applied) in output.items():
                if not applied:
                    skipped(statuses[name]['path'], statuses[name]['reason'])

        candidate.consistent(check)
        judged_is_published()

    def _require_plugin_change(self, subject, paths):
        view = getattr(self.runtime, 'agentic_view', None)
        layer = self.runtime.agentic_layer
        if subject['target_kind'] != 'plugin' or not view or view.layer is not layer:
            raise DomainError('operation_unavailable', 'Cannot resolve this proposal against the active installation')
        folder = f"plugins/{view.plugin_package_id(subject['target_name'])}/"
        if not any(path.startswith(folder) for path in paths):
            raise DomainError('validation_error',
                              f'The approved plan must identify the proposed plugin: change a file under {folder}')

    def published(self, actor, application):
        """Replay-safe after publish, publication recovery, and post-merge checks."""
        merge = application.get('merge')
        if not merge:
            return
        with self.runtime.database.read() as uow:
            approval = self._approval(uow, application['id'])
            if not approval:
                return
            kind, identity = approval['subject_kind'], approval['subject_id']
            subject = self._subject(uow, kind, identity)
        approved = approval['evidence_json']
        if (approved['instance_id'] != self.runtime.agentic_layer.instance_id
                or application['delta_id'] != approved['delta_id']
                or application['accepted_revision'] != approved['accepted_revision']):
            return
        evidence = self.publication({'subject_kind': kind, 'application_id': application['id'],
                                     'revision': merge['merged_commit']}, subject)
        if any(approved[name] != evidence[name] for name in ('instance_id', 'delta_id', 'accepted_revision')):
            return
        with self.runtime.database.transaction(operation='instruction.publication') as uow:
            self.experience.app.ensure_writes_open(uow)
            if (approval['actor_id'] != installation_owner(uow)
                    or canonical_hash(self._subject(uow, kind, identity)) != approval['subject_hash']):
                raise DomainError('stale_revision', 'The approved instruction changed')
            last = latest(uow, kind, identity)
            if last['id'] == approval['id']:
                when = evidence['published_at'] or utc_now()
                self._append(uow, approval, 'published', actor, when, evidence)
                if approved.get('replaces_id'):
                    old = latest(uow, 'directive', approved['replaces_id'])
                    if old and old['state'] in ('published', 'verified'):
                        self._append(uow, old, 'withdrawn', actor, when,
                                     {'replacement_id': identity, 'change_id': evidence['change_id']})
            elif last['state'] != 'published' or any(
                    last['evidence_json'].get(name) != value for name, value in evidence.items() if name != 'post_merge_checks'):
                return
            if evidence['post_merge_checks'] == 'passed' and evidence.get('behavior_checks'):
                self._append(uow, approval, 'verified', actor, utc_now(), evidence)

    def publication(self, args, subject):
        revision, application = args.get('revision'), args.get('application_id')
        if not revision or not revision.strip():
            raise DomainError('validation_error', 'Name the published revision')
        if not application:
            raise DomainError('validation_error', 'Name the approved Overseer application')
        layer = getattr(self.runtime, 'agentic_layer', None)
        if layer is None:
            raise DomainError('operation_unavailable', 'No agentic application store is installed')
        try:
            overseer = layer.overseer
            app = overseer.applications.get(application)
            delta = overseer.deltas.get(app['delta_id'])
            if not app['merge'] or not app['merge'].get('change_id'):
                raise DomainError('stale_revision', 'Expected a finalized managed publication')
            change_id = app['merge']['change_id']
            change = layer.changes.get(change_id)['change']
            instance_id = layer.instance_id
            checks = overseer.applications.publication_checks_passed(application, change_id)
        except AgenticError as error:
            raise DomainError('operation_unavailable', 'Cannot validate this application') from error
        plan, details = app['plan'], change['details']
        if (not app['agreement_ref'] or not plan or delta['decision'] != 'accepted'
                or delta['accepted_revision'] != app['accepted_revision']
                or app['merge']['merged_commit'] != revision or change['kind'] != 'overseer_publication'
                or details.get('application_id') != application or details.get('delta_id') != app['delta_id']
                or details.get('candidate_commit') != revision or change['change_id'] != change_id
                or not change['files'] or any(file['commit'] != revision for file in change['files'])
                or {file['path'] for file in change['files']} != {item.get('path') for item in plan['changes']}):
            raise DomainError('stale_revision', 'Expected a merged, approved application at the stated revision')
        if args['subject_kind'] == 'proposal':
            self._require_plugin_change(subject, [file['path'] for file in change['files']])
        # Two distinct executable cases of the owner-approved plan; their receipts are what `checks` verified.
        cases = {check['id']: (check['kind'], check.get('argv'), check.get('tool_ref'),
                               check['arguments'] if check['kind'] == 'tool' else None)
                 for check in plan.get('checks', ()) if check['phase'] == 'post_merge'
                 and check['kind'] in ('command', 'tool') and check['id'] in ('instruction_behavior', 'instruction_control')}
        behavioral = len(cases) == 2 and cases['instruction_behavior'] != cases['instruction_control']
        return {'proof': 'overseer_publication', 'application_id': application, 'revision': revision,
                'behavior_checks': sorted(cases) if behavioral else [],
                'instance_id': instance_id, 'change_id': change_id, 'agreement_hash': canonical_hash(app['agreement_ref']),
                'post_merge_checks': 'passed' if checks else 'unconfirmed',
                'delta_id': app['delta_id'], 'accepted_revision': app['accepted_revision'],
                'plan_revision': app['plan_revision'], 'plan_hash': canonical_hash(app['plan']), 'base': app['merge']['base'],
                'published_at': change.get('timestamp')}
