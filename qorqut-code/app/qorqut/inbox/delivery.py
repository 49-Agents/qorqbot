from types import SimpleNamespace

from qorqut_operations.application import Application
from qorqut_operations.application.plans import timestamp
from qorqut_operations.contracts import OperationResult, new_id
from qorqut_operations.inbox.intake import owner_record
from qorqut_operations.inbox_nudges import state as nudge_state
from qorqut_operations.records import public_ids
from qorqut_operations.records.public_inputs import INBOX_EVENT_KIND

from qorqut.inbox.events import ITEM_TYPES
from qorqut.inbox.service import HostInbox


def _items(value):
    data = value.get('data')
    return data['items'] if isinstance(data, dict) and isinstance(data.get('items'), list) else None


def _owner_note(uow, public_id):
    identity = public_ids.resolve(uow.connection, public_id)
    if not identity or identity[0] != 'inbox_event':
        return None
    row = uow.connection.execute('SELECT * FROM inbox_events WHERE id=?', (identity[1],)).fetchone()
    if not row:
        return None
    record = owner_record(SimpleNamespace(item_types=ITEM_TYPES, host=HostInbox(None)), row, uow)
    return next((note['text'] for note in (record or {}).get('notes', []) if isinstance(note.get('text'), str)), None)


def _compact(uow, agent, conversation, item):
    held = uow.connection.execute(
        'SELECT source_version,state,delivered_at FROM inbox_conversation_deliveries '
        'WHERE agent_id=? AND conversation_id=? AND event_id=?', (agent, conversation, str(item['id']))).fetchone()
    if not held or held['source_version'] != item.get('source_version') or held['state'] != item['status']:
        return item
    short = {key: item[key] for key in ('id', 'kind', 'source_id', 'source_version', 'status') if key in item}
    short['unchanged_since'] = held['delivered_at']
    if item.get('owner_note') or item.get('kind') == 'owner_thread':
        note = _owner_note(uow, str(item['id']))
        if note is not None:
            short['owner_note'] = ' '.join(note[:80].splitlines())
    return short


class InboxDelivery:
    def __init__(self, runtime):
        self.database = runtime.database

    def announced(self, visibility, agent, conversation, events):
        """A notice's rows: what ``inbox_list`` would answer now if exactly ``events`` were pending."""
        from qorqut.transport.mcp import named_result
        from qorqut.transport.mcp_presentation import present
        with self.database.read() as uow:
            result = OperationResult.ok({'items': visibility.rows(uow, agent, events)}).to_dict()
        value = self.page(agent, conversation, present('inbox_list', result, 'compact'))
        return named_result(self.database, 'inbox_list', value, new_id())

    def page(self, agent, conversation, value):
        """``value`` with every row this conversation already holds unchanged cut to a pointer."""
        items = _items(value)
        if not conversation or items is None:
            return value
        with self.database.read() as uow:
            items = [_compact(uow, agent, conversation, item) for item in items]
        return {**value, 'data': {**value['data'], 'items': items}}

    def record(self, agent, conversation, value, attempt=None):
        items = _items(value)
        if not conversation or items is None or value.get('result_cut'):
            return
        now = timestamp()
        with self.database.transaction() as uow:
            Application.ensure_writes_open(uow)
            # The session ended without reading it, and ``forget`` has run already.
            if attempt and nudge_state.ended_unread(uow, attempt):
                return
            for item in items:
                if 'unchanged_since' not in item:
                    uow.connection.execute(
                        'INSERT INTO inbox_conversation_deliveries'
                        '(agent_id,conversation_id,event_id,source_version,state,delivered_at) '
                        'VALUES(?,?,?,?,?,?) ON CONFLICT(agent_id,conversation_id,event_id) DO UPDATE SET '
                        'source_version=excluded.source_version,state=excluded.state,delivered_at=excluded.delivered_at',
                        (agent, conversation, str(item['id']), item.get('source_version'), item['status'], now))

    @staticmethod
    def forget(uow, agent, conversation, attempt):
        """The notice of ``attempt`` never arrived: its events are shown whole again."""
        uow.connection.execute(
            'DELETE FROM inbox_conversation_deliveries WHERE agent_id=? AND conversation_id=? AND event_id IN '
            '(SELECT p.id FROM inbox_nudge_attempts a, json_each(a.event_ids_json) e '
            'JOIN public_ids p ON p.kind=? AND p.target=CAST(e.value AS TEXT) WHERE a.id=?)',
            (agent, conversation, INBOX_EVENT_KIND, attempt))
