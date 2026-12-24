"""Scoped inbox reads, explicit acknowledgements, follows and subscriptions.

Nothing here polls or leases. New work is announced by the native-chat nudge backend, which reads this service's pending view and
authorization; a read or a nudge never acknowledges anything.

The generic algorithms live here: the inbox operations and their schemas, the current-context and subject checks, the visibility
of a subscription and of a delivered event, the pending page and its cursor, the exact acknowledgement rows, the sticky Task and
Action follows and the related-work subscription. Everything that depends on the host (managed workers, private owner channels,
integrated sources, Focus cards, delegated assignments and the automatic owner-task follows) is a named call on a
required host adapter, made at the point the flow always made it. There is no default adapter, and the selected extensions'
source handlers are an explicit required argument: this module neither imports nor builds a registry of its own."""

from qorqut_agentic.behavior.tool_help import text as instruction_text

import json
import logging
import sqlite3
from dataclasses import replace
from typing import Protocol

from qorqut_operations.actions import one_line
from qorqut_operations.actions.writeback import linked_action
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID, PlanBuilder, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.discussion import ThreadItem, set_follow
from qorqut_operations.tasks.relocation import moved_location
from qorqut_operations.tasks.scope import task_context

from . import intake
from .event_ids import EVENT_ID
from .intake_ledger import LEDGER_EVENT
from .events import acknowledgement_note, row_for, source_summary

LOG = logging.getLogger(__name__)

# The thread entries a Task event carries on the pending page: how many, and how much of each.
ENTRY_LIMIT, ENTRY_TEXT = 5, 600
SIGNOFF_ENTRY_LIMIT = 12

# Tasks, Actions and Tables are followed through the discussion's follow state (a personal, sticky preference), not
# through a subscription row; every other source keeps its subscription.
THREAD_SOURCES = {'tasks': 'task', 'actions': 'action', 'data_tables': 'table'}
CONSUMER = UUID
SCOPE = {'scope': {'enum': ['project', 'global']}}
SOURCE_ID = {'type': 'string', 'minLength': 1, 'maxLength': 200}
# The installation owner or Ordubashy may manage a global worker's subscriptions; omitted, the caller's own.
WORKER = {'agent_id': UUID}


def visible_types(item_types):
    """The source keys whose items an agent may follow or receive, each with its typed reference name."""
    return {**item_types, **THREAD_SOURCES}


class InboxHost(Protocol):
    """What the host supplies to ``InboxService``; each method runs inside the caller's unit of work."""

    def managed_subject(self, ctx, target, uow):
        """The runtime context of the global worker ``target`` that ``ctx`` may manage; refuses a caller who may not."""

    def reaches_project(self, ctx, project, uow) -> bool:
        """Whether ``ctx`` currently has access to ``project`` (the installation owner or a system worker in an active project, or an active global's derived access)."""

    def private_visible(self, ctx, source_type, identity, project, uow):
        """Whether the private ``source_type`` item is visible, or None when the host has no such private source."""

    def integration_visible(self, selected, source_type, identity, project, uow):
        """Whether an item of an integrated source is visible (inside the caller's denial handling), or None when it is not one."""

    def event_visible(self, ctx, row, uow):
        """Whether a delivered event of a host-owned source is visible, or None when the host does not own its source."""

    def decorate_before_extensions(self, ctx, row, item, uow) -> None:
        """Add the host's pointer fields to the event ``item`` before the selected extensions decorate it."""

    def decorate_after_extensions(self, ctx, row, item, uow) -> None:
        """Add the host's pointer fields to the event ``item`` after the selected extensions decorated it."""

    def owner_thread_message(self, row, uow):
        """The owner message of a private-thread event as ``{id, text, record}``, or None when it is not the owner's
        message in a thread with no peer agent."""

    def active_event_claim(self, agent_id, event_id, uow) -> bool:
        """Whether a live delegated assignment of ``agent_id`` currently owns ``event_id``."""

    def augment_subscriptions(self, service, ctx, result, uow):
        """``result`` (the listed subscriptions) with the host's automatic follows merged in."""

    def named_tasks(self, ctx, refs, text, uow):
        """``{"tasks": [...], "tasks_total": N}`` for the readable Tasks the input names by ``refs`` and in ``text``, or ``{}``."""

    def status_counts(self, ctx, last_read, uow):
        """The ``status`` counts of a list read; ``last_read`` is when the agent's last one began, or None."""


