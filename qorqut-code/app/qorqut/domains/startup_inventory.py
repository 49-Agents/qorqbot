"""Paginated own work indexes, using canonical visibility without consuming inbox."""
from bisect import bisect_left
from dataclasses import replace
import json

from qorqut.composition import public_ids as host_public_ids
from qorqut.signoffs.execution import shown_state
from qorqut_operations.contracts import DomainError, InvocationOptions, Principal, canonical_hash
from .inventory_cursors import inventory_cursors, is_handle


UNAVAILABLE_SCOPES = frozenset({'forbidden', 'policy_denied', 'not_found', 'scope_required', 'operation_unavailable', 'project_archived'})
TASK_FIELDS = ('id', 'title', 'status', 'revision', 'due', 'snoozed_until', 'snoozed', 'project_name')
SIGNOFF_FIELDS = ('id', 'title', 'state', 'decision_state', 'execution_state', 'status_revision',
                  'proposal_revision', 'updated_sequence', 'updated_at', 'actionable', 'superseded_by_id')
INBOX_FIELDS = ('id', 'project_id', 'source_type', 'source_id', 'source_revision', 'event_type', 'summary', 'actor_id', 'actor_name', 'created_at')
INVENTORY_GUIDANCE = ('Own unfinished tasks include snoozed work; Signoffs include current requested outcomes, not a since-last-session claim. '
    'Inbox entries are pending change summaries, not full messages or approval evidence. Read sources before acting or acknowledging. '
    'Follow next_cursor with agent_context_get(inventory=true, inventory_after=...) before claiming the queues are loaded. '
    'Continuation handles are process-local and expire; if one is unavailable, restart the inventory from its first page.')
# The coordinator's opening lists its Tasks and cards as lines under these.
TASK_LIST_HEADING = ('Open Tasks you hold: {total}. One line each: id, status, flags, until (deferred, returns then) or returned '
                     '(deferral over), due, title. Current includes blocked work. Respect every deferral. Read a Task before '
                     'acting on it.')
CARD_LIST_HEADING = ('Your pending cards: {total}, oldest first. One line each: id, project, execution state, attention flags, '
                     'title. Read the live card with signoffs_get before acting on it.')
NOT_ALL_READ = ' Not all could be read; see "unavailable" above.'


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


def _signoff_item(row, project_id):
    item = {**compact(row, SIGNOFF_FIELDS), 'state': shown_state(row), 'project_id': project_id}
    item['attention'] = compact(row.get('attention', {}), ('urgent', 'blocking', 'notify'))
    return item


def _quoted(text):
    """``text`` in quotes on one line, so that a title or a name can never pass for a heading, a flag or a line of its own."""
    # JSON leaves these three line breaks as they are.
    return json.dumps(text, ensure_ascii=False).replace('\x85', '\\u0085').replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')


def _moment(value):
    return value.replace(':00.000000Z', 'Z')


def _project_labels(rows, public):
    """By project id, what a line calls it: its quoted name, followed by the id (the ``public`` one, where it has one) only where
    two listed projects share a name."""
    named = {}
    for row in rows:
        if row['project_id']:
            named.setdefault(row['project_name'], set()).add(row['project_id'])
    return {None: 'Global', **{project: _quoted(name) + (f' [{public.get(project, project)}]' if len(projects) > 1 else '')
                               for name, projects in named.items() for project in projects}}


def _task_line(row):
    words = [row['id'], row['status'], *['blocked'] * row['blocked'], *['clipped'] * ('title_shortened' in row)]
    if row.get('snoozed_until'):
        words += ['until' if row['snoozed'] else 'returned', _moment(row['snoozed_until'])]
    if row.get('due'):
        words += ['due', _moment(row['due'])]
    return ' '.join([*words, _quoted(row['title'])])


