from dataclasses import replace
from datetime import datetime, timezone
import json
from urllib.parse import urlsplit

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema, timestamp
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain
from qorqut_operations.conversations import SUMMARY, author, normalize_summary, participants
from qorqut_operations.records.references import KINDS, Ref, References
from qorqut_operations.signoffs.lookup import reference_kind
from qorqut_operations.signoffs.notes import note_required
from qorqut_operations.team_channel import channel_required, reject_owner_team_write

from qorqut.read_admission import may_read

from .presentation import action_parts
from .private_conversations import EMPTY_STATE, MAX_SEQUENCE, private_index, private_state, source_key

ID = {'type': 'string', 'minLength': 1, 'maxLength': 200}
TEXT = {'type': 'string', 'maxLength': 2000}
SOURCE = schema({'type': {'enum': ['task', 'signoff', 'project', 'table']}, 'id': ID,
                 'project_id': {'type': ['string', 'null']}}, ('type', 'id'))
TARGET = schema({'type': {'type': 'string'}, 'id': ID, 'project_id': {'type': ['string', 'null']},
                 'url': {'type': 'string', 'maxLength': 4000}}, ('type',))
REFERENCE = schema({'key': ID, 'title': TEXT, 'target': TARGET}, ('key', 'title', 'target'))
FIELDS = {
    'display_name': {'type': 'string', 'maxLength': 200,
                     'description': instruction_text('attention-focus-only-name-written-by-the-curator-use')},
    'reason': TEXT,
    'requested_response': {**TEXT, 'description': instruction_text('attention-action-for-the-founder-owner-one-short-direct')},
    'blocker': {'type': 'boolean',
                'description': instruction_text('attention-true-when-this-item-currently-blocks-further-work')},
    'urgent': {'type': 'boolean', 'description': instruction_text('attention-true-when-this-needs-prompt-attention-due-to')},
    'references': {'type': 'array', 'maxItems': 10, 'items': SOURCE},
    'deferred_until': {'type': ['string', 'null'], 'format': 'date-time'}}
# What counts as an owner edit, in a fixed order; revision, timestamps and position are bookkeeping.
EDIT_FIELDS = ('display_name', 'reason', 'requested_response', 'blocker', 'urgent', 'references', 'deferred_until',
               'title', 'target')
ARCHIVE = 'UPDATE focus_cards SET archived=1,revision=revision+1,updated_at=? WHERE id=?'


def decode(row):
    if row is None:
        return None
    row = dict(row)
    for key in ('source', 'reference', 'context', 'references'):
        row[key] = json.loads(row.pop(key + '_json') or 'null')
    return row


def instant(value):
    if not value:
        return None
    when = datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)
    return when.isoformat(timespec='microseconds').replace('+00:00', 'Z')


def presentation(row):
    try:
        deferred = instant(row['deferred_until'])
    except ValueError:
        deferred = row['deferred_until']
    reference = row['reference'] or {}
    return {'display_name': row['display_name'] or '', 'reason': row['reason'] or '',
            'requested_response': row['requested_response'] or '', 'blocker': bool(row['blocker']),
            'urgent': bool(row['urgent']), 'references': row['references'] or [], 'deferred_until': deferred,
            'title': reference.get('title'), 'target': reference.get('target')}


def _scope_args(project_id):
    return {'scope': 'global'} if project_id is None else {}


def _namespace(project_id):
    return 'project:' + project_id if project_id else 'global'


def _installation(uow):
    return uow.repository('installation').get('service')


def _is_project(source):
    return (source or {}).get('type') == 'project'


