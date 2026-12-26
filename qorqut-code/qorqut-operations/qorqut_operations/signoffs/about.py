"""The Tasks a card is about, beside the Tasks that wait on it.

A source link (``sources``) says a Task waits for the owner's answer: the Task needs input, the answer wakes it and its
workers hear of the card. An *about* link only says that a card concerns a Task. It changes no status, wakes nothing and
notifies nobody; a card may be about several Tasks, and a Task may have many cards about it.

The link names its Task by the id alone: a Task id is unique in the installation and never used again, so a moved Task
keeps its links and its project is read from the Task itself. Whoever names a Task must be able to read it where it is
now, as for the Task of a report (``reports.ReportTasks``).
"""
import json
import re

from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.records import public_ids
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec
from qorqut_operations.tasks.types import attributes

TABLE = 'signoff_about_tasks'
SOURCES = 'signoff_source_links'
REPORTS = 'signoff_report_tasks'
SCHEMA = (
    '''CREATE TABLE signoff_about_tasks (
 id TEXT PRIMARY KEY CHECK(length(id)=36),
 signoff_id TEXT NOT NULL REFERENCES signoffs(id),
 task_id TEXT NOT NULL CHECK(length(task_id) BETWEEN 1 AND 300),
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 UNIQUE(signoff_id,task_id)
)''',
    'CREATE INDEX signoff_about_tasks_task ON signoff_about_tasks(task_id)',
    # Reuse the Signoff clock: a card that gains or loses a Task is a change a Signoff reader must see.
    *('CREATE TRIGGER signoff_about_tasks_' + event + ' AFTER ' + event.upper() + ' ON signoff_about_tasks '
      "BEGIN UPDATE change_sequences SET value=value+1 WHERE name='signoffs'; END" for event in ('insert', 'delete', 'update')),
)
# Every card and Task of a link, whatever its kind.
LINKED = {SOURCES: "SELECT signoff_id,source_id AS task_id FROM signoff_source_links WHERE source_type='task'",
          TABLE: 'SELECT signoff_id,task_id FROM signoff_about_tasks',
          REPORTS: 'SELECT signoff_id,task_id FROM signoff_report_tasks'}
# Where a card's preview names whom it reaches: the fields of an address or chat, and of a chat's name.
ADDRESS_FIELDS = ('to', 'cc', 'bcc', 'chat_id', 'conversation_id', 'people_invited')
NAME_FIELDS = ('chat_name', 'conversation_name')
NO_NAME = '(not available)'
# Arguments by which a call names a Task of its own.
TASK_ARGUMENTS = ('task_id', 'task_ids', 'task', 'tasks', 'report_task')
# The Tasks a card that names none is offered; the rest are counted.
OFFERED = 3


def storage_contribution():
    return StorageContribution('signoff-about-tasks', {TABLE: TableSpec(('id',))}, schema=SCHEMA)


def recipients(preview):
    """``(addresses, names)`` of those a card reaches, as its preview shows them; the sender's own address is none."""
    addresses, names, own = set(), [], set()
    for change in preview.get('changes') or ():
        for field in change.get('fields') or ():
            path, value = field.get('path'), field.get('after')
            values = value if isinstance(value, list) else value.split(',') if isinstance(value, str) else []
            values = {text.strip().casefold() for text in values if isinstance(text, str) and text.strip()}
            if path in ADDRESS_FIELDS:
                addresses |= values
            elif path == 'from_address':
                own |= values
            elif path in NAME_FIELDS and isinstance(value, str) and value != NO_NAME:
                # A chat is written in a Task without the emoji and brackets around its name.
                name = re.sub(r'^\W+|\W+$', '', value)
                if name:
                    names.append(name)
    return addresses - own, names


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, dict)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


