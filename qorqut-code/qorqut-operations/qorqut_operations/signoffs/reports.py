"""The Task a read-and-acknowledge report belongs to.

A report is a Signoff (``category='input_request'``, ``form.kind='acknowledge'``) that may name the Task it reports on;
one Task may hold many reports, and a report that is about no Task names none. This association is *not* ``signoff_source_links``: a
source link says a Task or record waits on the owner's input and drives Needs-your-input, so a report never has one.
The report link only says which Task a document belongs to; it never changes the Task, its status or the Signoff.

Scope rule: a report may name any Task its caller may read, whatever the report's own scope is, and it stays where its
caller posted it. The Task's own read decides what the link may name: the caller must be allowed to read that Task in the
Task's own scope. The project a caller states is only a hint -- the id names the Task -- so a caller never has to guess
where a Task is, and the link then follows its Task when the Task is moved to another project (the report itself stays
where it was posted). A report with no Task has no row and reads ``report_task: null``.
"""
from qorqut_operations.application.plans import UUID, schema
from qorqut_operations.contracts import DomainError
from qorqut_operations.records.locate import ScopeReach
from qorqut_operations.records.references import _bound
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

TABLE = 'signoff_report_tasks'
REPORT_TASK = schema({'id': {'type': 'string', 'minLength': 1, 'maxLength': 300},
    'project_id': {'anyOf': [UUID, {'type': 'null'}]}}, ('id',))
SCHEMA = (
    '''CREATE TABLE signoff_report_tasks (
 signoff_id TEXT PRIMARY KEY REFERENCES signoffs(id),
 task_id TEXT NOT NULL CHECK(length(task_id) BETWEEN 1 AND 300),
 task_project_id TEXT REFERENCES projects(id),
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL
)''',
    'CREATE INDEX signoff_report_tasks_task ON signoff_report_tasks(task_id,task_project_id)',
    # Reuse the Signoff clock: attaching or moving a report's Task is a change a Signoff reader must see.
    *('CREATE TRIGGER signoff_report_tasks_' + event + ' AFTER ' + event.upper() + ' ON signoff_report_tasks '
      "BEGIN UPDATE change_sequences SET value=value+1 WHERE name='signoffs'; END" for event in ('insert', 'delete', 'update')),
)


def storage_contribution():
    return StorageContribution('signoff-report-tasks', {TABLE: TableSpec(('signoff_id',))}, schema=SCHEMA)


class ReportTasks:
    def __init__(self, service):
        self.service = service

    def check(self, ctx, task, uow):
        """Refuse a Task the caller may not read; return the one its id names as ``{'id', 'project_id'}``.

        ``ctx`` is the caller's own context, so the report's scope never decides which Task it may name. A stated
        ``project_id`` is only a hint: a Task found by its id alone is the one this report links."""
        identity, stated = task['id'], task.get('project_id')
        places = self.places(ctx, identity, uow)
        chosen = [row for row in places if row['project_id'] == stated]
        if not chosen and len(places) == 1:
            chosen = places
        if not chosen:
            raise self.unresolved(identity, places)
        return {'id': chosen[0]['id'], 'project_id': chosen[0]['project_id']}

    def places(self, ctx, identity, uow):
        """Every non-archived Task with this id that the caller may read, with the project that holds it named."""
        rows = uow.connection.execute('SELECT t.id, t.project_id, p.name, p.slug FROM tasks t '
            'LEFT JOIN projects p ON p.id=t.project_id WHERE t.id=? AND t.archived=0 '
            'ORDER BY t.project_id IS NOT NULL, t.project_id', (identity,)).fetchall()
        return [dict(row) for row in rows if self.readable(ctx, row['project_id'], uow)]

    def readable(self, ctx, project_id, uow):
        """Whether this caller may read Tasks in that scope, as any cross-scope reference decides it
        (``records.references``): the scope is active and in its reach -- the one scope an owner session or a delegated
        worker is bound to -- and its ``tasks_get`` authority is allowed there."""
        if ctx is None:
            return False
        bound, only = _bound(self.service.app, ctx, uow)
        if bound and project_id != only:
            return False
        return ScopeReach(self.service.app, ctx, uow, 'tasks_get').can_read(project_id)

    @staticmethod
    def unresolved(identity, places):
        """The refusal for a Task id that names none the caller may read, or more than one: it names the ones it may choose."""
        if not places:
            return DomainError('validation_error', 'That Task does not exist or you may not read it; name an existing Task you may read')
        named = ', '.join(sorted(f'project {row["project_id"]} ({row["name"] or row["slug"]})' if row['project_id']
                                 else 'Global' for row in places))
        return DomainError('validation_error', f'The Task id {identity} names more than one Task you may read: {named}. '
            'Name the one you mean with report_task.project_id')

    def find(self, signoff_id, uow):
        row = uow.connection.execute(f'SELECT * FROM {TABLE} WHERE signoff_id=?', (signoff_id,)).fetchone()
        return dict(row) if row else None

    def link(self, ctx, signoff_id, task, uow):
        uow.connection.execute(f'INSERT INTO {TABLE}(signoff_id,task_id,task_project_id,created_by,created_at) VALUES(?,?,?,?,?)',
            (signoff_id, task['id'], task['project_id'], ctx.principal_id, self.service.clock()))

    def view(self, ctx, row, uow):
        """``{type, id, project_id, title}`` of a report's Task; None for a report without one.

        The Task is named wherever it is, whatever the report's own scope. Its title is shown to a reader who may read
        that Task where it is now, and left out for one who may not, whose own Task read decides who may open it."""
        link = self.find(row['id'], uow)
        if not link:
            return None
        title = None
        if self.shown(ctx, row, link, uow):
            task = uow.connection.execute('SELECT title FROM tasks WHERE project_id IS ? AND id=?',
                (link['task_project_id'], link['task_id'])).fetchone()
            title = task['title'] if task else None
        return {'type': 'task', 'id': link['task_id'], 'project_id': link['task_project_id'], 'title': title}

    def shown(self, ctx, row, link, uow):
        """Whether this reader may see the Task's title: it may read the Task where it is now. A delivery path that knows
        no reader (``ctx`` is None) keeps the title only of a Task in the report's own scope, which its readers work in."""
        if ctx is None:
            return link['task_project_id'] == row['review_project_id']
        return self.readable(ctx, link['task_project_id'], uow)