HOST_METHODS = ('managed_subject', 'reaches_project', 'private_visible', 'integration_visible', 'event_visible',
                'decorate_before_extensions', 'decorate_after_extensions', 'owner_thread_message', 'active_event_claim',
                'augment_subscriptions', 'named_tasks', 'status_counts')


class InboxService:
    """``items`` and ``related`` are the host's typed item lookup and related-record lookup; ``sources`` the selected extensions'
    source handlers; ``source_types`` the host's exact ordered core source keys and ``item_types`` its exact ordered
    ``{source key: typed reference}`` map; ``message_factory(service)`` builds the service's direct-message flow."""

    def __init__(self, application, *, items, related, host, sources, source_types, item_types, message_factory, clock=utc_clock):
        missing = [name for name in HOST_METHODS if not callable(getattr(host, name, None))]
        if missing:
            raise TypeError('InboxService needs a host adapter with: ' + ', '.join(missing))
        if not callable(message_factory):
            raise TypeError('InboxService needs a message factory')
        self.app, self.items, self.related, self.clock = application, items, related, clock
        self.host = host
        # The selected extensions' exact-key source handlers; a source without one is unavailable, never visible.
        self.sources = sources
        self.item_types = item_types
        self.subscribable = (*source_types, *sources.subscribable)
        self.visible_types = visible_types(item_types)
        self.messages = message_factory(self)

    def register(self):
        common = dict(supports_signoff=False, scope_kinds=frozenset({'project', 'global'}), global_capability='read_global_context',
            resolve_namespace=lambda ctx, args: 'global' if ctx.project_id is None else 'project:' + ctx.project_id)
        TARGET = {'source_type': {'enum': list(self.subscribable)}, 'source_id': SOURCE_ID}
        operations = {
            'inbox_list': ({'consumer_id': CONSUMER, 'after': {'type': 'integer', 'minimum': 0},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}, 'event_id': EVENT_ID}, (),
                instruction_text('service-read-a-batch-of-your-pending-updates-for')),
            'inbox_subscriptions_list': (WORKER, (), instruction_text('service-list-authorized-subscriptions-including-automatic-owner-task-follows')),
            'inbox_acknowledge': ({'consumer_id': CONSUMER, 'event_ids': {'type': 'array', 'minItems': 1, 'maxItems': 100,
                'uniqueItems': True, 'items': EVENT_ID}, 'outcome': {'type': 'string', 'maxLength': 2000}, 'note_refs': {'type': 'array', 'maxItems': 100, 'items': {'type': 'object', 'properties': {'event_id': EVENT_ID, 'message_id': {'type': 'string', 'minLength': 1, 'maxLength': 200}, 'reviewed_history': {'type': 'boolean'}}, 'required': ['event_id'], 'additionalProperties': False}}},
                ('event_ids',), instruction_text('service-acknowledge-exact-handled-events-a-read-or-a')),
            'inbox_subscribe': ({**TARGET, **WORKER, 'include_related': {'type': 'boolean'}}, ('source_type', 'source_id'),
                instruction_text('service-follow-an-authorized-item-a-task-action-or')),
            'inbox_unsubscribe': ({**WORKER, 'subscription_id': UUID,
                'source_type': {'enum': list(THREAD_SOURCES)}, 'source_id': SOURCE_ID}, (),
                instruction_text('service-remove-an-explicit-subscription-by-subscription-id-or')),
        }
        for name, (fields, required, description) in operations.items():
            args = schema({**SCOPE, **fields}, required)
            if name in {'inbox_list', 'inbox_subscriptions_list'}:
                descriptor = OperationDescriptor(name, args, **common, effect_kind='read', description=description,
                    read=lambda ctx, a, opt, uow, op=name: self.read(op, ctx, a, uow),
                    read_outside=self.read_list if name == 'inbox_list' else None)
            else:
                descriptor = OperationDescriptor(name, args, **common, description=description,
                    prepare=lambda ctx, a, opt, uow, op=name: self.prepare(op, ctx, a, uow), apply=self.apply)
            self.app.registry.register(descriptor)
        self.messages.register(common)
        self.app.inbox = self
        return self

    def context(self, ctx, uow):
        ctx = self.app.current_context(ctx, uow)
        if ctx.principal_kind != 'agent':
            raise DomainError('forbidden', 'An agent can consume only its own inbox')
        return ctx

    def subject(self, ctx, args, uow):
        """The agent whose subscriptions an operation reads or changes: the caller, or the global worker the installation owner or
        Ordubashy names. Sources are then authorized as that worker, never with the manager's own access."""
        target = args.get('agent_id')
        if target is None or (ctx.principal_kind == 'agent' and target == ctx.principal_id):
            return self.context(ctx, uow)
        return self.context(self.host.managed_subject(ctx, target, uow), uow)

    def reaches_project(self, ctx, project, uow):
        """Current project access, decided by the host at every call."""
        return self.host.reaches_project(ctx, project, uow)

    def visible(self, ctx, source_type, identity, project, uow):
        """Use current domain authorization; unavailable objects disclose no summary."""
        private = self.host.private_visible(ctx, source_type, identity, project, uow)
        if private is not None:
            return private
        handler = self.sources.get(source_type)
        if handler is not None:
            return bool(handler.subscription_visible and handler.subscription_visible(self, ctx, identity, project, uow))
        if source_type not in self.visible_types: return False
        try:
            selected = ctx.select_project(project)
            if project is not None and not self.host.reaches_project(ctx, project, uow):
                return False
            if project is None and 'read_global_context' not in selected.global_capabilities:
                return False
            if project is None and source_type == 'tasks':
                selected = task_context(replace(selected, project_id=None), {'scope': 'global'}, uow)
                descriptor = self.app.registry.get('tasks_get')
                self.app.authorize(selected, descriptor, (), uow, namespace='global')
                return bool(uow.repository('tasks', project_id=None).get(identity))
            if source_type in {'principals', 'agent_profiles', 'context_entities'}:
                self.items.resolve(selected,
                    {'type': self.item_types[source_type], 'id': identity}, uow, allow_busy=True)
                return True
            integrated = self.host.integration_visible(selected, source_type, identity, project, uow)
            if integrated is not None:
                return integrated
            self.related.get(selected, uow, 'action_logs' if source_type == 'actions' else source_type, identity, allow_busy=True)
            return True
        except DomainError as error:
            if error.code in {'not_found', 'forbidden', 'policy_denied', 'busy', 'document_unavailable', 'operation_unavailable', 'invalid_assignee'}:
                return False
            raise

    def event_visible(self, ctx, row, uow):
        handler = self.sources.get(row['source_type'])
        if handler is not None and handler.event_visible is not None:
            return bool(handler.event_visible(self, ctx, row, uow))
        if row['source_type'] == LEDGER_EVENT:
            return intake.keeps_ledger(ctx, uow)
        owned = self.host.event_visible(ctx, row, uow)
        if owned is not None:
            return owned
        if row["source_type"] == "agent_messages":
            message = uow.connection.execute("SELECT * FROM agent_messages WHERE id=?", (row["source_id"],)).fetchone()
            # Deliveries follow the current recipient; read-only collapsed history never notifies.
            return bool(message and message["current_recipient_id"] == ctx.principal_id
                        and not self.messages.collapsed(message) and self.messages.visible(ctx, message))
        if self.visible(ctx, row['source_type'], row['source_id'], row['project_id'], uow):
            return True
        if row['source_type'] == 'tasks':
            # An event recorded before the Task moved keeps its original scope; it is delivered only if this agent may read the
            # Task where it is now (the destination's own rules), never because of the scope it was recorded under.
            location = moved_location(uow, row['project_id'], row['source_id'])
            if location is not None and self.visible(ctx, 'tasks', row['source_id'], location, uow):
                return True
        if row['event_type'] != 'deleted' or row['source_type'] not in {'tasks', 'documents'}:
            return False
        if row['project_id'] is not None and not self.host.reaches_project(ctx, row['project_id'], uow):
            return False
        if row_for(uow, row['source_type'], row['project_id'], row['source_id']):
            return False  # Never use historical metadata to bypass current access.
        try:
            selected = ctx.select_project(row['project_id'])
            if selected.project_id is None and 'read_global_context' not in selected.global_capabilities:
                return False
            operation = {'tasks': 'tasks_get', 'documents': 'context_get'}[row['source_type']]
            if row['source_type'] == 'documents':
                kind = json.loads(row['visibility_json']).get('kind')
                operation = {'project_note': 'notes_get', 'agent_note': 'notes_get', 'journal': 'notes_get', 'project_owned_note': 'notes_get',
                    'plan': 'plans_get', 'content': 'content_get', 'asset': 'assets_get', 'data_upload': 'data_uploads_get'}.get(kind, 'context_get')
            descriptor = self.app.registry.get(operation)
            if selected.project_id is not None:
                descriptor = replace(descriptor, global_capability=None)
            return self.app.policy.resolve(selected, descriptor, (), uow).mode == 'allow'
        except DomainError as error:
            if error.code in {'forbidden', 'not_found', 'operation_unavailable'}:
                return False
            raise

    def pending(self, ctx, uow, *, after=0, limit=20):
        found = []
        # Scan in bounded SQL pages: unauthorized rows never consume a visible page.
        cursor = after
        while len(found) <= limit:
            rows = uow.connection.execute('SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id '
                'WHERE d.agent_id=? AND (d.acknowledged_at IS NULL OR EXISTS '
                '(SELECT 1 FROM signoff_submission_state s WHERE s.event_id=e.id AND s.status<>\'handled\')) '
                'AND e.id>? ORDER BY e.id LIMIT 200',
                (ctx.principal_id, cursor)).fetchall()
            if not rows: break
            for row in rows:
                cursor = row['id']
                if self.event_visible(ctx, row, uow):
                    found.append(self.page_item(ctx, row, uow))
                    if len(found) > limit: break
        more = len(found) > limit
        return {'items': found[:limit], 'next_cursor': found[limit - 1]['id'] if more else None}

    def page_item(self, ctx, row, uow, *, whole=False):
        """One event as a page shows it: its view and the latest entries of its source, or every entry uncut."""
        item = self.event_item(ctx, row, uow)
        entries = self.task_entries(row, uow, whole=whole)
        if row['source_type'] == 'signoffs':
            entries, entries_more = self.signoff_entries(ctx, row, uow, whole=whole)
            if entries_more:
                item['entries_more'] = entries_more
        if entries:
            item['entries'] = entries
        return item

    def task_entries(self, row, uow, *, whole=False):
        """What a Task event recorded in the Task's thread: the system line naming the change, then any note written
        with it, so the pending page says what happened without a read of every Task it mentions.

        Called only for an event the reader was just authorized to see, and a Task's thread is readable by whoever can
        read the Task. Each text is bounded; a longer note is marked and read in full from the Task."""
        if row['source_type'] != 'tasks':
            return []
        found = []
        count, size = (-1, None) if whole else (ENTRY_LIMIT, ENTRY_TEXT)
        for message in uow.connection.execute(
                "SELECT kind,body,author_id,recorder_id FROM thread_messages WHERE project_id IS ? AND item_type='task' "
                "AND item_id=? AND event_id=? ORDER BY CASE kind WHEN 'system' THEN 0 ELSE 1 END,created_at,id LIMIT ?",
                (row['project_id'], row['source_id'], row['id'], count)):
            entry = {'kind': 'note' if message['kind'] == 'comment' else 'system', 'text': message['body'][:size]}
            if size and len(message['body']) > size:
                entry['truncated'] = True
            if message['kind'] == 'comment':
                author = uow.repository('principals').get(message['author_id'] or message['recorder_id'])
                entry['by'] = author['display_name'] if author else 'Unknown'
            found.append(entry)
        return found

    def signoff_entries(self, ctx, row, uow, *, whole=False):
        found, total = [], 0
        count, size = (-1, None) if whole else (SIGNOFF_ENTRY_LIMIT, ENTRY_TEXT)
        for note in uow.connection.execute(
                "SELECT n.body,n.created_by,COUNT(*) OVER () AS total FROM json_each(?,'$.note_ids') ids "
                "JOIN signoff_notes n ON n.id=ids.value "
                "WHERE n.signoff_id=? AND n.created_by<>? ORDER BY CAST(ids.key AS INTEGER) LIMIT ?",
                (row['visibility_json'], row['source_id'], ctx.principal_id, count)):
            total = note['total']
            entry = {'kind': 'note', 'text': note['body'][:size]}
            if size and len(note['body']) > size:
                entry['truncated'] = True
            author = uow.repository('principals').get(note['created_by'])
            entry['by'] = author['display_name'] if author else 'Unknown'
            found.append(entry)
        return found, total - len(found)

    def event_item(self, ctx, row, uow):
        """Return the same bounded, currently authorized view used by inbox_list."""
        item = {k: row[k] for k in row.keys() if k != 'visibility_json'}
        project = uow.repository('projects').get(row['project_id']) if row['project_id'] else None
        actor = uow.repository('principals').get(row['actor_id']) if row['actor_id'] else None
        item.update(project_slug=project['slug'] if project else None,
                    actor_name=actor['display_name'] if actor else 'System')
        if row['source_type'] == 'agent_messages':
            message = uow.connection.execute('SELECT * FROM agent_messages WHERE id=?', (row['source_id'],)).fetchone()
            if message is not None:
                item['message'] = self.messages.view(message, uow, ctx.principal_id)
        visibility = json.loads(row['visibility_json'] or '{}')
        if row['source_type'] == 'tasks' and visibility.get('outcome_decision'):
            item['outcome_decision'] = visibility['outcome_decision']
        if visibility.get('submission_id'):
            state = uow.connection.execute('SELECT status FROM signoff_submission_state WHERE submission_id=?',
                                           (visibility['submission_id'],)).fetchone()
            item.update(submission_id=visibility['submission_id'], submission_schema_version=1,
                        submission_status=state['status'] if state else 'unavailable')
        if visibility.get('response_note_id'):
            # The flag says that clearing this event needs the comment's reference, which an authorized Signoff read gives.
            item['has_owner_note'] = True
        self.host.decorate_before_extensions(ctx, row, item, uow)
        handler = self.sources.get(row['source_type'])
        if handler is not None and handler.pointer is not None:
            field, decorate = handler.pointer
            value = decorate(ctx, row, uow)
            if value is not None:
                item[field] = value
        self.host.decorate_after_extensions(ctx, row, item, uow)
        return item

    def subscriptions(self, ctx, uow):
        result = []
        for row in uow.connection.execute('SELECT * FROM inbox_subscriptions WHERE agent_id=? ORDER BY created_at,id', (ctx.principal_id,)):
            if row['source_type'] == 'actions' or (row['source_type'] == 'tasks' and not row['include_related']) \
                    or not self.visible(ctx, row['source_type'], row['source_id'], row['project_id'], uow):
                continue
            source = row_for(uow, row['source_type'], row['project_id'], row['source_id'])
            project = uow.repository('projects').get(row['project_id']) if row['project_id'] else None
            result.append({**dict(row), 'project_slug': project['slug'] if project else None,
                **({'managed_by': 'related_work'} if row['source_type'] == 'tasks' else {}),
                'summary': source_summary(source, row['source_type'])})
        for follow in uow.connection.execute(
                'SELECT * FROM thread_follows WHERE principal_id=? AND following=1 ORDER BY created_at,item_type,item_id', (ctx.principal_id,)):
            table = next(source for source, kind in THREAD_SOURCES.items() if kind == follow['item_type'])
            if table in {'tasks', 'data_tables'}:
                identity, source = follow['item_id'], row_for(uow, table, follow['project_id'], follow['item_id'])
                summary = source_summary(source, table)
            else:
                identity = follow['item_id']
                source = row_for(uow, 'action_logs', follow['project_id'], follow['item_id'])
                summary = one_line(source['action_text']) if source else ''
            if source is None or not self.visible(ctx, table, identity, follow['project_id'], uow):
                continue
            related_row = next((item for item in result if item['source_type'] == table and item['source_id'] == identity
                                and item['project_id'] == follow['project_id']), None)
            if related_row is not None:
                # A related-work row is the same Task follow with its removable subscription id.
                related_row.update(managed_by='thread_follow', follow_reason=follow['reason'])
                continue
            project = uow.repository('projects').get(follow['project_id']) if follow['project_id'] else None
            result.append({'id': None, 'agent_id': ctx.principal_id, 'project_id': follow['project_id'],
                'project_slug': project['slug'] if project else None, 'source_type': table, 'source_id': identity,
                'include_related': False, 'managed_by': 'thread_follow', 'follow_reason': follow['reason'], 'summary': summary})
        return self.host.augment_subscriptions(self, ctx, result, uow)

    def read(self, operation, ctx, args, uow):
        ctx = self.subject(ctx, args, uow)
        if operation == 'inbox_subscriptions_list': return {'items': self.subscriptions(ctx, uow)}
        if 'event_id' in args: return intake.detail(self, ctx, uow, args['event_id'])
        mark = uow.repository('inbox_reads').get(ctx.principal_id)
        return {**intake.listed(self, ctx, uow, after=args.get('after', 0), limit=args.get('limit', 20)),
                'status': self.host.status_counts(ctx, mark and mark['last_read_at'], uow)}

    def read_list(self, ctx, args, options):
        """The read, then the mark that it happened, in a unit of its own: what arrives during the read is new next time. The
        mark claims and acknowledges nothing, and a read whose mark cannot be written still answers."""
        began = timestamp(self.clock)
        with self.app.database.read() as uow:
            result = self.read('inbox_list', ctx, args, uow)
        if 'event_id' not in args and ctx.delegation_assignment_id is None:
            try:
                with self.app.database.transaction() as uow:
                    self.app.ensure_writes_open(uow)
                    uow.connection.execute('INSERT INTO inbox_reads(agent_id,last_read_at) VALUES(?,?) ON CONFLICT(agent_id) '
                        'DO UPDATE SET last_read_at=max(last_read_at,excluded.last_read_at)', (ctx.principal_id, began))
            except (DomainError, sqlite3.Error) as error:
                LOG.warning('The inbox read mark was not saved: %s', error)
        return result

    def validate_mutation(self, operation, ctx, args, uow):
        ctx = self.subject(ctx, args, uow)
        events, unavailable = [], []
        if operation == 'inbox_subscribe':
            # `owner_conversations` is not in the TARGET enum above, so a private
            # conversation is refused by argument validation before this runs.
            if args.get('include_related') and args['source_type'] != 'tasks':
                raise DomainError('validation_error', 'Only Task follows can include related work')
            if not self.visible(ctx, args['source_type'], args['source_id'], ctx.project_id, uow):
                raise DomainError('not_found', 'Subscription target is unavailable')
        elif operation == 'inbox_acknowledge':
            for identity in args['event_ids']:
                row = uow.connection.execute('SELECT e.*,d.acknowledged_at AS delivery_acknowledged_at,d.outcome AS delivery_received_outcome FROM inbox_events e '
                    'JOIN inbox_deliveries d ON d.event_id=e.id WHERE d.agent_id=? AND e.id=?', (ctx.principal_id, identity)).fetchone()
                if not row or not self.event_visible(ctx, row, uow):
                    unavailable.append(identity)
                    continue
                events.append(row)
            if not events:
                raise DomainError('not_found', 'Inbox item is unavailable')
            for row in events:
                if self.host.active_event_claim(ctx.principal_id, row['id'], uow):
                    raise DomainError('event_owned_by_assignment',
                        'A live delegated assignment owns this event; the parent cannot acknowledge it')
            refs = args.get('note_refs', [])
            for ref in refs:
                if ref['event_id'] not in args['event_ids']:
                    raise DomainError('validation_error', f"note_refs names event {ref['event_id']}, which is not in event_ids")
            available = {row['id'] for row in events}
            self.require_owner_notes(events, [ref for ref in refs if ref['event_id'] in available], uow)
        elif operation == 'inbox_unsubscribe':
            if ('subscription_id' in args) == ('source_type' in args) or ('source_type' in args) != ('source_id' in args):
                raise DomainError('validation_error', 'Name a subscription_id, or a Task, Action or Table source_type with its source_id')
            if 'source_type' in args:
                if not self.visible(ctx, args['source_type'], args['source_id'], ctx.project_id, uow):
                    raise DomainError('not_found', 'Subscription target is unavailable')
            else:
                row = uow.connection.execute('SELECT agent_id FROM inbox_subscriptions WHERE id=?', (args['subscription_id'],)).fetchone()
                if row and row['agent_id'] != ctx.principal_id:
                    raise DomainError('not_found', 'Subscription is unavailable')
        return ctx, events, unavailable

    def expected_note(self, row, uow):
        """The owner note an acknowledgement event requires its consumer to have read: ``(None, False)`` when it needs none,
        ``(note_id, False)`` for the note submitted with it, or ``(None, True)`` when an event recorded before the note id
        was kept cannot be tied to one note (a later response replaced the stored decision)."""
        if row['source_type'] != 'signoffs' or 'response_submitted' not in row['event_type'].split(','):
            return None, False
        visibility = json.loads(row['visibility_json'] or '{}')
        if 'response_note_id' in visibility:
            return visibility['response_note_id'], False
        # An event recorded before the note id was kept: the Signoff's decision is the answer only while no later response
        # event exists for it.
        note = acknowledgement_note(uow, row['source_id'])
        if note is False or note is None:
            return None, False
        latest = uow.connection.execute("SELECT max(id) FROM inbox_events WHERE source_type='signoffs' AND source_id=? "
            "AND ','||event_type||',' LIKE '%,response_submitted,%'", (row['source_id'],)).fetchone()[0]
        return (note, False) if latest == row['id'] else (None, True)

    def require_owner_notes(self, events, refs, uow):
        """Refuse to clear a read-and-acknowledge response that carries an owner comment unless the caller names that
        comment, which it reads with ``signoffs_get`` (``decision.message_id``). The whole batch is checked before any
        delivery is written, so one unread comment keeps every entry pending. Blank responses, other event types and
        deliveries that are already acknowledged keep the plain contract."""
        by_event = {}
        for ref in refs:
            if ref['event_id'] not in {row['id'] for row in events}:
                raise DomainError('validation_error', f"note_refs names event {ref['event_id']}, which is not in event_ids")
            if by_event.setdefault(ref['event_id'], ref) is not ref:
                raise DomainError('validation_error', f"note_refs names event {ref['event_id']} twice")
        for row in events:
            if row['delivery_acknowledged_at'] is not None:
                continue
            ref = by_event.get(row['id'])
            # The canonical input was already received/read, but may still be unhandled: it needs no note again, and a
            # note the caller does name must still be the right one.
            received = bool(json.loads(row['visibility_json'] or '{}').get('submission_id') and
                            'delivery_received_outcome' in row.keys() and row['delivery_received_outcome'] is not None)
            if received and not (ref and ref.get('message_id')):
                continue
            expected, ambiguous = self.expected_note(row, uow)
            if ambiguous and not received:
                if not (ref and ref.get('reviewed_history')):
                    raise DomainError('owner_note_unread', f"Event {row['id']} predates note tracking and a later response replaced "
                        f"its decision. Read the notes of signoff {row['source_id']} with signoffs_notes_list, handle the owner "
                        'input, then retry with note_refs [{"event_id": %d, "reviewed_history": true}]. No event in this call '
                        'was acknowledged.' % row['id'])
            elif expected is not None and not (ref and ref.get('message_id') == expected):
                raise DomainError('owner_note_unread', f"Event {row['id']} carries an owner note. Read signoff "
                    f"{row['source_id']} with signoffs_get, handle what the owner wrote, then retry with note_refs "
                    '[{"event_id": %d, "message_id": <decision.message_id>}]. No event in this call was acknowledged.' % row['id'])

    def prepare(self, operation, ctx, args, uow):
        self.validate_mutation(operation, ctx, args, uow)
        # These commands carry exact arguments and use the ordinary operation policy/idempotency contract; the plan belongs
        # to the caller even when a manager names a worker, and application revalidates every ID.
        ctx = self.app.current_context(ctx, uow)
        builder = PlanBuilder(ctx, operation, args, 'Manage inbox', clock=self.clock,
            namespace='project:' + ctx.project_id if ctx.project_id else 'global',
            affected_scope={'kind': 'project', 'project_id': ctx.project_id} if ctx.project_id else {'kind': 'global'})
        return builder.build()

    def apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        ctx, events, unavailable = self.validate_mutation(plan.operation_name, ctx, args, uow)
        if plan.operation_name == 'inbox_acknowledge':
            named = [row['id'] for row in events]
            unhandled = {row[0] for row in uow.connection.execute(
                "SELECT event_id FROM signoff_submission_state WHERE status<>'handled' AND event_id IN (" +
                ','.join('?' for _ in named) + ')', named)}
            cleared = [identity for identity in named if identity not in unhandled]
            still_pending = [identity for identity in named if identity in unhandled]
            # outcome records transport receipt; acknowledged_at remains the handled boundary
            # used by the existing wake backend. No parallel wake/delivery path is introduced.
            uow.connection.executemany('UPDATE inbox_deliveries SET outcome=? WHERE agent_id=? AND event_id=? AND acknowledged_at IS NULL',
                [(args.get('outcome', ''), ctx.principal_id, identity) for identity in still_pending])
            uow.connection.executemany('UPDATE inbox_deliveries SET acknowledged_at=?,outcome=? WHERE agent_id=? AND event_id=? AND acknowledged_at IS NULL',
                [(timestamp(self.clock), args.get('outcome', ''), ctx.principal_id, identity) for identity in cleared])
            # An owner response is cleared by handling its submission, never by acknowledging the event: saying so
            # in the result keeps a caller from reading an uncleared event as cleared work.
            return {'acknowledged': cleared, **({'still_pending': [{'event_id': identity,
                'reason': 'an owner response stays until signoffs_submission_handle'} for identity in still_pending]}
                if still_pending else {}), **({'unavailable': unavailable} if unavailable else {})}
        if plan.operation_name == 'inbox_unsubscribe':
            if 'source_type' in args:
                return self.unfollow(ctx, args, uow)
            uow.connection.execute('DELETE FROM inbox_subscriptions WHERE id=? AND agent_id=?', (args['subscription_id'], ctx.principal_id))
            return {'unsubscribed': args['subscription_id']}
        if args['source_type'] in THREAD_SOURCES:
            return self.follow(ctx, args, uow)
        row = uow.connection.execute('SELECT * FROM inbox_subscriptions WHERE agent_id=? AND project_id IS ? AND source_type=? AND source_id=?',
            (ctx.principal_id, ctx.project_id, args['source_type'], args['source_id'])).fetchone()
        identity = row['id'] if row else new_id()
        uow.connection.execute('INSERT INTO inbox_subscriptions(id,agent_id,project_id,source_type,source_id,include_related,created_at) VALUES(?,?,?,?,?,?,?) '
            'ON CONFLICT(id) DO UPDATE SET include_related=excluded.include_related',
            (identity, ctx.principal_id, ctx.project_id, args['source_type'], args['source_id'], int(args.get('include_related', False)), timestamp(self.clock)))
        return {'subscription_id': identity}

    def thread_item(self, ctx, args, uow):
        """The Task, Action or Table discussion a follow names, as this agent's workspace sees it."""
        if args['source_type'] in {'tasks', 'data_tables'}:
            return ThreadItem(ctx.project_id, THREAD_SOURCES[args['source_type']], args['source_id'])
        action = linked_action(ctx, uow, args['source_id'])
        if action is None:
            raise DomainError('not_found', 'Subscription target is unavailable')
        return ThreadItem(action['project_id'], 'action', action['id'])

    def follow(self, ctx, args, uow):
        """Following a Task, an Action or a Table is the discussion's own follow state: personal, explicit and sticky."""
        state = set_follow(uow, self.thread_item(ctx, args, uow), ctx.principal_id, True)
        result = {'following': state['following'], 'source_type': args['source_type'], 'source_id': args['source_id']}
        if args['source_type'] == 'tasks' and 'include_related' in args:
            result['subscription_id'] = self.related_work(ctx, args, bool(args['include_related']), uow)
        return result

    def unfollow(self, ctx, args, uow):
        """The same sticky unfollow as tasks_follow/actions_follow, applied to this agent's own follow."""
        # Related-work routing follows the Task follow; an old Table subscription goes with the follow (see set_follow).
        state = set_follow(uow, self.thread_item(ctx, args, uow), ctx.principal_id, False)
        return {'following': state['following'], 'source_type': args['source_type'], 'source_id': args['source_id']}

    def related_work(self, ctx, args, wanted, uow):
        """The Task follow's related-work subscription row (one per agent and Task), or None once it is turned off."""
        row = uow.connection.execute('SELECT * FROM inbox_subscriptions WHERE agent_id=? AND project_id IS ? AND source_type=? AND source_id=?',
            (ctx.principal_id, ctx.project_id, 'tasks', args['source_id'])).fetchone()
        if not wanted:
            if row:
                uow.connection.execute('DELETE FROM inbox_subscriptions WHERE id=?', (row['id'],))
            return None
        identity = row['id'] if row else new_id()
        uow.connection.execute('INSERT INTO inbox_subscriptions(id,agent_id,project_id,source_type,source_id,include_related,created_at) VALUES(?,?,?,?,?,1,?) '
            'ON CONFLICT(id) DO UPDATE SET include_related=1',
            (identity, ctx.principal_id, ctx.project_id, 'tasks', args['source_id'], timestamp(self.clock)))
        return identity