class AttentionBoard:
    def __init__(self, legacy):
        self.legacy, self.app = legacy, legacy.app

    def register(self):
        from qorqut.domains.tasks import NOTE_REFS
        common = dict(supports_signoff=False, scope_kinds=frozenset({'global'}), exposure=frozenset({'dashboard'}),
                      global_capability='read_global_context', resolve_namespace=lambda c, a: 'global')
        # A record is named by type and id, its project found from the id; a URL or desktop target never gets one.
        kinds = {**KINDS, 'signoff': reference_kind(self.legacy.signoffs)}
        refs = References(Ref(('source',)), Ref(('context',)), Ref(('references', '*')),
                          Ref(('changes', 'references', '*')), Ref(('reference', 'target'), absent='keep'),
                          Ref(('changes', 'target'), absent='keep'), kinds=kinds)
        self.app.registry.register(OperationDescriptor('focus_get', schema({
            'scope': {'const': 'global'}, 'item_id': ID, 'include_archived': {'type': 'boolean'},
            'include_deferred': {'type': 'boolean'}, 'conversation': {'type': 'boolean'},
            'before': {'type': 'integer', 'minimum': 1}, 'cursor': {'type': 'string', 'maxLength': 4096},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}, 'offset': {'type': 'integer', 'minimum': 0}}),
            **common, effect_kind='read', read=lambda c, a, o, u: self.read(c, a, u)))
        card = {'item_id': ID, 'expected_card_revision': {'type': 'integer', 'minimum': 1}}
        card_required = ('item_id', 'expected_card_revision')
        operations = {
            'focus_present': ({**FIELDS, 'source': SOURCE, 'reference': REFERENCE, 'context': SOURCE}, ()),
            'focus_edit': ({**card, 'changes': schema({**FIELDS, 'title': TEXT, 'target': TARGET})},
                           (*card_required, 'changes')),
            'focus_move': ({**card, 'position': {'enum': ['top', 'bottom']}, 'before_id': ID, 'after_id': ID}, card_required),
            'focus_set_archived': ({**card, 'archived': {'type': 'boolean'}}, (*card_required, 'archived')),
            'focus_reply': ({'item_id': ID, 'refs': NOTE_REFS, 'summary': SUMMARY,
                             'text': {'type': 'string', 'minLength': 1, 'maxLength': 20000},
                             'expected_source_revision': {'type': 'integer', 'minimum': 1}}, ('item_id', 'text')),
        }
        for name, (fields, required) in operations.items():
            self.app.registry.register(OperationDescriptor(
                name, schema({'scope': {'const': 'global'}, **fields}, required), **common,
                complete_references=refs if name in {'focus_present', 'focus_edit'} else None,
                description=instruction_text('attention-curate-persistent-focus-presentation-source-permissions-and-conversations'),
                prepare=lambda c, a, o, u, op=name: self.prepare(op, c, a, o, u), apply=self.apply))
        self.app.attention = self
        return self

    def context(self, ctx, uow):
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        installation = _installation(uow)
        if ctx.principal_kind == 'human' and installation and ctx.principal_id == installation['owner_principal_id']:
            return ctx
        from qorqut.agents.global_peers import global_peer
        if ctx.principal_kind != 'agent' or not global_peer(uow, ctx.principal_id):
            raise DomainError('forbidden', 'Focus curation requires a granted global peer or installation owner')
        return ctx

    def participants(self, ctx, uow):
        installation = _installation(uow)
        for identity in [installation['owner_principal_id'], installation['management_coordinator_id']]:
            if identity and identity != ctx.principal_id:
                yield self.app.policy.context_for(identity, project_id=None, review_project_id=None, uow=uow)

    @staticmethod
    def public(source):
        if isinstance(source, dict) and source.get('type') == 'project':
            from qorqut.domains.projects.access import validate_public_reference
            return validate_public_reference(source)
        return source

    def resolve(self, ctx, source, uow):
        result = self.legacy.resolve(ctx, self.public(source), uow)
        for peer in self.participants(ctx, uow):
            self.legacy.resolve(peer, source, uow)
        return result

    @staticmethod
    def named(target):
        if isinstance(target, dict) and target.get('type') not in {'desktop', 'url'} and 'project_id' not in target:
            return {**target, 'project_id': None}
        return target

    def _desktop_url(self):
        from .focus import valid_desktop_url
        return valid_desktop_url(self.legacy.desktop_url())

    def target(self, ctx, target, uow):
        target = self.public(self.named(target))
        if target['type'] == 'desktop':
            url = self._desktop_url()
            if not url:
                raise DomainError('configuration_required', 'DESKTOP_CONTROL_URL is not configured')
            return {'type': 'url', 'url': url}
        if target['type'] == 'url':
            parsed = urlsplit(target.get('url', ''))
            if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
                raise DomainError('validation_error', 'Reference URLs must be HTTP(S) without embedded credentials')
            return target
        if target['type'] not in self.legacy.items.kinds or 'id' not in target:
            raise DomainError('validation_error', 'Choose a typed existing target with an id, or a URL/desktop target')
        return self.resolve(ctx, target, uow)

    def row(self, identity, uow):
        row = decode(uow.connection.execute('SELECT * FROM focus_cards WHERE id=?', (identity,)).fetchone())
        if not row:
            raise DomainError('not_found', 'Focus card does not exist')
        return row

    def binding(self, row):
        return row['source'] or row['context'] or {'type': 'reference', 'id': row['id'], 'project_id': None}

    def _select(self, ctx, project_id, uow):
        return self.app.current_context(replace(ctx, project_id=project_id, review_project_id=project_id), uow)

    def _operation(self, name, project_id):
        descriptor = self.app.registry.get(name)
        return descriptor if project_id is None else replace(descriptor, global_capability=None)

    def _read(self, ctx, descriptor, args, project_id, uow):
        self.app.authorize(ctx, descriptor, (), uow, namespace=_namespace(project_id))
        return descriptor.read(ctx, args, InvocationOptions(), uow)

    def _note_count(self, binding, uow):
        kind, values = binding['type'], [binding['id']]
        if kind in ('task', 'table'):
            query = f"thread_messages WHERE item_id=? AND item_type='{kind}' AND kind='comment' AND project_id IS ?"
            values.append(binding['project_id'])
        else:
            query = {'signoff': 'signoff_notes WHERE signoff_id=?', 'reference': 'focus_notes WHERE card_id=?'}[kind]
        return uow.connection.execute('SELECT count(*) FROM ' + query, values).fetchone()[0]

    def projection(self, ctx, row, uow, private=None):
        """The card as ``ctx`` sees it, or an ``unavailable`` stub. ``private``: a prefetched ``private_index``."""
        value = {key: item for key, item in row.items() if key not in {'source_key', 'recommendation'}}
        value.update(blocker=bool(row['blocker']), urgent=bool(row['urgent']), task=None)
        value['requested_response_parts'] = action_parts(row['requested_response'])
        binding = value['conversation'] = self.binding(row)
        try:
            source = self.resolve(ctx, row['source'], uow) if row['source'] else None
            context = self.resolve(ctx, row['context'], uow) if row['context'] else None
            value.update(label=source['label'] if source else row['reference']['title'],
                         state=source.get('state') if source else None, resolved_source=source,
                         source_revision=(source or context or {}).get('revision'),
                         context_project_slug=(context or {}).get('project_slug'),
                         context_label=(context or {}).get('label'))
            if source and row['source']['type'] == 'task':
                identity, project_id = row['source']['id'], row['source']['project_id']
                value['task'] = self._read(self._select(ctx, project_id, uow), self._operation('tasks_get', project_id),
                                           {'task_id': identity, **_scope_args(project_id)}, project_id, uow)['task']
                # The Task's status line wins over the card's own text.
                if value['task'].get('status_line'):
                    value['reason'] = value['task']['status_line']
            if row['reference']:
                value['opening_target'] = self.target(ctx, row['reference']['target'], uow)
            references = value['references'] = []
            for ref in row['references']:
                try:
                    references.append(self.resolve(ctx, ref, uow))
                except DomainError:
                    references.append({'unavailable': True})
            if binding['type'] == 'project':
                value['note_count'] = 0  # its conversation is the private channel only
            elif binding['type'] != 'table' or self.discussion_readable(ctx, binding, uow):
                # A denied Table discussion is not disclosed by a count.
                value['note_count'] = self._note_count(binding, uow)
            if binding['type'] == 'signoff':
                signoff = uow.connection.execute('SELECT id,operation_name FROM signoffs WHERE id=?', (binding['id'],)).fetchone()
                value['rejection_requires_message'] = note_required(self.app, uow, signoff) if signoff else True
            value.update(private_state(ctx, binding, uow) if private is None else private.get(
                source_key(binding['type'], binding.get('project_id'), binding['id']), EMPTY_STATE))
        except DomainError:
            return {'id': row['id'], 'revision': row['revision'], 'archived': row['archived'], 'unavailable': True,
                    'task': None}
        return value

    def read(self, ctx, args, uow):
        ctx = self.context(ctx, uow)
        revision = uow.connection.execute("SELECT value FROM change_sequences WHERE name='focus_board'").fetchone()[0]
        if args.get('item_id'):
            row = self.row(args['item_id'], uow)
            value = self.projection(ctx, row, uow)
            if not value.get('unavailable'):
                proposals = value['action_signoffs'] = []
                for source in ([row['source']] if row['source'] else []) + row['references']:
                    if source['type'] != 'signoff':
                        continue
                    try:
                        self.resolve(ctx, source, uow)
                        selected = replace(ctx, project_id=source['project_id'], review_project_id=source['project_id'])
                        proposal = self.legacy.signoffs._row(selected, source['id'], uow)
                        proposals.append(self.legacy.signoffs._dto(proposal, uow, ctx=ctx))
                    except DomainError:
                        proposals.append({'unavailable': True})
                if args.get('conversation'):
                    value['thread'] = self.thread(ctx, row, args, uow)
            return {'item': value, 'revision': revision}
        clauses, values = [], []
        if not args.get('include_archived'):
            clauses.append('archived=0')
        if not args.get('include_deferred'):
            clauses.append('(deferred_until IS NULL OR deferred_until<=?)')
            values.append(timestamp(self.legacy.inbox.clock))
        limit, offset = args.get('limit', 30), args.get('offset', 0)
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        rows = uow.connection.execute('SELECT * FROM focus_cards' + where + ' ORDER BY position,id LIMIT ? OFFSET ?',
                                      [*values, limit + 1, offset]).fetchall()
        holder = _installation(uow)['management_coordinator_id']
        focus = uow.repository('agent_focus').get(holder) if holder else None
        listed = [decode(row) for row in rows[:limit]]
        private = private_index(ctx, [self.binding(row) for row in listed], uow)
        return {'items': [self.projection(ctx, row, uow, private) for row in listed], 'revision': revision,
                'next_offset': offset + limit if len(rows) > limit else None, 'status': focus['status'] if focus else '',
                'browser': focus['browser_json'] if focus else None, 'desktop_control_url': self._desktop_url()}

    def thread(self, ctx, row, args, uow):
        binding = self.binding(row)
        kind, identity, project_id = binding['type'], binding['id'], binding['project_id']
        if kind != 'reference':
            self.resolve(ctx, binding, uow)
        selected = self._select(ctx, project_id, uow)
        if kind in ('task', 'table', 'signoff'):
            signoff = kind == 'signoff'
            operation = 'signoffs_notes_list' if signoff else kind + 's_thread_get'
            paging = ('before', 'limit') if signoff else ('cursor', 'limit')
            return self.call_read(selected, operation, {
                kind + '_id': identity, **({} if signoff else _scope_args(project_id)),
                **{key: args[key] for key in paging if key in args}}, uow)
        limit = min(args.get('limit', 20), 100)
        notes = [dict(note) for note in uow.connection.execute(
            'SELECT * FROM focus_notes WHERE card_id=? AND sequence<? ORDER BY sequence DESC LIMIT ?',
            (row['id'], args.get('before', MAX_SEQUENCE), limit + 1))]
        more = len(notes) > limit
        notes = notes[:limit]
        for note in notes:
            self.author(note, uow)
            note['refs'] = self.legacy.signoffs.notes.references(ctx, json.loads(note.pop('refs_json')), uow, strict=False)
        installation = _installation(uow)
        people = {installation['owner_principal_id'], installation['management_coordinator_id'],
                  *(note['created_by'] for note in notes)}
        return {'participants': participants(uow, people), 'notes': notes[::-1],
                'next_before': notes[-1]['sequence'] if more else None}

    @staticmethod
    def author(note, uow):
        author(note, uow)

    def discussion_readable(self, ctx, binding, uow):
        project_id = binding['project_id']
        return may_read(self.app, self._select(ctx, project_id, uow), 'tables_thread_get',
                        {'table_id': binding['id'], **_scope_args(project_id)}, uow)

    def call_read(self, ctx, op, args, uow):
        return self._read(ctx, self.app.registry.get(op), args, ctx.project_id, uow)

    def validate(self, op, ctx, args, uow):
        ctx = self.context(ctx, uow)
        row = self.row(args['item_id'], uow) if args.get('item_id') else None
        if op == 'focus_set_archived':  # repeating the current state is not stale
            checked = bool(row['archived']) != args['archived']
        else:
            checked = row and op != 'focus_reply'
        if checked and row['revision'] != args['expected_card_revision']:
            raise DomainError('revision_conflict', 'Focus card changed; reread it', current_revision=row['revision'])
        real_name = 'A Project card shows the Project’s real name'
        if op == 'focus_present':
            if bool(args.get('source')) == bool(args.get('reference')):
                raise DomainError('validation_error', 'Supply exactly one source or Reference')
            if _is_project(args.get('source')) and args.get('display_name'):
                raise DomainError('validation_error', real_name)
            if args.get('source'):
                if args.get('context'):
                    raise DomainError('validation_error', 'A direct source owns its conversation')
                self.resolve(ctx, args['source'], uow)
            if args.get('reference'):
                self.target(ctx, args['reference']['target'], uow)
            if args.get('context'):
                self.resolve(ctx, args['context'], uow)
        for ref in args.get('references', args.get('changes', {}).get('references', [])):
            self.resolve(ctx, ref, uow)
        if op == 'focus_move':
            if sum(key in args for key in ('position', 'before_id', 'after_id')) != 1:
                raise DomainError('validation_error', 'Choose one move destination')
            if row['archived']:
                raise DomainError('revision_conflict', 'Restore the card before moving it')
            anchor_id = args.get('before_id') or args.get('after_id')
            if anchor_id:
                anchor = self.row(anchor_id, uow)
                if anchor_id == row['id'] or anchor['archived'] or self.projection(ctx, anchor, uow).get('unavailable'):
                    raise DomainError('revision_conflict', 'Move anchor is unavailable; reread the board')
        if op == 'focus_edit':
            changes = args['changes']
            if _is_project(row['source']) and changes.get('display_name'):
                raise DomainError('validation_error', real_name)
            if 'title' in changes or 'target' in changes:
                if not row['reference']:
                    raise DomainError('validation_error', 'Only References have an editable opening target/title')
                if 'target' in changes:
                    self.target(ctx, changes['target'], uow)
        if op == 'focus_reply':
            binding = self.binding(row)
            if binding['type'] == 'project':
                raise channel_required('focus_reply')
            team = replace(ctx, project_id=binding.get('project_id')) if binding['type'] == 'task' else ctx
            reject_owner_team_write(team, uow, 'focus_reply')
            self.legacy.signoffs.notes.validate(args['text'])
            normalize_summary(args.get('summary'))
            if self.projection(ctx, row, uow).get('unavailable'):
                raise DomainError('not_found', 'Conversation is unavailable')
            if binding['type'] != 'reference':
                self.reply_plan(ctx, binding, args, uow)
        return ctx, row

    def reply_plan(self, ctx, binding, args, uow):
        project_id, kind = binding['project_id'], binding['type']
        selected = self._select(ctx, project_id, uow)
        values = {kind + '_id': binding['id'], 'text': args['text'], **_scope_args(project_id)}
        if 'summary' in args:
            values['summary'] = args['summary']
        if args.get('refs'):
            values['note_refs' if kind in ('task', 'table') else 'refs'] = args['refs']
        descriptor = self.app.registry.get(kind + 's_comment')
        self.app.authorize(selected, descriptor, (), uow)
        plan = descriptor.prepare(selected, values,
                                  InvocationOptions(expected_revision=args.get('expected_source_revision')), uow)
        descriptor.validate(values)
        decisions = self.app._decisions(selected, descriptor, plan.expected_targets, plan.changes, uow,
                                        namespace=plan.target_namespace)
        plan = replace(plan, policy_binding=self.app._binding(selected, decisions),
                       review_scope=self.app._review_scope(selected, plan), review_project_id=selected.project_id,
                       encoding_version=2, proposer_agent_id=selected.agent_id,
                       initiated_by_principal_id=selected.initiated_by_principal_id)
        self.app.validate_prepared(selected, plan, uow)
        return selected, descriptor, plan

    def prepare(self, op, ctx, args, options, uow):
        ctx = self.validate(op, ctx, args, uow)[0]
        return PlanBuilder(ctx, op, args, 'Update owner attention', namespace='global',
                           affected_scope={'kind': 'global'}).build()

    def _reply(self, ctx, row, args, now, uow):
        binding = self.binding(row)
        if binding['type'] != 'reference':
            selected, descriptor, plan = self.reply_plan(ctx, binding, args, uow)
            return {**descriptor.apply(selected, plan, uow), 'conversation': binding}
        note = {'id': new_id(), 'card_id': row['id'], 'body': args['text'], 'created_by': ctx.principal_id,
                'created_at': now}
        refs = self.legacy.signoffs.notes.references(ctx, args.get('refs', []), uow)
        summary = normalize_summary(args.get('summary'))
        uow.connection.execute('INSERT INTO focus_notes(id,card_id,body,created_by,created_at,refs_json,summary) '
                               'VALUES(?,?,?,?,?,?,?)', (*note.values(), json.dumps(refs), summary))
        note['summary'] = summary
        uow.connection.execute("INSERT INTO inbox_changes(source_type,action,actor_id,after_json) "
                               "VALUES('focus_notes','insert',?,?)", (ctx.principal_id, json.dumps(note)))
        return {'note': note, 'conversation': binding}

    def _present(self, ctx, args, now, uow):
        source, reference, context = args.get('source'), args.get('reference'), args.get('context')
        if reference:
            reference = {**reference, 'target': self.named(reference['target'])}
        key = source_key(source['type'], source['project_id'], source['id']) if source else 'reference:' + reference['key']
        row = decode(uow.connection.execute('SELECT * FROM focus_cards WHERE source_key=?', (key,)).fetchone())
        if row and (row['context'] != context or row['source'] != source):
            raise DomainError('validation_error', 'Conversation binding cannot be changed; present a distinct Reference key')
        outcome = 'restored' if row and row['archived'] else 'already_present' if row else 'created'
        if not row:
            identity = new_id()
            position = uow.connection.execute('SELECT coalesce(max(position),-1)+1 FROM focus_cards').fetchone()[0]
            uow.connection.execute(
                'INSERT INTO focus_cards(id,source_key,source_json,reference_json,context_json,position,created_by,created_at,'
                'updated_at) VALUES(?,?,?,?,?,?,?,?,?)',
                (identity, key, *(json.dumps(item) if item else None for item in (source, reference, context)), position,
                 ctx.principal_id, now, now))
            row = self.row(identity, uow)
        changes = {name: args[name] for name in FIELDS if name in args}
        changes['archived'] = False
        if reference:
            changes['reference_json'] = json.dumps(reference)
        return row, changes, outcome

    def _move(self, row, args, uow):
        ordered = [item[0] for item in uow.connection.execute('SELECT id FROM focus_cards ORDER BY position,id')
                   if item[0] != row['id']]
        if args.get('position'):
            index = 0 if args['position'] == 'top' else len(ordered)
        else:
            index = ordered.index(args.get('before_id') or args['after_id']) + int('after_id' in args)
        ordered.insert(index, row['id'])
        uow.connection.executemany('UPDATE focus_cards SET position=? WHERE id=?', enumerate(ordered))

    def apply(self, ctx, plan, uow):
        args, op = plain(plan.arguments), plan.operation_name
        ctx, row = self.validate(op, ctx, args, uow)
        now = timestamp(self.legacy.inbox.clock)
        if op == 'focus_reply':
            return self._reply(ctx, row, args, now, uow)
        outcome, changes = None, {}
        if op == 'focus_present':
            row, changes, outcome = self._present(ctx, args, now, uow)
        elif op == 'focus_edit':
            changes = dict(args['changes'])
            if 'title' in changes or 'target' in changes:
                reference = dict(row['reference'])
                if 'title' in changes:
                    reference['title'] = changes.pop('title')
                if 'target' in changes:
                    reference['target'] = self.named(changes.pop('target'))
                changes['reference_json'] = json.dumps(reference)
        elif op == 'focus_set_archived':
            if bool(row['archived']) == args['archived']:
                return {'item': self.projection(ctx, row, uow)}
            changes = {'archived': args['archived']}
        else:
            self._move(row, args, uow)
        if 'reason' in changes and (row['source'] or {}).get('type') == 'task':
            self.write_status_line(ctx, row['source'], changes['reason'], uow)
            changes['reason'] = ''
        if changes.get('deferred_until'):
            changes['deferred_until'] = instant(changes['deferred_until'])
        if 'references' in changes:
            changes['references_json'] = json.dumps(changes.pop('references'))
        changes['updated_at'] = now
        # Column names come only from the closed schemas above.
        uow.connection.execute('UPDATE focus_cards SET ' + ','.join(name + '=?' for name in changes)
                               + ',revision=revision+1 WHERE id=?', [*changes.values(), row['id']])
        uow.next_sequence('focus_board')
        current = self.row(row['id'], uow)
        if op == 'focus_edit':
            self.capture_edit(ctx, row, current, uow)
        return {'item': self.projection(ctx, current, uow), **({'outcome': outcome} if outcome else {})}

    def write_status_line(self, ctx, source, text, uow):
        identity, project_id = source['id'], source['project_id']
        selected = self._select(ctx, project_id, uow)
        scope = _scope_args(project_id)
        read, update = (self._operation(name, project_id) for name in ('tasks_get', 'tasks_update'))
        task = self._read(selected, read, {'task_id': identity, 'notes_limit': 0, **scope}, project_id, uow)['task']
        if task.get('status_line', '') == ' '.join(text.split()):
            return
        self.app.authorize(selected, update, (), uow, namespace=_namespace(project_id))
        plan = update.prepare(selected, {'task_id': identity, 'changes': {'status_line': text}, **scope},
                              InvocationOptions(expected_revision=task['revision']), uow)
        update.apply(selected, plan, uow)

    def capture_edit(self, ctx, before, after, uow):
        """Capture an owner's semantic edit (card and field names only) for ``finalize_events`` in this unit of work."""
        installation = _installation(uow)
        if not installation or ctx.principal_kind != 'human' or ctx.principal_id != installation['owner_principal_id']:
            return
        old, new = presentation(before), presentation(after)
        fields = [name for name in EDIT_FIELDS if old[name] != new[name]]
        if fields:
            uow.connection.execute(
                "INSERT INTO inbox_changes(source_type,action,actor_id,after_json) VALUES('focus_edits','update',?,?)",
                (ctx.principal_id,
                 json.dumps({'card_id': after['id'], 'fields': fields, 'deferred_until': new['deferred_until']})))

    @staticmethod
    def signoff_key(project_id, identity):
        return source_key('signoff', project_id, identity)

    def release_signoff(self, before, after, uow):
        left = before['state'] == 'pending' and not before['superseded_by_id'] and (
            after['state'] != 'pending' or after['superseded_by_id'])
        replaced = bool(after['superseded_by_id']) and not before['superseded_by_id']
        if not (left or replaced):
            return
        project_id = before['review_project_id']
        row = decode(uow.connection.execute('SELECT * FROM focus_cards WHERE source_key=?',
                                            (self.signoff_key(project_id, before['id']),)).fetchone())
        if not row:
            return
        now = timestamp(self.legacy.inbox.clock)
        if not row['archived']:
            uow.connection.execute(ARCHIVE, (now, row['id']))
        key = self.signoff_key(project_id, after['superseded_by_id'] or '')
        if replaced and not uow.connection.execute('SELECT 1 FROM focus_cards WHERE source_key=?', (key,)).fetchone():
            card = {'id': new_id(), 'source_key': key,
                    'source_json': json.dumps({**row['source'], 'id': after['superseded_by_id']}),
                    'context_json': json.dumps(row['context']) if row['context'] else None,
                    'reason': row['reason'], 'requested_response': row['requested_response'],
                    'references_json': json.dumps(row['references']), 'position': row['position'],
                    'deferred_until': row['deferred_until'], 'created_by': row['created_by'], 'created_at': now,
                    'updated_at': now, 'display_name': row['display_name'], 'blocker': row['blocker'],
                    'urgent': row['urgent']}
            uow.connection.execute('INSERT INTO focus_cards(' + ','.join(card) + ') VALUES('
                                   + ','.join('?' * len(card)) + ')', tuple(card.values()))
        uow.next_sequence('focus_board')

    def release_task(self, project_id, task_id, uow):
        row = uow.connection.execute('SELECT id FROM focus_cards WHERE source_key=? AND archived=0',
                                     (source_key('task', project_id, task_id),)).fetchone()
        if not row:
            return False
        uow.connection.execute(ARCHIVE, (timestamp(self.legacy.inbox.clock), row[0]))
        uow.next_sequence('focus_board')
        return True

    def archive_resolved_signoffs(self, uow):
        rows = uow.connection.execute(
            "SELECT f.id FROM focus_cards f JOIN signoffs s ON s.id=json_extract(f.source_json,'$.id') "
            "WHERE f.archived=0 AND json_extract(f.source_json,'$.type')='signoff' "
            "AND (s.state<>'pending' OR s.superseded_by_id IS NOT NULL)").fetchall()
        if rows:
            uow.connection.executemany(ARCHIVE, [(timestamp(self.legacy.inbox.clock), row[0]) for row in rows])
            uow.next_sequence('focus_board')
        return [row[0] for row in rows]
