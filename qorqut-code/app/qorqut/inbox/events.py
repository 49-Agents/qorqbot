"""The host side of event finalization: Focus cards and recipient eligibility.

The finalizer itself is Operations' ``EventFinalizer``; ``finalize_events`` binds it to the selected source handlers, this
module's item vocabulary and ``HostEventRouting`` and is the one finalizer the writing unit runs before commit (see
``qorqut.composition.transactions``). An exception rolls back the source write and its notifications together.

Tasks and Actions are not announced here: their one discussion writer is the Operations engine
(``qorqut_operations.discussion``), which writes the thread entry, the follow state and the event with its
required/optional deliveries in the applying transaction. The captures cover every other retained item, and
an edge that touches a Task or an Action is announced by the engine operation that wrote it. The one exception is the
Focus edit of a Task's card: it announces through that same writer (``emit_event``)."""
import json

from qorqut.agents.global_scope import active_global, reaches_project
from qorqut.composition.capture import CAPTURED as FEED_ONLY
from qorqut.extensions import NO_SOURCES
from qorqut.signoffs.execution import outcome_text
from qorqut_operations.discussion import emit_event
from qorqut_operations.inbox import EventFinalizer
from qorqut_operations.inbox.events import assigned, row_for, source_summary

ITEM_TYPES = {'signoffs': 'signoff', 'documents': 'material',
              'data_tables': 'table',
              'agent_profiles': 'agent', 'context_entities': 'entity', 'principals': 'person'}


FOCUS_FIELD_LABELS = {'display_name': 'name', 'reason': 'reason', 'requested_response': 'requested action',
                      'blocker': 'blocker flag', 'urgent': 'urgent flag', 'references': 'references',
                      'title': 'title', 'target': 'opening link'}
FOCUS_SOURCE_TABLES = {'signoff': 'signoffs'}


def focus_reader(uow, agent):
    """Whether the agent currently passes the Focus board's own reader gate (the active configured coordinator)."""
    from qorqut.management.identity import configured_ordubashy
    return bool(agent) and agent == configured_ordubashy(uow)


def focus_edit_targets(uow, data, actor):
    """Route an owner's presentation edit to its conversation binding, without card prose."""
    card = uow.connection.execute('SELECT * FROM focus_cards WHERE id=?', (data['card_id'],)).fetchone()
    if card is None: return []
    installation = uow.repository('installation').get('service')
    coordinator = installation['management_coordinator_id'] if installation else None
    fields, until = data['fields'], data.get('deferred_until')
    types, parts = [], []
    if 'deferred_until' in fields:
        types.append('focus_snoozed' if until else 'focus_resumed')
        parts.append('snoozed Focus until ' + until if until else 'resumed Focus')
    changed = [FOCUS_FIELD_LABELS[f] for f in fields if f != 'deferred_until']
    if changed:
        types.append('focus_edited')
        parts.append('edited Focus ' + ', '.join(changed))
    binding = json.loads(card['source_json'] or 'null') or json.loads(card['context_json'] or 'null')
    recipients = {coordinator} if coordinator else set()
    if binding and binding['type'] == 'task':
        # A Task's events have one writer, the Operations discussion: the coordinator and the assignees are its
        # required recipients, exactly as for a change to the Task itself.
        task = uow.connection.execute('SELECT * FROM tasks WHERE project_id IS ? AND id=?',
                                      (binding['project_id'], binding['id'])).fetchone()
        if task is not None:
            emit_event(uow, project_id=task['project_id'], source_type='tasks', source_id=task['id'],
                       source_revision=task['revision'], actor_id=actor, event_type=','.join(types),
                       summary='Owner ' + ' and '.join(parts) + ': ' + source_summary(dict(task), 'tasks'),
                       required=recipients | assigned(uow, task['project_id'], 'task', task['id']))
            return []
    table = FOCUS_SOURCE_TABLES.get(binding['type']) if binding else None
    record = row_for(uow, table, binding['project_id'], binding['id']) if table else None
    if record:
        # The canonical source row keeps its own revision and read authorization.
        if table == 'signoffs' and record.get('proposer_agent_id'):
            recipients.add(record['proposer_agent_id'])
        title = source_summary(record, table)
    else:
        table = 'focus_cards'
        reference = json.loads(card['reference_json'] or 'null') if not binding else None
        if reference and focus_reader(uow, card['created_by']): recipients.add(card['created_by'])
        record = {**dict(card), 'title': reference['title'] if reference else 'Focus card'}
        title = record['title']
    record = {**record, 'focus_summary': ('Owner ' + ' and '.join(parts) + ': ' + title)[:500]}
    return [(table, record, actor, kind, set(recipients)) for kind in types]


def decoded(row):
    """A Signoff row with its JSON columns as values: a capture holds them as text, a repository read already as values."""
    return {key: json.loads(value) if key.endswith('_json') and isinstance(value, str) else value for key, value in row.items()}


