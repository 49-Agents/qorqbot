"""Typed owner input requests; answering never authorizes a prepared effect.

One kind asks for nothing: ``acknowledge`` puts a report or document in front of the owner and records that they read
it. Only the coordinator creates one, it never blocks a Task, it notifies once, and its response carries no text or
choice; the owner's comments go in the Signoff's private conversation.

Another asks the owner to do something in a page: ``browser_action`` names one open tab of an agent's browser (``tab``, the
reference the browser command ``tab-reference`` prints), so the request lands on the owner's attention queue with the tab
to open instead of a description of where to click. Only the coordinator files one, and the tab must be open when it does
(the ``tabs`` port; the engine cannot see a browser). The answer is fixed and is an ordinary single choice, ``done`` or
``not_done`` with an optional note, so it needs no answer path of its own and a Task linked by ``source`` waits on it
exactly as on a question.
"""

from qorqut_agentic.behavior.tool_help import text as instruction_text
from dataclasses import replace
import re
from datetime import datetime, timezone

from qorqut_operations.application.plans import UUID, PlanBuilder, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import ChangeSet, DomainError, canonical_hash, new_id, plain
from qorqut_operations.conversations import SUMMARY
from qorqut_operations.records.locate import ScopeReach, named_record_scope
from qorqut_operations.records.references import Ref, References, _bound
from qorqut_operations.storage.repositories import decode_row
from .lookup import LOCATED
from .prefix import SIGNOFF_ID, complete_signoff_id
from .ports import ABSENT
from .sources import BRIEF_SUBMIT, SOURCE
from .reports import REPORT_TASK
from . import questions
from .questions import TEXT, CHOICE

MANAGEMENT_UNAVAILABLE = "The management domain is not installed"
HISTORICAL_BRIEF_KEY_PREFIX = "brief:"
NOT_FOUND = "Proposal does not exist in this review scope"
ACKNOWLEDGE = "acknowledge"
# Over alias ``s``: a pending or decided read-and-acknowledge request. Only input requests carry ``$.input``.
ACKNOWLEDGE_SQL = "(s.category='input_request' AND json_extract(s.preview_json,'$.input.kind')='acknowledge')"
BROWSER_ACTION = "browser_action"
# A tab reference id: the agent's UUID, a colon and Chrome's 32-hex id of the tab. The host's ``native_chat.references.TAB``
# is the same pattern; it is spelled here because this package never imports the host.
TAB_REFERENCE = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:[0-9A-F]{32}$"
# The owner's whole answer to a browser action. The agent sends none of it; the server fills it in.
BROWSER_ACTION_ANSWERS = {"selection_mode": "single", "selection_required": True, "notes_required": False,
    "response_policy": "owner_only", "choices": [
        {"id": "done", "label": "Done", "explanation": "The owner did what the page needed."},
        {"id": "not_done", "label": "Could not do it", "explanation": "The owner could not do it; the note may say why."}]}
TABS_UNAVAILABLE = "Browser actions need the agents' browser, which this installation does not have"
# An external draft is read outside Qorqbot, where links into the app (Tasks, files, tables, Signoffs) open nothing.
APP_LINK = re.compile(r'open_task=|/files/view|/tables/view|/signoffs/')

ATTENTION = schema({"notify": {"type": "boolean"}, "urgent": {"type": "boolean"},
    "blocking": {"type": "boolean"}, "reason": {"type": "string", "maxLength": 2000},
    "deadline": {"type": ["string", "null"], "format": "date-time"}})
DRAFT_FIELD = schema({"id": {"type": "string", "pattern": "^[a-zA-Z][a-zA-Z0-9_-]{0,39}$"},
    "label": {**TEXT, "maxLength": 100}, "value": {"type": "string", "maxLength": 16000},
    "multiline": {"type": "boolean"}, "required": {"type": "boolean"}}, ("id", "label", "value"))
