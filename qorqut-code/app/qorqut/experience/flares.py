from datetime import timedelta
import json

from qorqut_operations.application.plans import apply_records, schema
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.records import public_ids
from qorqut.trace import read, store
from qorqut.trace.tools import Trace

from .access import applier, declare, display_name, filer, reader
from .schema import FLARES, FLARE_ITEMS, FLARE_OBSERVATIONS, OBSERVATIONS, RUNS

# kind -> (table, title column, state column); a Signoff has no title column, its card's title is in the stored preview.
KINDS = {
    'signoff': ('signoffs', "json_extract(preview_json, '$.title')", 'state'), 'task': ('tasks', 'title', 'status'),
    'project': ('projects', 'name', 'archived_at'), 'action': ('action_logs', 'action_text', 'withdrawn'),
    'table': ('data_tables', 'title', 'archived'), 'reminder': ('reminders', 'text', "(SELECT s.status FROM schedules s WHERE s.id = reminders.id)"),
    'broadcast': ('schedules', 'name', 'status'), 'document': ('documents', 'path', 'availability'),
}
RAISED = 'Flare raised. Nothing else to do: carry on with your work.'
# The title of a service-raised flare for notes an agent's activity hook found written as plain files.
HOOK_NOTE = 'Notes written as plain files'
DESCRIPTIONS = {
    'flare_raise': ('Any agent. Mark a complaint, failure or misleading tool for the Learning Applier to investigate. '
                    'Tag the affected items. Relay the owner\'s preference to Ordubashy, who proposes it with preference_set for owner approval of the diff. '
                    'A flare does not activate policy or authorize actions.'),
    'flares_list': 'The Learning Applier, Ordubashy and the owner can list flares with their items and open total.',
    'flare_get': 'The Learning Applier, Ordubashy and the owner can read a flare, its items and the Trace around it.',
    'flare_close': ('The Learning Applier closes a flare with observations or a note. File observations first with '
                    'experience_observations_submit.'),
}


