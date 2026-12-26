"""The open Tasks and the Routines of Global and of every project of the owner, in one read: the rows and the refusals of
``tasks_list`` and of the routines routes, scope by scope."""
from datetime import datetime
import logging

from qorqut_operations.application.plans import timestamp
from qorqut_operations.contracts import DomainError, OperationResult, plain, utc_text
from qorqut_operations.project_lifecycle import owner_project_ids
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.tasks import lifecycle

logger = logging.getLogger(__name__)

OPEN_TASKS = {'parent_id': None, 'snooze_filter': 'all', 'include_closed': False, 'limit': 100}
SCRIPTS = {'kind': 'script'}
# What is read of one scope today: the pages of the Tasks screen (readTasks in js/agent-work.js), and those of ``Compatibility.collection``.
MOST_TASKS, MOST_SCRIPTS = 1000, 20000

# Every table the rows and their access checks read, but ``change_sequences``, which moves with much else: ``version`` takes the
# one number read of it. A test runs the read under SQLite's authorizer and fails when it reads a table that is not named here.
TABLES = frozenset({
    'tasks', 'relationships', 'tags', 'item_tags', 'thread_follows', 'thread_messages', 'task_outcomes', 'task_outcome_evidence',
    'project_configs', 'signoffs', 'signoff_source_links', 'schedules', 'routines',
    'installation', 'principals', 'agent_profiles', 'sessions', 'projects',
})


def watch(changes):
    """Count the writes of these tables one by one; the service does this at start, before it serves a request."""
    changes.watch_tables(TABLES)


def owner_projects(uow, principal_id):
    """The rows of the owner's active projects by id, in the order in which ``GET /project`` lists them."""
    reachable = owner_project_ids(uow.connection, principal_id)
    rows = uow.connection.execute('SELECT * FROM projects WHERE archived_at IS NULL ORDER BY slug')
    return {row['id']: row for row in rows if row['id'] in reachable}


def _part(build):
    """The rows, or why this part has none; the other parts still answer."""
    try:
        return {'status': 'ok', 'rows': build()}
    except DomainError as error:
        failed = error
    except Exception:
        logger.exception('A part of the open work could not be read')
        failed = DomainError('internal_error', 'This part could not be read')
    return {'status': 'error', 'error': plain(OperationResult.failure(failed).error)}


def work(runtime, dashboard, principal_id, slug=None):
    """``(the scopes, whether a tag may stand for them)``: what failed may work again without a write. ``slug``: one project,
    '' for Global alone, None for every scope."""
    app, scripts, views = runtime.application, {}, {}

    def rows(context, operation, arguments, most, key):
        # Each page of these lists reads the whole scope again, so all of them are one page here.
        call = app.open_read(context, operation, arguments, uow)
        return call.descriptor.read(call.context, {**call.arguments, 'limit': most}, call.options, uow)[key]

    def schedules(context):
        # Every project also lists the Global ones.
        if context.project_id not in scripts:
            scripts[context.project_id] = rows(context, 'schedules_list', SCRIPTS, MOST_SCRIPTS, 'schedules')
        return scripts[context.project_id]

    def scope(name, project_id):
        context = runtime.policy.context_for(principal_id, project_id=project_id, review_project_id=project_id, uow=uow)
        return {'project': name, 'tasks': _part(lambda: rows(context, 'tasks_list', OPEN_TASKS, MOST_TASKS, 'tasks')),
                'routines': _part(lambda: dashboard.owner_routines(context, schedules, views))}

    with runtime.database.read() as uow:
        scopes = {None: None, **{row['slug']: identity for identity, row in owner_projects(uow, principal_id).items()}}
        if slug is not None:
            if (slug or None) not in scopes:
                raise DomainError('not_found', 'Project is not available to this principal')
            scopes = {slug or None: scopes[slug or None]}
        found = [scope(*named) for named in scopes.items()]
        return {'scopes': found}, all(part['status'] == 'ok' for one in found for part in (one['tasks'], one['routines']))


def times(uow):
    """What the rows say of the time and no write moves: how many Tasks sleep, how many of those worked on lately do not stand
    still yet, and the minute while a routine without a stored next slot is shown the first one from now."""
    now = timestamp()
    lately = utc_text(datetime.fromisoformat(now) - 2 * lifecycle.STALLED_AFTER)
    asleep, = uow.connection.execute('SELECT count(*) FROM tasks WHERE snoozed_until>?', (now,)).fetchone()
    working = uow.connection.execute(
        'SELECT t.status,t.updated_at,t.fields_json FROM (SELECT NULL AS id UNION ALL SELECT id FROM projects) p JOIN tasks t '
        "ON t.project_id IS p.id WHERE t.archived=0 AND t.updated_at>? AND t.status='working'", (lately,)).fetchall()
    unplanned = uow.connection.execute(
        "SELECT 1 FROM schedules WHERE action_kind='script' AND status='active' AND next_at IS NULL LIMIT 1").fetchone()
    return {'asleep': asleep, 'moving': sum(not lifecycle.stalled(decode_row(task), now) for task in working),
            'minute': now[:16] if unplanned else None}


def version(runtime, dashboard, changes, principal_id):
    """Everything ``work`` depends on; read it before the rows."""
    versions = changes.tables_version(TABLES)
    with runtime.database.read() as uow:
        signoffs, = uow.connection.execute("SELECT value FROM change_sequences WHERE name='signoffs'").fetchone()
        return {'tables': versions, 'signoffs': signoffs, 'times': times(uow), 'owner': principal_id,
                'background': dashboard.background is not None}