LEGACY_FORM = schema({"title": {**TEXT, "maxLength": 200}, "explanation": TEXT,
    "kind": {"enum": ["question", "request", "draft_review", ACKNOWLEDGE, BROWSER_ACTION]},
    "selection_mode": {"enum": ["none", "single", "multiple"]}, "tab": {"type": "string", "pattern": TAB_REFERENCE},
    "response_policy": {"enum": ["management_allowed", "owner_only"]},
    "choices": {"type": "array", "items": CHOICE, "maxItems": 26},
    "selection_required": {"type": "boolean"}, "notes_required": {"type": "boolean"},
    "draft_fields": {"type": "array", "minItems": 1, "maxItems": 12, "items": DRAFT_FIELD},
    "audience": {"enum": ["internal", "external"]}, "previous_review_id": UUID},
    ("title", "explanation", "kind", "selection_mode"))
FORM = {"oneOf": [LEGACY_FORM, questions.FORM]}
SCOPE = {"scope": {"enum": ["project", "global"]}}


def _historical_brief_arguments(row):
    """Recover only the original Task and key bound to this stored Signoff and proposer."""
    try:
        plan = ChangeSet.from_bytes(row['change_set'], expected_hash=row['payload_hash'])
        args = plan.arguments
        source = args['source']
        key = HISTORICAL_BRIEF_KEY_PREFIX + canonical_hash([source['id'], args['request_key']])
        if (plan.operation_name != BRIEF_SUBMIT or plan.principal_id != row['proposer_principal_id']
                or source.get('type') != 'task' or not isinstance(source['id'], str)
                or key != row['request_key']):
            return None
        return plain(args)
    except (DomainError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
        # A historical row can be readable even when its plan cannot establish request identity.
        return None


def acknowledges(form):
    """Whether an input form (``preview_json.input`` or a DTO's ``input``) is a read-and-acknowledge request."""
    return isinstance(form, dict) and form.get('kind') == ACKNOWLEDGE


def browser_action(form):
    """Whether an input form asks the owner to act in a browser tab."""
    return isinstance(form, dict) and form.get('kind') == BROWSER_ACTION


def normalize_attention(values, *, acknowledge=False):
    result = {"notify": acknowledge, "urgent": False, "blocking": False, "reason": "", "deadline": None, **values}
    if acknowledge and (result['urgent'] or result['blocking']):
        raise DomainError('validation_error', 'A read-and-acknowledge request is never urgent or blocking; ask a question when work waits on the owner')
    if (result['urgent'] or result['blocking']) and not result['reason'].strip():
        raise DomainError('validation_error', 'Urgent or blocking signoffs require a reason')
    if result['deadline']:
        result['deadline'] = datetime.fromisoformat(result['deadline'].replace('Z', '+00:00')).astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    return result


def validate_form(form):
    if 'schema_version' in form or 'questions' in form:
        return questions.validate_form(form)
    form = {"choices": [], "selection_required": False, "notes_required": False, "response_policy": "management_allowed", **form}
    choices, mode = form['choices'], form['selection_mode']
    if len({c['id'] for c in choices}) != len(choices):
        raise DomainError('validation_error', 'Choice IDs must be unique')
    if (mode == 'none' and (choices or form['selection_required'])) or (mode != 'none' and len(choices) < 2):
        raise DomainError('validation_error', 'Selection mode and choices disagree')
    if form['kind'] == ACKNOWLEDGE:
        if mode != 'none' or form['notes_required']:
            raise DomainError('validation_error', 'A read-and-acknowledge request takes no choices and no written answer')
        form['response_policy'] = 'owner_only'
    if browser_action(form):
        if not form.get('tab'):
            raise DomainError('validation_error', 'A browser action names its tab: put the reference tab-reference printed in tab')
        if mode != 'none' or form['notes_required']:
            raise DomainError('validation_error', 'A browser action takes no choices and no required note: send selection_mode none; '
                                                  'the owner answers Done or Could not do it')
        # The answer set is the server's: the stored form is always the same for the same request, so a repeat stays idempotent.
        form.update(BROWSER_ACTION_ANSWERS, choices=[dict(choice) for choice in BROWSER_ACTION_ANSWERS['choices']])
    elif 'tab' in form:
        raise DomainError('validation_error', 'tab belongs only to a browser_action request')
    if form['kind'] == 'draft_review':
        if not form.get('draft_fields'):
            raise DomainError('validation_error', 'Draft review requires editable fields')
        fields = form['draft_fields']
        if len({field['id'] for field in fields}) != len(fields):
            raise DomainError('validation_error', 'Draft field IDs must be unique')
        if sum(len(field['value']) for field in fields) > 32000:
            raise DomainError('validation_error', 'Draft content must contain at most 32000 characters')
        if any(not field.get('multiline', True) and any(c in field['value'] for c in '\r\n') for field in fields):
            raise DomainError('validation_error', 'Single-line draft fields cannot contain line breaks')
        linked = form.get('audience') == 'external' and next((f['label'] for f in fields if APP_LINK.search(f['value'])), None)
        if linked:
            raise DomainError('validation_error', f'{linked} links into Qorqbot, which an external reader cannot open: '
                                                  'say in plain words what the owner asked for')
        form['response_policy'] = 'owner_only'
    elif 'draft_fields' in form or 'previous_review_id' in form or 'audience' in form:
        raise DomainError('validation_error', 'Draft fields, audience and previous reviews require draft_review kind')
    return form


def validate_response(form, notes, selected):
    if 'schema_version' in form or 'questions' in form:
        raise DomainError('validation_error', 'This form requires all question answers in one submission')
    if not isinstance(notes, str) or len(notes) > 8000:
        raise DomainError('validation_error', 'Notes must contain at most 8000 characters')
    if not isinstance(selected, list) or any(not isinstance(x, str) for x in selected) or len(selected) != len(set(selected)):
        raise DomainError('validation_error', 'Selected choices must be unique IDs')
    # Acknowledging picks nothing; an optional comment is kept as the decision message, like any other answer's note.
    if acknowledges(form) and selected:
        raise DomainError('validation_error', 'Acknowledging takes no choices; write a comment in the notes instead')
    choices = {c['id'] for c in form['choices']}
    if set(selected) - choices or (form['selection_mode'] == 'single' and len(selected) > 1):
        raise DomainError('validation_error', 'Select only choices belonging to this question')
    # A written response is a valid answer even when the proposer requested a
    # choice. This lets the owner explain an answer that is not represented by
    # the predefined choices; consumers should use the notes as the answer.
    if form['selection_required'] and not selected and not notes.strip():
        raise DomainError('validation_error', 'Select an answer or provide a written answer before submitting')
    if form['notes_required'] and not notes.strip():
        raise DomainError('validation_error', 'A written answer is required')
    return notes, sorted(selected)


class InputRequests:
    def __init__(self, signoffs):
        self.service = signoffs

    def descriptors(self):
        common = dict(supports_signoff=False, scope_kinds=frozenset({'project', 'global'}),
            global_capability='read_global_context',
            resolve_namespace=lambda c,a: 'global' if a.get('scope') == 'global' else 'project:' + (c.project_id or ''))
        descriptors = []
        for name, properties, required, description in (
            ('signoffs_input_create', {'request_key': {"type": "string", "minLength": 1, "maxLength": 200},
                'form': FORM, 'attention': ATTENTION, 'report_task': REPORT_TASK,
                **({'source': SOURCE} if self.service.ports.sources is not ABSENT else {})}, ('request_key', 'form'),
                instruction_text('inputs-ask-the-owner-a-question-or-request-input')),
            ('signoffs_attention_set', {'signoff_id': SIGNOFF_ID, 'attention': ATTENTION},
                ('signoff_id', 'attention'), instruction_text('inputs-set-notification-urgency-blocking-for-your-pending-signoff')),
            ('signoffs_input_cancel', {'signoff_id': SIGNOFF_ID}, ('signoff_id',),
                instruction_text('inputs-withdraw-your-pending-input-request-while-retaining-its'))):
            # An operation that names one Signoff finds its review scope from the id when the caller selects none.
            located = (dict(locate_scope=self.service.lookup, description=description + ' ' + LOCATED)
                       if 'signoff_id' in properties else dict(description=description))
            if 'signoff_id' in properties:
                located['complete_references'] = complete_signoff_id(name)
                located['replay_validator'] = self.validate_update_replay
            # A source and a report's Task name their records by type and id; their projects are found from the ids.
            if name == 'signoffs_input_create':
                located['complete_references'] = References(Ref(('source',)), Ref(('report_task',), kind='task'))
                located['locate_scope'] = self.locate_source
                located['replay_validator'] = self.validate_input_replay
            scoped = common if name != 'signoffs_input_create' else {**common, 'resolve_namespace': self.request_namespace}
            descriptors.append(OperationDescriptor(name, schema({**SCOPE, **properties}, required), **scoped, **located,
                prepare=lambda c,a,o,u,n=name: self.prepare(n,c,a,o,u), apply=self.apply))
        # Delegated management answers need the management domain; without it the operation is not installed.
        if self.service.ports.management is ABSENT:
            return tuple(descriptors)
        descriptors.append(OperationDescriptor('signoffs_input_answer_delegated', schema({**SCOPE,
            'signoff_id': SIGNOFF_ID,
            'proposal_revision': {"type": "integer", "minimum": 1}, 'payload_hash': {"type": "string", "minLength": 1},
            'expected_status_revision': {"type": "integer", "minimum": 1},
            'summary': SUMMARY, 'notes': {"type": "string", "maxLength": 8000}, 'selected_choices': {"type": "array", "items": {"type": "string"}, "uniqueItems": True}},
            ('signoff_id','proposal_revision','payload_hash','expected_status_revision')),
            **common, description=instruction_text('inputs-answer-an-eligible-management-routed-input-request-as'),
            complete_references=complete_signoff_id('signoffs_input_answer_delegated'),
            prepare=self.prepare_delegated, apply=self.apply_delegated))
        return tuple(descriptors)

    @staticmethod
    def request_namespace(ctx, args):
        """A request that gives no project runs where its ``source`` is (``locate_source``) or in Global.

        A source record in a project selects it before this, so nothing here is left to refuse: a request without a
        project is the explicit Global one, and the global capability decides whether the caller may file it."""
        if args.get('scope') == 'global' or ctx.project_id is None:
            return 'global'
        return 'project:' + ctx.project_id

    def locate_source(self, ctx, args, uow):
        if not args.get('source'):
            # A report names the Task it reports on and nothing else waits on it (``locate_report_task``).
            return self.locate_report_task(ctx, args, uow)
        source = args['source']
        kind = source.get('type')
        identity = source.get('id')
        table = {'task': 'tasks', 'table': 'data_tables', 'project': 'projects', 'reference': 'focus_cards'}.get(kind)
        if not table or not isinstance(identity, str):
            return args, None
        row = uow.connection.execute(f'SELECT * FROM {table} WHERE id=?', (identity,)).fetchone()
        if row is None:
            return args, None
        project_id = identity if kind == 'project' else None if kind == 'reference' else row['project_id']
        bound, only = _bound(self.service.app, ctx, uow)
        if bound and project_id != only:
            return args, None
        project = uow.repository('projects').get(project_id) if project_id else None
        if project_id and (project_id not in ctx.allowed_project_ids or project is None or project['archived_at'] is not None):
            return args, None
        selected = replace(ctx, project_id=project_id, review_project_id=project_id)
        try:
            if kind == 'task':
                self.service.reports.check(selected, {'id': identity, 'project_id': project_id}, uow)
            else:
                operation = {'table': 'tables_get', 'project': 'project_record_get', 'reference': 'focus_get'}[kind]
                gate = None
                if kind == 'table':
                    from qorqut_operations.tables.operations import table_context
                    gate = lambda c, u: table_context(c, {'scope': 'global'}, u)
                if not ScopeReach(self.service.app, ctx, uow, operation, global_gate=gate).can_read(project_id):
                    return args, None
        except DomainError:
            return args, None
        project_name = (project['name'] or project['slug']) if project else 'Global'
        noun = {'task': 'Task', 'table': 'Table', 'project': 'Project', 'reference': 'Reference'}[kind]
        if source.get('project_id') != project_id:
            where = f'project {project_id} ({project_name})' if project_id else 'Global'
            raise DomainError('validation_error', f'{noun} {identity} is in {where}; select that project or none')
        return named_record_scope(ctx, args, project_id, noun, identity, project_name)

    def locate_report_task(self, ctx, args, uow):
        """A report's Task, found by the id it names: the report keeps whatever scope its caller posted it in, and the
        Task's own read decides whether the link may name it (``reports.check``)."""
        task = args.get('report_task')
        if not acknowledges(args.get('form')) or not isinstance(task, dict) or not isinstance(task.get('id'), str):
            # Not a report, or a reference the schema refuses: the operation's own checks answer it.
            return args, None
        found = self.service.reports.check(ctx, task, uow)
        return ({**args, 'report_task': found} if found != task else args), None

    def validate_update_replay(self, ctx, args, result, uow):
        # A receipt discloses the signoff. Recheck visibility without requiring a cancelled request to be pending.
        ctx = self.service._context(ctx, uow)
        self.service._row(ctx, args['signoff_id'], uow)

    def _require_historical_brief(self, ctx, identity, project, uow):
        if self.service.lookup.view(ctx, identity, project, uow) is None:
            raise DomainError('not_found', NOT_FOUND)

    def _check_historical_brief_task(self, ctx, row, uow):
        # Links can change, so use the immutable original Task and its current scope.
        if self.service.ports.sources is ABSENT:
            raise DomainError('not_found', NOT_FOUND)
        args = _historical_brief_arguments(row)
        if args is None:
            raise DomainError('not_found', NOT_FOUND)
        source = args['source']
        task = uow.connection.execute('SELECT project_id FROM tasks WHERE id=?', (source['id'],)).fetchone()
        if task is None:
            raise DomainError('not_found', NOT_FOUND)
        try:
            self.service.sources.check_source(ctx, {**source, 'project_id': task['project_id']}, uow)
        except DomainError as error:
            raise DomainError('not_found', NOT_FOUND) from error

    def reject_historical_brief_collision(self, ctx, key, pending, uow):
        # Select the first historical row before checking access: a later duplicate cannot reveal it.
        if not key.startswith(HISTORICAL_BRIEF_KEY_PREFIX) and (not pending or pending['operation_name'] != BRIEF_SUBMIT):
            return
        row = uow.connection.execute(
            'SELECT * FROM signoffs WHERE operation_name=? AND request_key=? ORDER BY created_at,id LIMIT 1',
            (BRIEF_SUBMIT, key)).fetchone()
        if row:
            self._require_historical_brief(ctx, row['id'], row['review_project_id'], uow)
            self._check_historical_brief_task(ctx, row, uow)
            raise DomainError('request_conflict', 'This request key belongs to an earlier Signoff.')

    def validate_input_replay(self, ctx, args, result, uow):
        # Older ordinary creates could save a receipt containing a pending historical brief.
        saved = result.data and result.data.get('signoff')
        if not saved:
            return
        row = uow.connection.execute('SELECT * FROM signoffs WHERE id=? AND operation_name=?',
                                     (saved['id'], BRIEF_SUBMIT)).fetchone()
        if not row and saved.get('operation_name') != BRIEF_SUBMIT:
            return
        if not row or row['review_project_id'] != ctx.project_id or row['request_key'] != args['request_key']:
            raise DomainError('not_found', NOT_FOUND)
        self._require_historical_brief(ctx, row['id'], row['review_project_id'], uow)
        self._check_historical_brief_task(ctx, row, uow)

    def prepare(self, name, ctx, args, options, uow):
        if args.get('scope') == 'global':
            ctx = replace(ctx, project_id=None, review_project_id=None)
        ctx = self.service._context(ctx, uow)
        scope = {'kind': 'project', 'project_id': ctx.project_id} if ctx.project_id else {'kind': 'global'}
        builder = PlanBuilder(ctx, name, args, 'Request owner input',
            namespace='project:' + ctx.project_id if ctx.project_id else 'global', affected_scope=scope)
        if name == 'signoffs_input_create':
            form = validate_form({'response_policy': 'owner_only', **args['form']} if 'source' in args else args['form'])
            acknowledge = acknowledges(form)
            if acknowledge:
                if not self.is_ordubashy(ctx, uow):
                    raise DomainError('forbidden', 'Only Ordubashy posts read-and-acknowledge requests; hand the document to Ordubashy')
                if 'source' in args:
                    raise DomainError('validation_error', 'A read-and-acknowledge request cannot be what a Task or record waits on')
                if 'report_task' in args:
                    self.service.reports.check(ctx, args['report_task'], uow)
            elif 'report_task' in args:
                raise DomainError('validation_error', 'report_task belongs only to a read-and-acknowledge report')
            if browser_action(form):
                if not self.is_ordubashy(ctx, uow):
                    raise DomainError('forbidden', 'Only Ordubashy asks the owner to act in a browser tab; give Ordubashy the tab '
                                                   'reference, the page and what the owner must do there')
                self.tab(ctx, form['tab'], uow)
            if 'source' in args:
                self.service.sources.check_source(ctx, args['source'], uow)
                if form['response_policy'] != 'owner_only':
                    raise DomainError('validation_error', 'Source-linked user input requires response_policy owner_only')
            if form.get('previous_review_id'):
                previous = self.service._row(ctx, form['previous_review_id'], uow)
                if (previous['proposer_principal_id'] != ctx.principal_id or previous['state'] != 'answered'
                        or previous['review_project_id'] != ctx.project_id
                        or previous['preview_json'].get('input', {}).get('kind') != 'draft_review'):
                    raise DomainError('validation_error', 'Previous review must be an answered draft review by the same proposer in this scope')
            attention = normalize_attention(args.get('attention', {}), acknowledge=acknowledge)
            row = decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE proposer_principal_id=? AND review_project_id IS ? AND request_key=? AND state='pending' AND superseded_by_id IS NULL",
                (ctx.principal_id, ctx.project_id, args['request_key'])).fetchone())
            self.reject_historical_brief_collision(ctx, args['request_key'], row, uow)
            replaced = None
            if row and row['preview_json'].get('input') != form:
                # A new report under the same key takes the place of the one the owner has not acknowledged yet.
                if not acknowledge or not acknowledges(row['preview_json'].get('input')):
                    raise DomainError('request_conflict', 'This request key already has a different pending question; withdraw it before replacing')
                replaced, row = row, None
            if row and acknowledge:
                link = self.service.reports.find(row['id'], uow)
                given = args.get('report_task')
                if link and (not given or (link['task_id'], link['task_project_id']) != (given['id'], given['project_id'])):
                    raise DomainError('request_conflict', 'This report already belongs to another Task; use a new request_key for a report on a different Task')
            identity = row['id'] if row else new_id()
            builder.record('signoffs', identity, row, {'form': form, 'request_key': args['request_key'],
                **({'attention': attention} if not row or 'attention' in args else {}),
                **({'replaces_id': replaced['id']} if replaced else {}),
                **({'report_task': args['report_task']} if acknowledge and 'report_task' in args else {})}, action='input_create')
            if replaced:
                builder.record('signoffs', replaced['id'], replaced, {'state': 'cancelled'}, action='input_replace')
        else:
            row = self.service._row(ctx, args['signoff_id'], uow)
            self.authorize_update(ctx, row, name, uow)
            if name == 'signoffs_input_cancel' and row['category'] != 'input_request':
                raise DomainError('invalid_transition', 'This operation only withdraws input requests')
            values = ({'attention': normalize_attention(args['attention'], acknowledge=acknowledges(row['preview_json'].get('input')))}
                      if name == 'signoffs_attention_set' else {})
            builder.record('signoffs', row['id'], row, values, action='attention_set' if values else 'input_cancel')
        return builder.build()

    def tab(self, ctx, tab_id, uow):
        """The tab a browser action names, as the browser lists it now: ``{"id", "title", "url"}``. A closed tab is refused
        when the request is filed, so the owner is never sent to a page that is already gone."""
        found = self.service.ports.require('tabs', TABS_UNAVAILABLE).check(self.service.app, ctx, tab_id, uow)
        return {'id': tab_id, 'title': found.get('title') or '', 'url': found.get('url') or ''}

    def is_ordubashy(self, ctx, uow):
        """Whether the caller is the active ecosystem coordinator (Ordubashy)."""
        if ctx.principal_kind != 'agent':
            return False
        profile = uow.repository('agent_profiles', project_id=None).get(ctx.principal_id)
        return bool(profile and profile['status'] == 'active' and profile['profile_json']['role']['id'] == 'ordubashy')

    def authorize_update(self, ctx, row, name, uow):
        if ctx.principal_kind == 'human':
            self.service._context(ctx, uow, owner=True)
        elif row['proposer_principal_id'] != ctx.principal_id:
            proposer = uow.repository('principals').get(row['proposer_principal_id'])
            # The coordinator stands in for the owner over every agent's request: it sets the alert and withdraws a
            # request whose proposer is gone or idle, so a stale one cannot keep a Task waiting or block its move.
            delegated = (self.is_ordubashy(ctx, uow) and proposer and proposer['kind'] == 'agent'
                and name in ('signoffs_attention_set', 'signoffs_input_cancel'))
            if not delegated:
                raise DomainError('forbidden', 'Only the proposer, the owner or the coordinator can update this input request')
        if row['state'] != 'pending' or row['superseded_by_id']:
            raise DomainError('invalid_transition', 'Only pending signoffs can be updated')

    def attention(self, identity, values, uow, *, actor_id=None):
        """Store a Signoff's alert. Switching its notification on, or making it urgent or blocking, is due at once; an urgent
        or blocking one then repeats, any other is delivered that one time."""
        now = self.service.clock()
        # Editing an unchanged alert does not reset its reminder timer or owner snooze.
        old = uow.connection.execute('SELECT * FROM signoff_attention WHERE signoff_id=?', (identity,)).fetchone()
        if old and all(old[key] == (int(value) if isinstance(value, bool) else value) for key,value in values.items()):
            return False
        repeats = values['urgent'] or values['blocking']
        repeated = old and (old['urgent'] or old['blocking'])
        if not values['notify']:
            next_at = None
        elif not old or not old['notify'] or (repeats and not repeated):
            next_at = now
        elif repeated and not repeats and (old['next_notify_at'] or '') > now >= (old['snoozed_until'] or ''):
            next_at = None    # already delivered: only the hourly reminder was still to come
        else:
            next_at = old['next_notify_at']
        uow.connection.execute('''INSERT INTO signoff_attention(signoff_id,notify,urgent,blocking,reason,deadline,next_notify_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(signoff_id) DO UPDATE SET notify=excluded.notify,
            urgent=excluded.urgent,blocking=excluded.blocking,reason=excluded.reason,deadline=excluded.deadline,
            next_notify_at=excluded.next_notify_at,revision=signoff_attention.revision+1,updated_at=excluded.updated_at''',
            (identity, int(values['notify']), int(values['urgent']), int(values['blocking']), values['reason'], values['deadline'], next_at, now))
        uow.connection.execute('UPDATE signoff_attention SET priority_updated_by=?,priority_updated_at=? WHERE signoff_id=?',
            (actor_id, now, identity))
        return True

    def apply(self, ctx, plan, uow):
        change = plan.changes[0]
        identity, values = change.resource.resource_id, plain(change.values)
        repo = uow.repository('signoffs', project_id=change.resource.project_id)
        row = repo.get(identity)
        if plan.operation_name == 'signoffs_input_create':
            self.reject_historical_brief_collision(ctx, values['request_key'], row, uow)
        if change.action in {'attention_set', 'input_cancel'}:
            scoped = replace(ctx, project_id=change.resource.project_id, review_project_id=change.resource.project_id)
            row = self.service._row(scoped, identity, uow)
            self.authorize_update(scoped, row, plan.operation_name, uow)
        existed = row is not None
        # The tab is checked again where the request is written: it may have closed since it was prepared.
        tab = (self.tab(ctx, values['form']['tab'], uow)
               if change.action == 'input_create' and browser_action(values['form']) else None)
        if change.action == 'input_create' and not row:
            form = values['form']
            replaces = values.get('replaces_id')
            if replaces:
                # Withdraw the unacknowledged one first; one already acknowledged in the meantime is left as it is.
                old = repo.get(replaces)
                if (old and old['state'] == 'pending' and not old['superseded_by_id']
                        and old['proposer_principal_id'] == ctx.principal_id and acknowledges(old['preview_json'].get('input'))):
                    self.service._update(old, {'state': 'cancelled'}, uow)
            row = repo.insert({'id': identity, 'category': 'input_request', 'request_key': values['request_key'],
                'review_scope_kind': 'project' if change.resource.project_id else 'global',
                'proposer_principal_id': ctx.principal_id, 'proposer_agent_id': ctx.agent_id,
                'initiated_by_principal_id': ctx.initiated_by_principal_id,
                'operation_name': plan.operation_name, 'operation_version': 1, 'proposal_revision': 1,
                'payload_hash': plan.payload_hash, 'change_set': plan.canonical,
                'preview_json': {'title': form['title'], 'explanation': form['explanation'], 'input': form,
                                 **({'replaces_id': replaces} if replaces else {})},
                'expected_targets_json': [], 'policy_binding_json': plain(plan.policy_binding),
                'affected_scope_json': plain(plan.affected_scope), 'state': 'pending',
                'updated_sequence': uow.next_sequence('signoffs'), 'created_at': self.service.clock()})
            if acknowledges(form) and values.get('report_task'):
                # The Task is found by the id it names again here: the report's scope never has to match the Task's.
                self.service.reports.link(ctx, identity, self.service.reports.check(ctx, values['report_task'], uow), uow)
        elif change.action == 'input_cancel':
            row = self.service._update(row, {'state': 'cancelled'}, uow)
        if 'attention' in values:
            changed = self.attention(identity, values['attention'], uow, actor_id=ctx.principal_id)
            if existed and changed:
                row = self.service._update(row, {}, uow)
        result = {'signoff': self.service._dto(row, uow, ctx=ctx)}
        if 'attention' in values:
            result['notification'] = self.service.notifications.announced(result['signoff'], uow)
        if tab:
            # The page as it is now, so the agent can check it is the one it told the owner about; the owner sees only its label.
            result['tab'] = tab
        if 'source' in plan.arguments:
            source = plain(plan.arguments['source'])
            self.service.sources.check_source(ctx, source, uow)
            self.service.sources.check_signoff(ctx, row, uow)
            result['link'] = self.service.sources.link(ctx, row['id'], source, uow)
        return result

    def _coordinator(self, uow):
        return self.service.ports.require('management', MANAGEMENT_UNAVAILABLE).coordinator(uow)

    def prepare_delegated(self, ctx, args, options, uow):
        if ctx.principal_kind != 'agent' or ctx.principal_id != self._coordinator(uow):
            raise DomainError('forbidden', 'Only the configured management coordinator can answer delegated input')
        return PlanBuilder(ctx, 'signoffs_input_answer_delegated', args, 'Answer management input',
            namespace=self.service.ports.references.task_namespace(ctx,args), affected_scope={'kind': 'project', 'project_id': ctx.project_id}
            if ctx.project_id else {'kind':'global'}).build()

    def apply_delegated(self, ctx, plan, uow):
        args = plain(plan.arguments)
        coordinator = self._coordinator(uow)
        if ctx.principal_id != coordinator:
            raise DomainError('forbidden', 'Only the configured management coordinator can answer delegated input')
        self.service.app.authorize(ctx, self.service.app.registry.get('signoffs_get'), (), uow,
            namespace=plan.target_namespace)
        row = self.service._row(ctx,args['signoff_id'],uow)
        if row['category'] != 'input_request':
            raise DomainError('forbidden','Only input questions can be answered through management')
        route = self.service.ports.management.routing_for(uow, row['id'])
        if (not route or route['coordinator_id'] != coordinator or route['attention_destination']!='management'
                or not route['management_allowed'] or row['preview_json']['input'].get('response_policy','owner_only') != 'management_allowed'
                or row['preview_json']['input'].get('kind') != 'question'):
            raise DomainError('forbidden', 'This input request is not delegated to management')
        if ctx.project_id is not None and row['review_project_id'] != ctx.project_id:
            raise DomainError('forbidden', 'Input request is outside the coordinator scope')
        notes, selected = validate_response(row['preview_json']['input'], args.get('notes', ''), args.get('selected_choices') or [])
        # The application dispatcher owns idempotency, including exact MCP
        # retries. Do not introduce a second domain key that transports strip.
        if row['state'] != 'pending' or row['superseded_by_id']:
            raise DomainError('invalid_transition', 'Only pending, non-superseded input requests may be delegated')
        if not self.service._binding_matches(row, args['proposal_revision'], args['payload_hash']) or row['status_revision'] != args['expected_status_revision']:
            raise self.service._stale(ctx, row, uow, 'Input request binding changed; read its current outcome')
        message_id = self.service.notes.decision_message(ctx,row,notes,uow,summary=args.get('summary'))
        row = self.service._update(row, {'state': 'answered', 'decision_json': {'kind': 'respond', 'by': ctx.principal_id, 'at': self.service.clock(), 'message_id': message_id, 'selected_choices': selected}}, uow)
        return self.service._decision_result(ctx, row, uow)