class Flares:
    def __init__(self, experience):
        self.experience, self.app, self.runtime = experience, experience.app, experience.runtime

    def register(self):
        identity = {'type': 'string', 'minLength': 1}
        cursor = {'type': 'string', 'pattern': '^[0-9]{1,9}$'}
        item = schema({'kind': {'enum': list(KINDS)}, 'id': identity}, ('kind', 'id'))

        def operation(name, properties, required=(), **options):
            declare(self.runtime.registry, name, schema({'scope': {'enum': ['global']}, **properties}, required),
                    description=DESCRIPTIONS[name], **options)

        shared = frozenset({'mcp', 'dashboard'})
        operation('flare_raise', {'items': {'type': 'array', 'items': item, 'maxItems': 10}},
                  prepare=self.raise_prepare, apply=self.raise_apply)
        operation('flares_list', {'state': {'enum': ['open', 'closed', 'all']}, 'agent': identity, 'cursor': cursor,
                                  'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200}}, read=self.list, exposure=shared)
        operation('flare_get', {'flare_id': identity, 'cursor': cursor}, ('flare_id',), read=self.get, exposure=shared)
        operation('flare_close', {'flare_id': identity, 'observations': {'type': 'array', 'items': identity, 'maxItems': 50},
                                  'note': {'type': 'string'}}, ('flare_id',),
                  prepare=self.close_prepare, apply=self.close_apply)

    @staticmethod
    def stored_id(uow, kind, identity):
        found = public_ids.resolve(uow.connection, identity)
        if found is not None and found[0] == ('task' if kind == 'task' else 'record'):
            return found[1]
        return identity

    @staticmethod
    def item(uow, kind, identity):
        table, title, state = KINDS[kind]
        row = uow.connection.execute(f'SELECT {title} AS title, {state} AS state FROM {table} WHERE id=?', (identity,)).fetchone()
        return dict(row) if row else None

    def view(self, uow, row):
        items = []
        for item in uow.connection.execute('SELECT kind,item_id FROM flare_items WHERE flare_id=? ORDER BY kind,item_id', (row['id'],)):
            found = self.item(uow, item['kind'], item['item_id'])
            items.append({'kind': item['kind'], 'id': item['item_id'], 'title': found['title'] if found else None})
        observations = [r['observation_id'] for r in uow.connection.execute(
            'SELECT observation_id FROM flare_observations WHERE flare_id=? ORDER BY observation_id', (row['id'],))]
        return {'id': row['id'], 'agent': {'id': row['agent_id'], 'name': display_name(uow, row['agent_id'])},
                'conversation_id': row['conversation_id'], 'raised_at': row['raised_at'], 'state': row['state'], 'items': items,
                'closed_at': row['closed_at'], 'closed_by': row['closed_by'], 'note': row['note'], 'observations': observations}

    @staticmethod
    def find(uow, identity):
        row = uow.repository(FLARES).get(identity)
        if row is None:
            raise DomainError('not_found', 'No flare has this id')
        return row

    def raise_prepare(self, ctx, args, options, uow, *, hook_note=None, conversation_id=None):
        ctx = filer(self.app, ctx, uow)
        if any(not item['id'].strip() for item in args.get('items', [])):
            raise DomainError('validation_error', 'An item id cannot be blank')
        builder = self.experience.builder(ctx, 'flare_raise', args, 'Raise a flare')
        identity = new_id()
        builder.record(FLARES, identity, None, {
            'id': identity, 'agent_id': ctx.principal_id,
            'conversation_id': conversation_id if hook_note is not None else ctx.inbox_session_id,
            'raised_at': builder.at, 'state': 'open', 'closed_at': None, 'closed_by': None,
            'run_id': None, 'note': hook_note}, label='Flare')
        return builder.build()

    def raise_for_hook(self, ctx, project, paths, conversation_id, uow):
        arguments = {'items': [{'kind': 'project', 'id': project['id']}]}
        plan = self.raise_prepare(ctx, arguments, {}, uow,
                                  hook_note=HOOK_NOTE + ': ' + ', '.join(paths), conversation_id=conversation_id)
        return self.raise_apply(ctx, plan, uow)['flare']

    def raise_apply(self, ctx, plan, uow):
        filer(self.app, ctx, uow)
        row = apply_records(ctx, plan, uow)[0]
        dropped, seen = [], set()
        for item in plain(plan.arguments).get('items', []):
            key = item['kind'], self.stored_id(uow, item['kind'], item['id'])
            if key in seen:
                continue
            seen.add(key)
            if not self.item(uow, *key):
                dropped.append({**item, 'reason': 'not found'})
            else:
                uow.repository(FLARE_ITEMS).insert({'flare_id': row['id'], 'kind': key[0], 'item_id': key[1]})
        return {'flare': self.view(uow, row), 'dropped': dropped, 'note': RAISED}

    def list(self, ctx, args, options, uow):
        reader(self.app, ctx, uow)
        state, limit, offset = args.get('state', 'open'), args.get('limit', 50), int(args.get('cursor') or 0)
        clauses, params = [], []
        if state != 'all':
            clauses.append('f.state=?')
            params.append(state)
        if args.get('agent'):
            clauses.append('(f.agent_id=? OR lower(p.display_name)=lower(?))')
            params += [args['agent']] * 2
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        order = 'ASC' if state == 'open' else 'DESC'
        rows = uow.connection.execute(f'SELECT f.* FROM flares f LEFT JOIN principals p ON p.id=f.agent_id{where} '
                                      f'ORDER BY f.raised_at {order},f.id {order} LIMIT ? OFFSET ?',
                                      (*params, limit + 1, offset)).fetchall()
        return {'flares': [self.view(uow, row) for row in rows[:limit]],
                'open_total': uow.connection.execute("SELECT count(*) FROM flares WHERE state='open'").fetchone()[0],
                'next_cursor': str(offset + limit) if len(rows) > limit else None}

    def close_prepare(self, ctx, args, options, uow):
        ctx = applier(self.app, ctx, uow)
        row = self.find(uow, args['flare_id'])
        self.check_close(uow, row, args)
        run = uow.connection.execute(f"SELECT id FROM {RUNS} WHERE agent_id=? AND kind='extraction' AND state='running' "
                                     'ORDER BY started_at DESC LIMIT 1', (ctx.principal_id,)).fetchone()
        builder = self.experience.builder(ctx, 'flare_close', args, 'Close a flare')
        note = args.get('note', '').strip() or None
        if (row['note'] or '').startswith(HOOK_NOTE + ': '):
            note = row['note'] + ('\n' + note if note else '')
        builder.record(FLARES, row['id'], row, {'state': 'closed', 'closed_at': builder.at, 'closed_by': ctx.principal_id,
                                                'run_id': run['id'] if run else None, 'note': note}, label='Flare')
        return builder.build()

    @staticmethod
    def check_close(uow, row, args):
        if row['state'] != 'open':
            raise DomainError('invalid_transition', 'This flare is already closed')
        if not args.get('observations') and not args.get('note', '').strip():
            raise DomainError('validation_error', 'Close the flare with an observation or a note')
        for identity in args.get('observations', []):
            if not uow.repository(OBSERVATIONS).get(identity):
                raise DomainError('validation_error', f'No observation has the id {identity}')

    def close_apply(self, ctx, plan, uow):
        applier(self.app, ctx, uow)
        args = plain(plan.arguments)
        self.check_close(uow, self.find(uow, args['flare_id']), args)
        row = apply_records(ctx, plan, uow)[0]
        for identity in dict.fromkeys(args.get('observations', [])):
            uow.repository(FLARE_OBSERVATIONS).insert({'flare_id': row['id'], 'observation_id': identity})
        return self.view(uow, row)

    def get(self, ctx, args, options, uow):
        """The first page holds the flare and each item's events; a continuation only more of the raiser's own events."""
        reader(self.app, ctx, uow)
        row = self.find(uow, args['flare_id'])
        first = 'cursor' not in args
        flare = self.view(uow, row)
        items = flare['items']
        result = flare if first else {'id': row['id']}
        if first:
            for item in items:
                found = self.item(uow, item['kind'], item['id'])
                item.update(state=found['state'] if found else None, found=found is not None, events=[])
        raised = read.parse_ts(row['raised_at'])
        start = raised - timedelta(hours=1)
        earliest_allowed, end = read.utc_ts(raised - timedelta(days=7)), read.utc_ts(raised + timedelta(minutes=2))
        trace = Trace(self.runtime)
        try:
            conn = store.open_trace(trace.root, readonly=True)
        except store.TraceUnavailable:
            conn = None
        if conn is None:
            if first:
                result['window_start'] = read.utc_ts(start)
            result.update(before=[], next_cursor=None)
            return result
        try:
            view = trace.context(uow).bound(conn)
            for item in items:
                ref = {'signoff': 'signoff_id', 'task': 'task_id', 'project': 'project_id'}.get(item['kind'])
                if ref:
                    predicate, params = f"json_extract(e.refs_json, '$.{ref}') = ?", [item['id']]
                else:
                    predicate = ('instr(e.refs_json, ?) > 0 AND EXISTS '
                                 '(SELECT 1 FROM json_each(e.refs_json) WHERE value = ?)')
                    params = [item['id'], item['id']]
                where = f'e.ts >= ? AND e.ts <= ? AND {predicate}'
                values = [earliest_allowed, end, *params]
                earliest = conn.execute(f'SELECT min(e.ts) FROM events e WHERE {where}', values).fetchone()[0]
                if earliest:
                    start = min(start, read.parse_ts(earliest))
                if first:
                    found = read.fetch(conn, f'SELECT {read.COLUMNS} FROM events e WHERE {where} '
                                       'ORDER BY e.ts DESC,e.id DESC LIMIT 51', values)
                    if not ref:
                        found = [event for event in found if item['id'] in map(str, event.refs.values())]
                    if len(found) > 50:
                        item['events_truncated'] = True
                    item['events'] = [f'{read.head_line(event, view)}  {event.summary}  [{event.id}]'
                                      for event in reversed(found[:50])]
            if first:
                while sum(len(json.dumps(item['events'], ensure_ascii=True)) for item in items) > 12000:
                    item = max(items, key=lambda value: len(value['events']))
                    item['events'].pop(0)
                    item['events_truncated'] = True
                result['window_start'] = read.utc_ts(start)
            result.update(before=[], next_cursor=None)
            self._fill_before(conn, view, row, result, read.utc_ts(start), end, int(args.get('cursor') or 0),
                              not first or not any(item['events'] for item in items))
            return result
        finally:
            conn.close()

    @staticmethod
    def _fill_before(conn, view, row, result, start, end, position, may_cut):
        """Add events from offset ``position`` while the answer stays under 29500 characters; a first event that alone does
        not fit is cut when ``may_cut`` (on the first page only if no item has events)."""
        while True:
            batch = read.fetch(conn, f'SELECT {read.COLUMNS} FROM events e '
                               'JOIN event_agents a ON a.event_id=e.id '
                               'WHERE a.agent_id=? AND e.ts>=? AND e.ts<=? '
                               'ORDER BY e.ts,e.id LIMIT 200 OFFSET ?',
                               [row['agent_id'], start, end, position])
            for event in batch:
                rendered = read.render_event(event, view, frozenset())
                result['before'].append(read.compose(rendered))
                if len(json.dumps(result, ensure_ascii=True)) >= 29500:
                    result['before'].pop()
                    if not result['before'] and may_cut:
                        room = 29000 - len(json.dumps(result, ensure_ascii=True))
                        result['before'].append(read.cut_row(rendered, None, room))
                        position += 1
                    result['next_cursor'] = str(position)
                    return
                position += 1
            if len(batch) < 200:
                return