class HostEventRouting:
    """The host's slices of the one event finalizer, each called at the point the finalizer always made it."""

    def begin_batch(self, uow):
        """Whether the Focus board exists in this store."""
        return bool(uow.connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='focus_cards'").fetchone())

    def coalesced_creation(self, capture):
        return False

    def responsible(self, uow, capture):
        return True

    def early_targets(self, uow, capture, data):
        if capture['source_type'] == 'focus_edits':
            return focus_edit_targets(uow, data, capture['actor_id'])
        return None

    def additional_targets(self, uow, capture, data, project, actor):
        table = capture['source_type']
        if table == 'focus_notes':
            card = uow.connection.execute('SELECT * FROM focus_cards WHERE id=?', (data['card_id'],)).fetchone()
            installation = uow.repository('installation').get('service')
            recipients = {installation['management_coordinator_id']} if installation and installation['management_coordinator_id'] else set()
            record = {**dict(card), 'title': json.loads(card['reference_json'])['title']} if card else None
            return [('focus_cards', record, data['created_by'], 'note_added', recipients)] if record else []
        if table == 'signoff_notes':
            record = row_for(uow, 'signoffs', project, data['signoff_id'])
            installation = uow.repository('installation').get('service')
            recipients = {record.get('proposer_agent_id'), installation['management_coordinator_id'] if installation else None} if record else set()
            recipients.discard(None)
            return [('signoffs', record, data['created_by'], 'note_added', recipients)] if record else []
        return None

    def terminal_signoff(self, data, before, after, terminal):
        # An approval that only queues a job has no outcome yet: that comes with the end of the job, or with the later
        # durable external receipt of a platform action. Setup failures still notify.
        if after.get('state') == 'applied' and (data.get('category') == 'platform_action'
                or ((decoded(after).get('apply_result_json') or {}).get('data') or {}).get('job_id')):
            return False
        # A proposal the owner changed (``signoffs.amend``) ends as superseded by its replacement in the same step. The
        # replacement goes to the same proposer and carries what happens next, so the ended one is no outcome of its own.
        # (The capture holds no ``superseded_by_id``; the error code ``superseded`` is written only by that replacement.)
        error = after.get('error_json')
        error = json.loads(error) if isinstance(error, str) else error
        if after.get('state') == 'conflicted' and before.get('state') != 'conflicted' and (error or {}).get('code') == 'superseded':
            return False
        return terminal

    def augment_direct(self, uow, capture, project, record, direct, responsible):
        return None

    def presentation(self, capture):
        return capture['source_type'] == 'focus_edits'

    def augment_recipients(self, uow, project, table, identity, change, recipients, batch):
        actor = change['actor']
        installation = uow.repository('installation').get('service')
        if table == 'signoffs':
            # Every canonical owner input reaches the current coordinator through this
            # same inbox event, even when its card has no Focus/source subscription.
            if change.get('submission_id') and installation and installation['management_coordinator_id']:
                recipients.add(installation['management_coordinator_id'])
            links = uow.connection.execute("SELECT source_id,source_project_id FROM signoff_source_links WHERE signoff_id=? AND source_type='task'", (identity,)).fetchall()
            for link in links:
                recipients.update(assigned(uow, link['source_project_id'], 'task', link['source_id']))
                task = uow.connection.execute('SELECT worker_ids_json FROM tasks WHERE project_id IS ? AND id=?',
                    (link['source_project_id'], link['source_id'])).fetchone()
                if task:
                    recipients.update(json.loads(task['worker_ids_json']))
            if links and installation and installation['management_coordinator_id']:
                recipients.add(installation['management_coordinator_id'])
        if (batch and installation and actor == installation['owner_principal_id'] and installation['management_coordinator_id']
                and table == 'signoffs'):
            kind = ITEM_TYPES[table]
            focused = uow.connection.execute('''SELECT 1 FROM focus_cards f
                WHERE (json_extract(source_json,'$.type')=? AND json_extract(source_json,'$.id')=? AND json_extract(source_json,'$.project_id') IS ?)
                OR (json_extract(context_json,'$.type')=? AND json_extract(context_json,'$.id')=? AND json_extract(context_json,'$.project_id') IS ?)
                OR EXISTS (SELECT 1 FROM json_each(f.references_json) r WHERE json_extract(r.value,'$.type')=?
                    AND json_extract(r.value,'$.id')=? AND json_extract(r.value,'$.project_id') IS ?) LIMIT 1''',
                (kind, identity, project) * 3).fetchone()
            if focused: recipients.add(installation['management_coordinator_id'])
        return None

    def recipient_allowed(self, uow, agent, project, table, guard):
        # Only active supported globals receive deliveries.
        profile = active_global(uow.connection, agent)
        if profile is None: return False
        if project is None:
            allowed = bool(profile['scope'].get('global_capabilities'))
        else:
            # Derived access: every active project, no agent membership row.
            allowed = reaches_project(uow.connection, agent, project)
        return bool(allowed)

    def presentation_summary(self, record):
        came = outcome_text(decoded(record)) if 'apply_result_json' in record else None
        return f"{source_summary(record, 'signoffs')}: {came}" if came else record.get('focus_summary')


def finalize_events(uow, sources=NO_SOURCES):
    EventFinalizer(sources=sources, item_types=ITEM_TYPES, feed_only=FEED_ONLY, host=HostEventRouting()).finalize(uow)
