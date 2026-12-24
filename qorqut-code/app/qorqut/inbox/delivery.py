"""Compact inbox entries already shown in this agent conversation."""
from qorqut_operations.application import Application
from qorqut_operations.application.plans import timestamp
from qorqut_operations.inbox.intake import owner_record
from qorqut_operations.records import public_ids
from qorqut.inbox.events import ITEM_TYPES
from qorqut.inbox.service import HostInbox
from types import SimpleNamespace


class InboxDelivery:
    def __init__(self, runtime):
        self.database = runtime.database

    def page(self, agent, conversation, value):
        data = value.get('data')
        if not conversation or not isinstance(data, dict) or not isinstance(data.get('items'), list):
            return value
        items = []
        with self.database.read() as uow:
            for item in data['items']:
                held = uow.connection.execute(
                    'SELECT source_version,state,delivered_at FROM inbox_conversation_deliveries '
                    'WHERE agent_id=? AND conversation_id=? AND event_id=?',
                    (agent, conversation, str(item['id']))).fetchone()
                if held and held['source_version'] == item.get('source_version') and held['state'] == item['status']:
                    short = {key: item[key] for key in ('id', 'kind', 'source_id', 'source_version', 'status') if key in item}
                    short['unchanged_since'] = held['delivered_at']
                    if item.get('owner_note') or item.get('kind') == 'owner_thread':
                        identity = public_ids.resolve(uow.connection, str(item['id']))
                        row = (uow.connection.execute('SELECT * FROM inbox_events WHERE id=?', (identity[1],)).fetchone()
                               if identity and identity[0] == 'inbox_event' else None)
                        service = SimpleNamespace(item_types=ITEM_TYPES, host=HostInbox(None))
                        record = owner_record(service, row, uow) if row else None
                        note = next((note.get('text') for note in (record or {}).get('notes', [])
                                     if isinstance(note.get('text'), str)), None)
                        if isinstance(note, str):
                            short['owner_note'] = ' '.join(note[:80].splitlines())
                    items.append(short)
                else:
                    items.append(item)
        return {**value, 'data': {**data, 'items': items}}

    def record(self, agent, conversation, value):
        data = value.get('data')
        if not conversation or not isinstance(data, dict) or not isinstance(data.get('items'), list) or value.get('result_cut'):
            return
        now = timestamp()
        with self.database.transaction() as uow:
            Application.ensure_writes_open(uow)
            for item in data['items']:
                if 'unchanged_since' in item:
                    continue
                uow.connection.execute(
                    'INSERT INTO inbox_conversation_deliveries(agent_id,conversation_id,event_id,source_version,state,delivered_at) '
                    'VALUES(?,?,?,?,?,?) ON CONFLICT(agent_id,conversation_id,event_id) DO UPDATE SET '
                    'source_version=excluded.source_version,state=excluded.state,delivered_at=excluded.delivered_at',
                    (agent, conversation, str(item['id']), item.get('source_version'), item['status'], now))
