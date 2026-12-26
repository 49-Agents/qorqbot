import json

from qorqut_operations.discussion import emit_event
from qorqut_operations.inbox import EventFinalizer
from qorqut_operations.inbox.events import assigned, row_for, source_summary

from qorqut.agents.global_scope import active_global, reaches_project
from qorqut.composition.capture import CAPTURED as FEED_ONLY
from qorqut.extensions import NO_SOURCES
from qorqut.signoffs.execution import outcome_text

ITEM_TYPES = {'signoffs': 'signoff', 'documents': 'material', 'data_tables': 'table',
              'agent_profiles': 'agent', 'context_entities': 'entity', 'principals': 'person'}
FOCUS_FIELD_LABELS = {'display_name': 'name', 'reason': 'reason', 'requested_response': 'requested action',
                      'blocker': 'blocker flag', 'urgent': 'urgent flag', 'references': 'references',
                      'title': 'title', 'target': 'opening link'}
FOCUS_SOURCE_TABLES = {'signoff': 'signoffs'}


def _installation(uow):
    return uow.repository('installation').get('service')


def _coordinator(uow):
    installation = _installation(uow)
    return installation['management_coordinator_id'] if installation else None


def _focus_card(uow, identity):
    return uow.connection.execute('SELECT * FROM focus_cards WHERE id=?', (identity,)).fetchone()


def focus_edit_targets(uow, data, actor):
    card = _focus_card(uow, data['card_id'])
    if card is None:
        return []
    fields, until = data['fields'], data.get('deferred_until')
    types, parts = [], []
    if 'deferred_until' in fields:
        types.append('focus_snoozed' if until else 'focus_resumed')
        parts.append('snoozed Focus until ' + until if until else 'resumed Focus')
    changed = [FOCUS_FIELD_LABELS[field] for field in fields if field != 'deferred_until']
    if changed:
        types.append('focus_edited')
        parts.append('edited Focus ' + ', '.join(changed))
    edit = 'Owner ' + ' and '.join(parts) + ': '
    binding = json.loads(card['source_json'] or 'null') or json.loads(card['context_json'] or 'null')
    coordinator = _coordinator(uow)
    recipients = {coordinator} if coordinator else set()
    if binding and binding['type'] == 'task':
        task = uow.connection.execute('SELECT * FROM tasks WHERE project_id IS ? AND id=?',
                                      (binding['project_id'], binding['id'])).fetchone()
        if task is not None:
            emit_event(uow, project_id=task['project_id'], source_type='tasks', source_id=task['id'],
                       source_revision=task['revision'], actor_id=actor, event_type=','.join(types),
                       summary=edit + source_summary(dict(task), 'tasks'),
                       required=recipients | assigned(uow, task['project_id'], 'task', task['id']))
            return []
    table = FOCUS_SOURCE_TABLES.get(binding['type']) if binding else None
    record = row_for(uow, table, binding['project_id'], binding['id']) if table else None
    if record:
        if table == 'signoffs' and record.get('proposer_agent_id'):
            recipients.add(record['proposer_agent_id'])
        title = source_summary(record, table)
    else:
        table = 'focus_cards'
        reference = json.loads(card['reference_json'] or 'null') if not binding else None
        if reference and focus_reader(uow, card['created_by']):
            recipients.add(card['created_by'])
        record = {**dict(card), 'title': reference['title'] if reference else 'Focus card'}
        title = record['title']
    record = {**record, 'focus_summary': (edit + title)[:500]}
    return [(table, record, actor, kind, set(recipients)) for kind in types]


def focus_reader(uow, agent):
    from qorqut.management.identity import configured_ordubashy
    return bool(agent) and agent == configured_ordubashy(uow)


def decoded(row):
    """A Signoff row with ``*_json`` columns as values; a capture holds them as text."""
    return {key: json.loads(value) if key.endswith('_json') and isinstance(value, str) else value
            for key, value in row.items()}


class HostEventRouting:
    def begin_batch(self, uow):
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
        if capture['source_type'] == 'focus_notes':
            table, card = 'focus_cards', _focus_card(uow, data['card_id'])
            recipients = {_coordinator(uow)}
            record = {**dict(card), 'title': json.loads(card['reference_json'])['title']} if card else None
        elif capture['source_type'] == 'signoff_notes':
            table, record = 'signoffs', row_for(uow, 'signoffs', project, data['signoff_id'])
            recipients = {record.get('proposer_agent_id'), _coordinator(uow)} if record else set()
        else:
            return None
        recipients -= {None, ''}
        return [(table, record, data['created_by'], 'note_added', recipients)] if record else []

    def terminal_signoff(self, data, before, after, terminal):
        # A queued job or a platform action has its outcome later.
        if after.get('state') == 'applied' and (data.get('category') == 'platform_action'
                or ((decoded(after).get('apply_result_json') or {}).get('data') or {}).get('job_id')):
            return False
        # A proposal replaced by the owner's amendment (error code ``superseded``) is no outcome of its own.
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
        if table != 'signoffs':
            return None
        installation = _installation(uow)
        coordinator = installation['management_coordinator_id'] if installation else None
        # Every owner input reaches the coordinator, even without a Focus or source subscription.
        if change.get('submission_id') and coordinator:
            recipients.add(coordinator)
        links = uow.connection.execute("SELECT source_id,source_project_id FROM signoff_source_links "
                                       "WHERE signoff_id=? AND source_type='task'", (identity,)).fetchall()
        for link in links:
            recipients.update(assigned(uow, link['source_project_id'], 'task', link['source_id']))
            task = uow.connection.execute('SELECT worker_ids_json FROM tasks WHERE project_id IS ? AND id=?',
                                          (link['source_project_id'], link['source_id'])).fetchone()
            if task:
                recipients.update(json.loads(task['worker_ids_json']))
        if links and coordinator:
            recipients.add(coordinator)
        if batch and coordinator and change['actor'] == installation['owner_principal_id']:
            focused = uow.connection.execute('''SELECT 1 FROM focus_cards f
                WHERE (json_extract(source_json,'$.type')=? AND json_extract(source_json,'$.id')=? AND json_extract(source_json,'$.project_id') IS ?)
                OR (json_extract(context_json,'$.type')=? AND json_extract(context_json,'$.id')=? AND json_extract(context_json,'$.project_id') IS ?)
                OR EXISTS (SELECT 1 FROM json_each(f.references_json) r WHERE json_extract(r.value,'$.type')=?
                    AND json_extract(r.value,'$.id')=? AND json_extract(r.value,'$.project_id') IS ?) LIMIT 1''',
                (ITEM_TYPES[table], identity, project) * 3).fetchone()
            if focused:
                recipients.add(coordinator)
        return None

    def recipient_allowed(self, uow, agent, project, table, guard):
        profile = active_global(uow.connection, agent)
        if profile is None:
            return False
        if project is None:
            return bool(profile['scope'].get('global_capabilities'))
        return bool(reaches_project(uow.connection, agent, project))

    def presentation_summary(self, record):
        came = outcome_text(decoded(record)) if 'apply_result_json' in record else None
        return f"{source_summary(record, 'signoffs')}: {came}" if came else record.get('focus_summary')


def finalize_events(uow, sources=NO_SOURCES):
    EventFinalizer(sources=sources, item_types=ITEM_TYPES, feed_only=FEED_ONLY, host=HostEventRouting()).finalize(uow)