class AboutTasks:
    def __init__(self, service):
        self.service = service

    def installed(self, uow, table=TABLE):
        return table in uow.database.assembly.tables

    def tasks(self, ctx, given, uow):
        """The ids of the Tasks ``given`` names, each one once. A Task the caller may not read, an archived one and an id
        that names none are refused alike."""
        found = []
        for value in given:
            named = public_ids.resolve(uow.connection, value)
            places = self.service.reports.places(ctx, named[1] if named and named[0] == 'task' else value, uow)
            if not places:
                raise DomainError('validation_error', f'about_tasks: Task {value} does not exist, is archived or you may not '
                                                      'read it; give [] for no Task')
            found.append(places[0]['id'])
        return list(dict.fromkeys(found))

    def find(self, signoff_id, task_id, uow):
        row = uow.connection.execute(f'SELECT * FROM {TABLE} WHERE signoff_id=? AND task_id=?', (signoff_id, task_id)).fetchone()
        return dict(row) if row else None

    def link(self, ctx, signoff_id, task_id, uow, *, link_id=None):
        existing = self.find(signoff_id, task_id, uow)
        if existing:
            return existing
        uow.connection.execute(f'INSERT INTO {TABLE}(id,signoff_id,task_id,created_by,created_at) VALUES(?,?,?,?,?)',
                               (link_id or new_id(), signoff_id, task_id, ctx.principal_id, self.service.clock()))
        return self.find(signoff_id, task_id, uow)

    def link_card(self, ctx, operation, result, given, uow):
        """Link the card a call raised (or found raised already) to the Tasks it named; a call without a card links none."""
        if result.status != 'signoff_required' and operation != 'signoffs_input_create':
            return
        card = result.signoff or (result.data or {}).get('signoff')
        if card:
            for task_id in self.tasks(ctx, given, uow):
                self.link(ctx, card['id'], task_id, uow)

    def carry(self, ctx, old, new, uow):
        """The owner's edit replaced the card ``old`` by ``new``: every Task link goes with it, waiting and about. A card
        its agent replaces is not carried: the agent links it as it means to."""
        for table, columns in ((SOURCES, 'source_type,source_id,source_project_id,source_namespace'), (TABLE, 'task_id')):
            if not self.installed(uow, table):
                continue
            for row in uow.connection.execute(f'SELECT {columns},created_by FROM {table} WHERE signoff_id=?', (old,)).fetchall():
                values = {'id': new_id(), 'signoff_id': new, **dict(row), 'created_at': self.service.clock()}
                uow.connection.execute(f'INSERT INTO {table}({",".join(values)}) VALUES({",".join("?" * len(values))})',
                                       list(values.values()))

    def linked(self, signoff_id, uow, *, tables=(SOURCES, TABLE, REPORTS)):
        """The ids of the Tasks this card is linked to."""
        return self.linked_cards([signoff_id], uow, tables=tables).get(signoff_id, [])

    def linked_cards(self, signoff_ids, uow, *, tables=(SOURCES, TABLE, REPORTS)):
        """``{signoff id: ids of the Tasks it is linked to}`` of many cards in one query; a card without a Task is absent."""
        queries = [f'SELECT signoff_id,task_id FROM ({LINKED[table]}) WHERE signoff_id IN (SELECT value FROM json_each(?))'
                   for table in tables if self.installed(uow, table)]
        if not queries:
            return {}
        found = {}
        for card, task in uow.connection.execute(' UNION '.join(queries), [json.dumps(list(signoff_ids))] * len(queries)):
            found.setdefault(card, []).append(task)
        return found

    def standing(self, ctx, signoff_id, uow):
        """Where each Task stands that a card waits on or is about, for a reader who may read it: its id and title, and its
        status line and next step where it has them."""
        found = []
        for identity in self.linked(signoff_id, uow, tables=(SOURCES, TABLE)):
            for place in self.service.reports.places(ctx, identity, uow):
                task = uow.repository('tasks', project_id=place['project_id']).get(identity)
                lines = attributes(task)
                found.append({'id': public_ids.registered(uow.connection, identity, 'task') or identity, 'title': task['title'],
                              **{name: lines[name] for name in ('status_line', 'next_step') if lines[name]}})
        return found

    def unnamed(self, ctx, signoff_id, arguments, uow):
        """The line about a card that names no Task, or None for one that names one. It offers the open Tasks that hold a
        card to the same recipient or name that chat or address, and never links by itself."""
        card = uow.connection.execute('SELECT preview_json FROM signoffs WHERE id=?', (signoff_id,)).fetchone()
        if card is None or not self.installed(uow):
            return None
        preview = json.loads(card['preview_json'])
        named = (any(arguments.get(name) for name in TASK_ARGUMENTS)
                 or any((arguments.get(name) or {}).get('type') == 'task' for name in ('source', 'item')
                        if isinstance(arguments.get(name), dict))
                 or any(resource.get('resource_type') == 'tasks' for resource in preview.get('resources') or ()))
        if named or self.linked(signoff_id, uow):
            return None
        addresses, names = recipients(preview)
        offered = self.offers(ctx, signoff_id, addresses, names, uow)
        if not offered:
            return ('This card names no Task: give about_tasks ([] for none), or add one with signoffs_source_link '
                    'kind=about.')
        shown = '; '.join(f'{public_ids.registered(uow.connection, task["id"], "task") or task["id"]} “{task["title"]}”'
                          for task in offered[:OFFERED])
        more = len(offered) - OFFERED
        if more > 0:
            shown += f' (and {more} more: tasks_list search="{(names or sorted(addresses))[0]}")'
        return (f'This card names no Task. Open Tasks for this recipient: {shown}. Add one with signoffs_source_link '
                'kind=about; about_tasks=[] says there is none.')

    def offers(self, ctx, signoff_id, addresses, names, uow):
        """The open Tasks the caller may read that go with these recipients: first those with a card to one of them, newest
        card first, then those whose title or fields name a chat or an address, latest change first."""
        if not addresses and not names:
            return []
        rows = {}
        if addresses:
            tables = [LINKED[table] for table in LINKED if self.installed(uow, table)]
            wanted = ' OR '.join('instr(lower(s.preview_json),?)>0' for _ in addresses)
            found = uow.connection.execute(
                'SELECT l.task_id,l.signoff_id,s.review_project_id,s.preview_json FROM (' + ' UNION '.join(tables) + ') l '
                "JOIN tasks t ON t.id=l.task_id AND t.archived=0 AND t.status NOT IN ('done','cancelled') "
                f'JOIN signoffs s ON s.id=l.signoff_id WHERE s.id<>? AND ({wanted}) ORDER BY s.created_at DESC,l.task_id',
                [signoff_id, *addresses]).fetchall()
            same = [row for row in found if recipients(json.loads(row['preview_json']))[0] & addresses]
            # A card the caller may not read says nothing to it, also not which Task it was for.
            readable = self.service.sources.readable(ctx, same, uow)
            rows.update(dict.fromkeys(row['task_id'] for row in same if row['signoff_id'] in readable))
        words = [re.compile(rf'(?<!\w){re.escape(word.casefold())}(?!\w)') for word in (*names, *addresses)]
        for task in uow.connection.execute("SELECT id,title,fields_json FROM tasks WHERE archived=0 AND status NOT IN "
                                           "('done','cancelled') ORDER BY updated_at DESC,id"):
            text = '\n'.join((task['title'], *_strings(json.loads(task['fields_json'])))).casefold()
            if any(word.search(text) for word in words):
                rows.setdefault(task['id'])
        offered, readable = [], {}
        for identity in rows:
            task = uow.connection.execute('SELECT project_id,title FROM tasks WHERE id=?', (identity,)).fetchone()
            if task['project_id'] not in readable:
                readable[task['project_id']] = self.service.reports.readable(ctx, task['project_id'], uow)
            if readable[task['project_id']]:
                offered.append({'id': identity, 'title': task['title']})
        return offered
