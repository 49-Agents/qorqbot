"""Private instruction intake and status derived from owner Signoffs and Overseer publications."""
import copy
import json
import logging
from dataclasses import replace
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID, apply_records, ref, schema
from qorqut_operations.contracts import DomainError, canonical_hash, plain, utc_now
from qorqut_agentic.errors import AgenticError
from qorqut.catalog.packages import native_skill_frontmatter
from qorqut.extension_package import package_id as extension_package_id
from qorqut.inbox.private_conversations import UNAVAILABLE
from qorqut.management.identity import installation_owner
from .access import at_global
from .schema import DIRECTIVES, PROPOSALS, RECEIPTS

LOG = logging.getLogger(__name__)
TEXT = {'type': 'string', 'minLength': 1, 'maxLength': 200}
NUMBER = {'type': 'integer', 'minimum': 0}
SUBJECT = {'subject_kind': {'enum': ['directive', 'proposal']}, 'subject_id': UUID}
CAPTURE = {'source_id': TEXT, 'clause_start': NUMBER, 'clause_end': NUMBER, 'scope_hint': TEXT}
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
    """A review decision is never evidence of publication."""
    state = proposal['state']
    if state != 'approved':
        return state
    receipt = latest(uow, 'proposal', proposal['id'])
    return receipt['state'] if receipt else 'awaiting_application'


def _delivered_skill(runtime, view, key):
    """The files of the skill a known skill key names in ``view``, as agents receive them. Raises when no agent would
    be handed that skill, judged by the checks of whoever hands it out."""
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


