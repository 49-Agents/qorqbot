"""Paginated own work indexes, using canonical visibility without consuming inbox."""
from dataclasses import replace

from qorqut.signoffs.execution import shown_state
from qorqut_operations.contracts import DomainError, InvocationOptions, Principal, canonical_hash
from .inventory_cursors import inventory_cursors, is_handle


UNAVAILABLE_SCOPES = frozenset({'forbidden', 'policy_denied', 'not_found', 'scope_required', 'operation_unavailable', 'project_archived'})
TASK_FIELDS = ('id', 'title', 'status', 'revision', 'due', 'snoozed_until', 'snoozed', 'project_name')
SIGNOFF_FIELDS = ('id', 'title', 'state', 'decision_state', 'execution_state', 'status_revision',
                  'proposal_revision', 'updated_sequence', 'updated_at', 'actionable', 'superseded_by_id')
COORDINATOR_SIGNOFF_FIELDS = ('id', 'title', 'state', 'decision_state', 'execution_state', 'status_revision',
                              'proposal_revision', 'updated_sequence', 'created_at', 'updated_at', 'actionable', 'superseded_by_id')
INBOX_FIELDS = ('id', 'project_id', 'source_type', 'source_id', 'source_revision', 'event_type', 'summary', 'actor_id', 'actor_name', 'created_at')
INVENTORY_GUIDANCE = ('Own unfinished tasks include snoozed work; Signoffs include current requested outcomes, not a since-last-session claim. '
    'Inbox entries are pending change summaries, not full messages or approval evidence. Read sources before acting or acknowledging. '
    'Follow next_cursor with agent_context_get(inventory=true, inventory_after=...) before claiming the queues are loaded. '
    'Continuation handles are process-local and expire; if one is unavailable, restart the inventory from its first page.')


def compact(row, fields):
    value = {key: row[key] for key in fields if key in row}
    for key in ('title', 'summary'):
        if key in value and len(value[key]) > 200:
            value[key] = value[key][:200]
            value[key + '_shortened'] = True
    return value


def _task_item(row, project_id):
    item = {**compact(row, TASK_FIELDS), 'project_id': project_id}
    item['blocked'] = bool(row.get('unresolved_blockers'))
    return item


def _signoff_item(row, project_id, fields=SIGNOFF_FIELDS):
    item = {**compact(row, fields), 'state': shown_state(row), 'project_id': project_id}
    item['attention'] = compact(row.get('attention', {}), ('urgent', 'blocking', 'notify'))
    return item