def _card_line(row, identity, project):
    return ' '.join([identity, project, row['execution_state'],
                     *(name for name in ('urgent', 'blocking', 'notify') if row['attention'].get(name)),
                     *['not actionable'] * (not row['actionable']), *['clipped'] * ('title_shortened' in row),
                     _quoted(row['title'])])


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

    def coordinator_page(self, *, inbox_limit=5):
        """Ordubashy's startup inventory: every open task across all scopes, newest first, every pending card it raised, oldest
        first, and 5 inbox items. Also the inbox position after those, for ``coordinator_listing``."""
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
        tasks = [_task_item(row, project) for project, row in all_tasks]

        signoffs = []
        try:
            signoffs = self._pending_cards(self._scoped_ctx(None))
        except DomainError as error:
            if error.code not in UNAVAILABLE_SCOPES:
                raise
            unavailable.append({'queue': 'signoffs', 'project_id': None, 'reason': error.code})

        inbox, inbox_next = self._read_inbox(0, inbox_limit, unavailable)
        positions = {'tasks': [len(self.scopes), None], 'signoffs': [len(self.scopes), None], 'inbox': inbox_next}
        return self._finish_page(tasks, signoffs, inbox, unavailable, positions), inbox_next

    def _pending_cards(self, ctx):
        """Every pending card the agent raised, in all scopes the list shows it: with the list's own permission check."""
        self.agent_context.authorize(ctx, 'signoffs_list', self.uow)
        names = {row['id']: row['name'] for row in self.uow.connection.execute('SELECT id,name FROM projects')}
        return [{**compact(row, ('id', 'title', 'execution_state', 'attention', 'actionable')),
                 'project_id': row['review_project_id'], 'project_name': names.get(row['review_project_id'], 'Global')}
                for row in self.app.signoffs.pending_index(ctx, self.identity, self.uow)]

    def coordinator_listing(self, page, inbox_next, fits):
        """The Tasks and cards of the coordinator's page as one short line each: ``(page, text)``, holding as many of them as
        ``fits(page, text)`` allows. Left out first are the deferred Tasks, the ones returning last before the others, then the
        oldest cards, then the oldest of the other Tasks. The text counts what is missing and names the call that reads it."""
        tasks, cards = page['tasks'], page['signoffs']
        # Cards and projects are stored under long ids; a line shows the public one, as the tools do. The page keeps the stored
        # ids, which is what leaving rows out and continuing compare.
        public = host_public_ids.names(self.uow, [('record', identity) for identity in (
            *(row['id'] for row in cards), *(row['project_id'] for row in (*tasks, *cards)))])
        labels = _project_labels([*tasks, *cards], public)
        grouped = sorted(tasks, key=lambda row: (row['snoozed'], row['project_name'], row['project_id'] or '',
                                                 row.get('snoozed_until') or ''))
        leave = [*sorted((row for row in reversed(tasks) if row['snoozed']), key=lambda row: row['snoozed_until'], reverse=True),
                 *cards, *(row for row in reversed(tasks) if not row['snoozed'])]
        unread = {entry['queue'] for entry in page['unavailable']}

        def listing(count, issue=False):
            """Without the first ``count`` of ``leave``. Only the listing that is used gets a continuation handle."""
            gone = {row['id'] for row in leave[:count]}
            kept = {kind: [row for row in page[kind] if row['id'] not in gone] for kind in ('tasks', 'signoffs')}
            result, cursor = {**page, **kept}, None
            if gone:
                positions = {'inbox': inbox_next}
                for kind, rows in kept.items():
                    if len(rows) == len(page[kind]):
                        positions[kind] = [len(self.scopes), None]
                    else:
                        positions[kind], positions[kind + '_exclude'] = [0, None], [row['id'] for row in rows]
                # Any handle has the length of this stand-in.
                cursor = inventory_cursors.issue(self.binding, positions, self.scopes) if issue else 'i' * 16
                result |= {'complete': False, 'next_cursor': cursor}

            lines = [TASK_LIST_HEADING.format(total=len(tasks)) + NOT_ALL_READ * ('tasks' in unread)]
            if len(kept['tasks']) < len(tasks):
                lines.append(f"Tasks: showing {len(kept['tasks'])} of {len(tasks)} open tasks you hold; read the rest with "
                             f'agent_context_get(inventory=true, inventory_after="{cursor}", inventory_limit=50).')
            group = None
            for row in grouped:
                if row['id'] not in gone:
                    if group != (row['snoozed'], row['project_id']):
                        group = row['snoozed'], row['project_id']
                        lines.append(f"{'Deferred' if row['snoozed'] else 'Current'} / {labels[row['project_id']]}")
                    lines.append(_task_line(row))
            lines += ['', CARD_LIST_HEADING.format(total=len(cards)) + NOT_ALL_READ * ('signoffs' in unread)]
            if len(kept['signoffs']) < len(cards):
                lines.append(f"Cards: showing {len(kept['signoffs'])} of {len(cards)} pending cards you raised, the oldest left "
                             f'out; read them with signoffs_list(scope="global", proposer_principal_id="{self.identity}", '
                             'states=["pending"], limit=50).')
            lines += [_card_line(row, public.get(row['id'], row['id']), labels[row['project_id']]) for row in kept['signoffs']]
            return result, '\n'.join(lines)

        count = 0
        if leave and not fits(*listing(0)):
            count = 1 + bisect_left(range(1, len(leave)), True, key=lambda count: fits(*listing(count)))
        return listing(count, issue=True)