class Instructions:
    def __init__(self, experience):
        self.experience, self.runtime = experience, experience.runtime

    def register(self):
        def add(name, description, fields, required, *, read=None, prepare=None):
            self.runtime.registry.register(OperationDescriptor(
                name, schema({'scope': {'const': 'global'}, **fields}, tuple(required)), description=description,
                scope_kinds=frozenset({'global'}), global_capability='read_global_context', supports_signoff=False,
                resolve_namespace=lambda ctx, args: 'global', effect_kind='read' if read else 'records',
                read=read, prepare=prepare, apply=self.apply if prepare else None,
                replay_validator=self.replay_capture if prepare else None,
                exposure=frozenset({'mcp', 'dashboard'})))

        add('owner_directive_capture', 'Record a future preference for owner review. Use the original owner message ID '
            'from conversation_history_get or submission:<submission_id> for Signoff notes, feedback or comments. '
            'For grouped answers append :answer:<zero-based index> and select from that answer’s notes. Give zero-based character '
            'offsets (end exclusive). scope_hint describes '
            'applicability only. Never include personal values. This does not activate a rule.'
            ' Include proposed_rule for owner Signoff and replaces_id only for an explicit correction.',
            {**CAPTURE, 'proposed_rule': {'type': 'string', 'minLength': 1, 'maxLength': 1500, 'pattern': r'\S'},
             'replaces_id': UUID}, CAPTURE, prepare=self.capture)
        add('owner_directives_list', 'List private owner directive references, newest first. Read the original message '
            'before review. Follow next_offset even on an empty page. Pending preferences do not grant authority.',
            {'offset': NUMBER, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
             'pending_only': {'type': 'boolean'}}, (), read=self.list)
        add('instruction_progress_get', 'Read the current status and dates of a directive or proposal.',
            SUBJECT, SUBJECT, read=self.get)

    def caller(self, ctx, uow):
        ctx = at_global(self.experience.app, ctx, uow)
        self.runtime.owner_inputs.caller(ctx, uow)
        return ctx

    def replay_capture(self, ctx, args, replay, uow):
        ctx = self.caller(ctx, uow)
        identity, _ = self.capture_reference(ctx, args, uow)
        if identity != replay.data['directive_id'] or not uow.repository(DIRECTIVES).get(identity):
            raise DomainError('stale_revision', 'The original source changed')

    def canonical_source(self, ctx, identity, uow):
        """A Signoff note can also be a projection of an immutable submission."""
        if not identity.startswith('signoff-note:'):
            return identity, None
        # Check access to the note before revealing whether it represents a grouped answer.
        note = self._original(ctx, identity, uow)
        note_id = identity.partition(':')[2]
        rows = uow.connection.execute(
            """SELECT i.id, i.decision_json FROM signoff_notes n
               JOIN signoff_submissions i ON i.signoff_id=n.signoff_id
               WHERE n.id=? AND n.created_by=?""", (note_id, installation_owner(uow)))
        for row in rows:
            decision = json.loads(row['decision_json'])
            if decision.get('message_id') == note_id:
                return 'submission:' + row['id'], note
            # Grouped notes also contain generated prompts and choice labels. Their
            # offsets are not interchangeable with the original owner's answer.
            for answer in decision.get('answers') or ():
                if answer.get('message_id') == note_id:
                    raise DomainError('validation_error', 'Select the original answer notes using '
                                      'submission:<submission_id>:answer:<index>')
        return identity, note

    def _original(self, ctx, identity, uow):
        app = self.experience.app
        if not identity.startswith('submission:'):
            app.authorize(ctx, app.registry.get('conversation_history_get'), (), uow, namespace='global')
            return self.runtime.owner_inputs.get(ctx, {'id': identity}, None, uow)['item']
        # Use the same current visibility check as signoffs_get, including private briefs.
        submission_id, selector, index = identity.partition(':')[2].partition(':answer:')
        row = uow.connection.execute(
            """SELECT s.id, s.review_project_id FROM signoff_submissions i JOIN signoffs s ON i.signoff_id=s.id
               WHERE i.id=? AND i.principal_role='owner' AND i.principal_id=?""",
            (submission_id, installation_owner(uow))).fetchone()
        if not row:
            raise DomainError('not_found', 'Owner submission unavailable')
        project = row['review_project_id']
        selected = replace(ctx, project_id=project, review_project_id=project)
        descriptor = app.registry.get('signoffs_get')
        query = {'signoff_id': row['id'], 'submission_id': submission_id}
        app.authorize(selected, descriptor, (), uow, namespace='project:' + project if project else 'global', arguments=query)
        found = descriptor.read(selected, query, None, uow)['submission']
        payload = found['payload']
        if selector:
            answers = payload.get('answers') or []
            if not index.isascii() or not index.isdecimal() or str(int(index)) != index or int(index) >= len(answers):
                raise DomainError('validation_error', 'Unknown answer index')
            text = answers[int(index)].get('notes')
        else:
            field = {'comment': 'text', 'decision': 'feedback', 'response': 'notes'}[found['input_kind']]
            text = payload.get(field)
        return {'id': identity, 'at': found['created_at'], 'text': text, 'by': 'owner'}

    def source(self, ctx, args, uow, *, alias=None):
        item = alias if alias and alias['id'] == args['source_id'] else self._original(ctx, args['source_id'], uow)
        if alias is not None and (alias.get('text') != item.get('text') or alias.get('truncated') or alias.get('redacted')):
            raise DomainError('validation_error', 'Select the original submission text directly')
        if (item['by'] != 'owner' or item.get('redacted') or item.get('truncated') or not item.get('text')
                or item.get('via') == 'direct_message'):
            raise DomainError('validation_error', 'Use a complete, readable original owner message')
        start, end = args['clause_start'], args['clause_end']
        if not isinstance(item['text'], str) or not (start < end <= len(item['text'])) or not item['text'][start:end].strip():
            raise DomainError('validation_error', 'Select a nonempty clause within the source')
        return canonical_hash([item['id'], item['at'], item['text']])

    def capture_reference(self, ctx, args, uow):
        fields = {field: args[field] for field in CAPTURE}
        fields['source_id'], alias = self.canonical_source(ctx, args['source_id'], uow)
        digest = self.source(ctx, fields, uow, alias=alias)
        owner = installation_owner(uow)
        identity = key(owner, fields['source_id'], digest, fields['clause_start'], fields['clause_end'])
        return identity, {**fields, 'id': identity, 'owner_id': owner, 'recorded_by': ctx.principal_id, 'source_hash': digest}

    def capture(self, ctx, args, options, uow):
        ctx = self.caller(ctx, uow)
        identity, values = self.capture_reference(ctx, args, uow)
        previous = uow.repository(DIRECTIVES).get(identity)
        if not args['scope_hint'].strip():
            raise DomainError('validation_error', 'Describe the intended scope')
        if previous and previous['scope_hint'] != args['scope_hint']:
            raise DomainError('conflict', 'This clause already has a scope. Review it before replacing it.')
        if args.get('replaces_id'):
            self.get(ctx, {'subject_kind': 'directive', 'subject_id': args['replaces_id']}, None, uow)
            if not args.get('proposed_rule') or identity == args['replaces_id']:
                raise DomainError('validation_error', 'Identify the proposed replacement and the old rule separately')
        builder = self.experience.builder(ctx, 'owner_directive_capture', args, 'Capture owner instruction reference')
        if not previous:
            builder.record(DIRECTIVES, identity, None, {**values, 'recorded_at': builder.at})
        else:
            builder.expect(ref(DIRECTIVES, identity, None), previous)
        return builder.build()

    def list(self, ctx, args, options, uow):
        ctx = self.caller(ctx, uow)
        limit, offset = args.get('limit', 50), args.get('offset', 0)
        rows = uow.connection.execute(
            """SELECT d.*, COALESCE(r.state,'pending') AS state FROM owner_directives d
               LEFT JOIN instruction_receipts r ON r.id=(SELECT id FROM instruction_receipts
               WHERE subject_kind='directive' AND subject_id=d.id ORDER BY sequence DESC LIMIT 1)
               WHERE d.owner_id=? AND (?=0 OR r.id IS NULL OR r.state='pending') ORDER BY d.recorded_at DESC,d.id LIMIT ? OFFSET ?""",
            (installation_owner(uow), int(args.get('pending_only', False)), limit + 1, offset)).fetchall()
        # Page over stored references, never over the visible subset. Inaccessible
        # sources may leave an empty page with a continuation.
        visible = []
        for row in rows[:limit]:
            try:
                if self.source(ctx, row, uow) == row['source_hash']:
                    visible.append(dict(row))
            except DomainError as error:
                if error.code not in UNAVAILABLE and error.code not in ('permission_denied', 'scope_denied', 'access_denied'):
                    raise
        return {'directives': visible, 'next_offset': offset + limit if len(rows) > limit else None}

    def get(self, ctx, args, options, uow):
        ctx = self.caller(ctx, uow)
        kind, identity = args['subject_kind'], args['subject_id']
        directive = kind == 'directive'
        row = uow.repository(DIRECTIVES if directive else PROPOSALS).get(identity)
        if not row or (directive and row['owner_id'] != installation_owner(uow)):
            raise DomainError('not_found', 'Unknown instruction reference')
        if directive:
            if self.source(ctx, row, uow) != row['source_hash']:
                raise DomainError('stale_revision', 'Owner source changed')
            subject, state = row, 'pending'
        else:
            subject = {field: row[field] for field in FIELDS}
            subject['links'] = self.experience.links_of(uow, identity)
            state = row['state']
        dates = {}
        signoff_id = row.get('signoff_id')
        if not directive and state in ('approved', 'rejected'):
            dates[state + '_at'] = row['decided_at']
        digest = canonical_hash(subject)
        for seq, entry in enumerate(uow.connection.execute(
                "SELECT sequence,subject_hash,state,recorded_at,json_extract(evidence_json,'$.signoff_id') AS signoff_id FROM instruction_receipts "
                'WHERE subject_kind=? AND subject_id=? ORDER BY sequence', (kind, identity)), 1):
            if entry['sequence'] != seq or entry['subject_hash'] != digest:
                raise DomainError('stale_revision', 'The previously reviewed subject has changed')
            state = entry['state']
            dates[state + '_at'] = entry['recorded_at']
            signoff_id = entry['signoff_id'] or signoff_id
        return {'subject': subject, 'state': state, 'signoff_id': signoff_id, **dates}

    def _subject(self, uow, kind, identity):
        """Read only the immutable subject for the journal. Never expose it to the publisher."""
        owner = installation_owner(uow)
        if kind == 'directive':
            row = uow.repository(DIRECTIVES).get(identity)
            if row and row['owner_id'] == owner:
                return row
        elif kind == 'proposal':
            row = uow.repository(PROPOSALS).get(identity)
            if row and row['state'] == 'approved' and row['decided_by'] == owner and row['target_kind'] == 'plugin':
                return {**{k: row[k] for k in FIELDS}, 'links': self.experience.links_of(uow, identity)}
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

    def review(self, ctx, row, args, uow):
        """Open exactly one owner-only review of the proposed public wording, keeping the source private."""
        identity = row['id']
        rule = args['proposed_rule'].strip()
        previous = args.get('replaces_id')
        fingerprint = canonical_hash([rule, previous])
        review = latest(uow, 'directive', identity, state='pending')
        sequence = 1
        if review:
            saved = review['evidence_json']
            if saved['review_hash'] == fingerprint:
                return saved['signoff_id']
            current = uow.repository('signoffs', project_id=None).get(saved['signoff_id'])
            decision = current['decision_json'] or {}
            choices = decision.get('selected_choices') or []
            clarification = not choices or (choices == ['approve'] and decision.get('message_id'))
            if (current['state'] == 'pending' or not clarification
                    or latest(uow, 'directive', identity)['id'] != review['id']):
                raise DomainError('conflict', 'The clause already has a different review')
            sequence = review['sequence'] + 1
        explanation = f"Scope: {row['scope_hint']}\n\nProposed rule: {rule}"
        if previous:
            prior = latest(uow, 'directive', previous, state='pending')
            if not prior or latest(uow, 'directive', previous)['state'] not in ('published', 'verified'):
                raise DomainError('conflict', 'The previous rule is no longer active')
            original = uow.repository('signoffs', project_id=None).get(prior['evidence_json']['signoff_id'])
            explanation += '\n\nReplaces: ' + original['preview_json']['input']['explanation'].split('\n\nReplaces: ')[0]
        form = {'title': 'Review a standing instruction', 'explanation': explanation,
                'kind': 'request', 'selection_mode': 'single', 'response_policy': 'owner_only',
                'selection_required': True, 'notes_required': False, 'choices': [
                    {'id': 'approve', 'label': 'Approve', 'explanation': 'Approve without notes to queue for the Learning Applier. Notes request clarification. Publication needs a separate plan.'},
                    {'id': 'reject', 'label': 'Reject', 'explanation': 'Leave the installed rules unchanged.'}]}
        signoff_id = self.experience.owner_question(ctx, f'owner-directive:{identity}:{sequence}', form, uow)
        link = {'subject_kind': 'directive', 'subject_id': identity, 'subject_hash': canonical_hash(row)}
        self._append(uow, link, 'pending', ctx.principal_id, utc_now(),
                     {'signoff_id': signoff_id, 'review_hash': fingerprint, 'replaces_id': previous})
        return signoff_id

    def settle(self, uow):
        """Project committed owner decisions into the existing, dormant application queue."""
        owner = installation_owner(uow)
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
            """, (owner,)).fetchall()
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
        if choice == ('approve',):
            layer = getattr(self.runtime, 'agentic_layer', None)
            if not layer:
                return
            from .instruction_queue import enqueue
            evidence.update(enqueue(uow, layer, signoff, subject))
            state = 'approved'
        else:
            state = 'rejected'
        self._append(uow, link, state, decision['by'], decision['at'], evidence)

    @staticmethod
    def _approval(uow, application_id):
        found = uow.connection.execute(
            """SELECT id FROM instruction_receipts WHERE state='approved'
               AND json_extract(evidence_json, '$.application_id')=?""", (application_id,)).fetchone()
        return found and uow.repository(RECEIPTS).get(found['id'])

    def require_publishable(self, application):
        """Refuse before anything is recorded or merged a publication that could not take effect as approved."""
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
            for key, (_, applied) in output.items():
                if not applied:
                    skipped(statuses[key]['path'], statuses[key]['reason'])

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
        if any(approved[k] != evidence[k] for k in ('instance_id', 'delta_id', 'accepted_revision')):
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
                    last['evidence_json'].get(k) != value for k, value in evidence.items() if k != 'post_merge_checks'):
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
                or not change['files'] or any(f['commit'] != revision for f in change['files'])
                or {f['path'] for f in change['files']} != {c.get('path') for c in plan['changes']}):
            raise DomainError('stale_revision', 'Expected a merged, approved application at the stated revision')
        if args['subject_kind'] == 'proposal':
            self._require_plugin_change(subject, [f['path'] for f in change['files']])
        # Both checks must be distinct executable cases in the owner-approved plan.
        # publication_checks_passed already verifies all receipts for this commit and tree.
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

    def apply(self, ctx, plan, uow):
        # The engine prepares in a separate read transaction. Rebuild authority and
        # evidence inside the committing transaction, including the duplicate path.
        fresh = self.capture(ctx, plain(plan.arguments), None, uow)
        if plan.expected_targets != fresh.expected_targets or len(plan.changes) != len(fresh.changes):
            raise DomainError('stale_revision', 'Instruction reference or decision changed during preparation')
        if plan.changes:
            before, after = (plain(change.values) for change in (plan.changes[0], fresh.changes[0]))
            if canonical_hash({**before, 'recorded_at': after['recorded_at']}) != canonical_hash(after):
                raise DomainError('stale_revision', 'Instruction evidence changed during preparation')
            row = apply_records(ctx, plan, uow)[0]
        else:
            row = uow.repository(DIRECTIVES).get(fresh.expected_targets[0].resource.resource_id)
        result = {'directive_id': row['id'], 'created': bool(plan.changes)}
        if plan.arguments.get('proposed_rule'):
            result['signoff_id'] = self.review(self.caller(ctx, uow), row, plain(plan.arguments), uow)
        return result