class StartupInventory:
    def __init__(self, agent_context, ctx, identity, uow):
        self.agent_context, self.app, self.uow = agent_context, agent_context.app, uow
        self.identity = identity
        if ctx.principal_kind == 'agent' and ctx.principal_id == identity:
            # The authenticated caller is the inventory owner: refresh its own context (policy, scope, provenance)
            # in this transaction instead of resolving the same agent's configuration again.
            actor_ctx = ctx
        else:
            actor_ctx = agent_context.resolver.invocation_context(Principal(identity, 'agent'), project_id=ctx.project_id)
        self.ctx = self.app.current_context(actor_ctx, uow)
        self.scopes = [ctx.project_id]
        if ctx.project_id is None:
            self.scopes += sorted(self.ctx.allowed_project_ids)
        self.legacy_binding = canonical_hash({'agent': identity, 'scopes': self.scopes})

    def read(self, ctx, name, args):
        descriptor = self.app.registry.get(name)
        assert descriptor.effect_kind == 'read'
        args = self.app.registry.bind_arguments(name, args)
        self.app.authorize(ctx, descriptor, (), self.uow, namespace=self.app.namespace(ctx, descriptor, args))
        return descriptor.read(ctx, args, InvocationOptions(), self.uow)

    def position(self, after):
        """``(positions, scopes)``: a handle keeps the scope directory it started in, so the caller's current
        selection or page size never makes the next page mismatch."""
        if after is None:
            return {'tasks': [0, None], 'signoffs': [0, None], 'inbox': 0}, self.scopes
        if is_handle(after):
            return inventory_cursors.resolve(after, self.binding)
        try:
            import base64
            import json
            value = json.loads(base64.b64decode(after + '=' * (-len(after) % 4), altchars=b'-_', validate=True))
            assert value['binding'] == self.legacy_binding and set(value) == {'binding', 'positions'}
            positions = value['positions']
            assert set(positions) == {'tasks', 'signoffs', 'inbox'}
            for kind in ('tasks', 'signoffs'):
                item = positions[kind]
                assert isinstance(item, list) and len(item) == 2
                assert type(item[0]) is int and 0 <= item[0] <= len(self.scopes)
                assert item[1] is None or isinstance(item[1], str)
            assert positions['inbox'] is None or type(positions['inbox']) is int and positions['inbox'] >= 0
            return positions, self.scopes
        except (ValueError, TypeError, KeyError, AssertionError):
            raise DomainError('validation_error', 'Inventory cursor does not match this agent and current scope') from None

    def _scoped_ctx(self, project):
        # A handle's own directory is walked even when the caller selected a project: Global is stated
        # explicitly because selecting "no project" would keep the caller's current selection.
        scoped = (self.ctx.select_project(project) if project is not None
                  else replace(self.ctx, project_id=None, review_project_id=None))
        return self.app.current_context(scoped, self.uow)

    def _read_inbox(self, after, limit, unavailable):
        if after is None:
            return [], None
        try:
            # Pure visibility read: no session claim, watcher lease or acknowledgement.
            self.agent_context.authorize(self.ctx, 'inbox_list', self.uow)
            inbox = self.app.inbox
            data = inbox.pending(inbox.context(self.ctx, self.uow), self.uow, after=after, limit=limit)
            return [compact(row, INBOX_FIELDS) for row in data['items']], data['next_cursor']
        except DomainError as error:
            if error.code not in {'forbidden', 'policy_denied', 'operation_unavailable'}:
                raise
            unavailable.append({'queue': 'inbox', 'reason': error.code})
            return [], None

    def _finish_page(self, tasks, signoffs, inbox, unavailable, positions):
        complete = all(positions[k][0] == len(self.scopes) for k in ('tasks', 'signoffs')) and positions['inbox'] is None
        return {
            'agent_id': self.identity, 'tasks': tasks, 'signoffs': signoffs, 'inbox': inbox,
            'unavailable': unavailable, 'read_only': True, 'complete': complete,
            'next_cursor': None if complete else inventory_cursors.issue(self.binding, positions, self.scopes),
            'guidance': INVENTORY_GUIDANCE,
        }

    def page(self, after=None, *, limit=25):
        self.limit = limit
        self.binding = canonical_hash({'agent': self.identity})
        positions, self.scopes = self.position(after)
        result = {'tasks': [], 'signoffs': []}
        unavailable = []
        for kind in ('tasks', 'signoffs'):
            index, cursor = positions[kind]
            exclude = set(positions.get(kind + '_exclude') or ())
            while index < len(self.scopes) and len(result[kind]) < limit:
                project = self.scopes[index]
                try:
                    ctx = self._scoped_ctx(project)
                    args = {'limit': limit - len(result[kind])}
                    if project is None:
                        args['scope'] = 'global'
                    if cursor is not None:
                        args['cursor'] = cursor
                    if kind == 'tasks':
                        args.update(assignee_id=self.identity, include_closed=False, snooze_filter='all')
                    else:
                        args['proposer_principal_id'] = self.identity
                    data = self.read(ctx, kind + '_list', args)
                    rows = data['tasks' if kind == 'tasks' else 'items']
                    # Global Signoff reads can include accessible project reviews;
                    # only consume Global rows here; project pages follow separately.
                    rows = [row for row in rows if (kind != 'signoffs' or row.get('review_project_id') == project)
                            and row['id'] not in exclude]
                    for row in rows:
                        result[kind].append(_signoff_item(row, project) if kind == 'signoffs' else _task_item(row, project))
                    cursor = data.get('next_cursor')
                    if cursor is not None:
                        continue
                except DomainError as error:
                    if error.code not in UNAVAILABLE_SCOPES:
                        raise
                    unavailable.append({'queue': kind, 'project_id': project, 'reason': error.code})
                index, cursor = index + 1, None
            positions[kind] = [index, cursor]
            if index == len(self.scopes):
                positions.pop(kind + '_exclude', None)
        inbox, positions['inbox'] = self._read_inbox(positions['inbox'], limit, unavailable)
        return self._finish_page(result['tasks'], result['signoffs'], inbox, unavailable, positions)

    def coordinator_page(self, *, task_limit=40, signoff_limit=40, inbox_limit=5):
        """Ordubashy's startup inventory: newest open tasks across all scopes, oldest pending cards, and 5 inbox items."""
        self.binding = canonical_hash({'agent': self.identity})
        unavailable = []
        all_tasks = []
        for project in self.scopes:
            try:
                ctx = self._scoped_ctx(project)
                cursor = None
                while True:
                    args = {'limit': 200, 'assignee_id': self.identity, 'include_closed': False, 'snooze_filter': 'all'}
                    if project is None:
                        args['scope'] = 'global'
                    if cursor is not None:
                        args['cursor'] = cursor
                    data = self.read(ctx, 'tasks_list', args)
                    all_tasks.extend((project, row) for row in data['tasks'])
                    cursor = data.get('next_cursor')
                    if cursor is None:
                        break
            except DomainError as error:
                if error.code not in UNAVAILABLE_SCOPES:
                    raise
                unavailable.append({'queue': 'tasks', 'project_id': project, 'reason': error.code})
        all_tasks.sort(key=lambda pair: (pair[1].get('created_at', ''), pair[1]['id']), reverse=True)
        tasks_total = len(all_tasks)
        tasks = [_task_item(row, project) for project, row in all_tasks[:task_limit]]

        signoffs, signoffs_total, signoffs_rest_cursor = [], 0, None
        try:
            ctx = self._scoped_ctx(None)
            data = self.read(ctx, 'signoffs_list', {
                'scope': 'global', 'proposer_principal_id': self.identity,
                'states': ['pending'], 'limit': signoff_limit})
            first_rows = data['items']
            signoffs = [_signoff_item(row, row.get('review_project_id'), fields=COORDINATOR_SIGNOFF_FIELDS)
                        for row in first_rows[:signoff_limit]]
            signoffs_total = len(first_rows)
            cursor = signoffs_rest_cursor = data.get('next_cursor')
            while cursor is not None:
                more = self.read(ctx, 'signoffs_list', {
                    'scope': 'global', 'proposer_principal_id': self.identity,
                    'states': ['pending'], 'cursor': cursor, 'limit': 100})
                signoffs_total += len(more['items'])
                cursor = more.get('next_cursor')
        except DomainError as error:
            if error.code not in UNAVAILABLE_SCOPES:
                raise
            unavailable.append({'queue': 'signoffs', 'project_id': None, 'reason': error.code})

        inbox, inbox_next = self._read_inbox(0, inbox_limit, unavailable)
        tasks_more = tasks_total > len(tasks)
        signoffs_more = signoffs_total > len(signoffs)
        positions = {
            'tasks': [0, None] if tasks_more else [len(self.scopes), None],
            'signoffs': [0, None] if signoffs_more else [len(self.scopes), None],
            'inbox': inbox_next,
        }
        if tasks_more:
            positions['tasks_exclude'] = [item['id'] for item in tasks]
        if signoffs_more:
            positions['signoffs_exclude'] = [item['id'] for item in signoffs]
        page = self._finish_page(tasks, signoffs, inbox, unavailable, positions)
        meta = {'tasks_total': tasks_total, 'signoffs_total': signoffs_total,
                'signoffs_rest_cursor': signoffs_rest_cursor}
        return page, meta
