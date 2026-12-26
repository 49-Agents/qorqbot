"""One Task of the owner's dashboard with everything its page opens with, in one read: each part is the whole answer of the
operation it stands for, a refusal included."""
import logging

from qorqut.owner_work import owner_projects, times
from qorqut_operations.contracts import DomainError, OperationResult
from qorqut_operations.records.locate import marks

logger = logging.getLogger(__name__)

# The kinds of records that are shown from the database alone. Any other, such as a document or what an extension adds, may be
# read from a file, and nothing counts the changes of files.
STORED_KINDS = ('task', 'project', 'signoff', 'table', 'agent')


def task_view(runtime, principal_id, task_id, slug, request_id):
    """``(the parts, whether a tag may stand for them)``; ``slug`` is '' for Global."""
    with runtime.database.read() as uow:
        project_id = None
        if slug:
            project_id = next((identity for identity, row in owner_projects(uow, principal_id).items() if row['slug'] == slug), None)
            if project_id is None:
                raise DomainError('not_found', 'Project is not available to this principal')

        def context(project_id):
            return runtime.policy.context_for(principal_id, project_id=project_id, review_project_id=project_id, uow=uow,
                                              request_id=request_id)

        def part(ctx, operation, arguments):
            try:
                return runtime.application.read_within(ctx, operation, arguments, uow).to_dict()
            except Exception:
                logger.exception('A part of the Task view could not be read: %s', operation)
                return OperationResult.failure(DomainError('internal_error', 'This part could not be read'), request_id=request_id).to_dict()

        everywhere, item, scope = context(None), {'type': 'task', 'id': task_id}, {} if project_id else {'scope': 'global'}
        here = context(project_id) if project_id else everywhere
        parts = {
            'task': part(here, 'tasks_get', {'task_id': task_id}),
            'timeline': part(everywhere, 'timeline_view', {
                'scope': 'global', 'item': {**item, 'project_id': project_id}, 'history': True, 'newest': True, 'limit': 50}),
            'related': part(here, 'relationships_list', {
                **scope, 'item': item, 'direction': 'both', 'include_archived': False, 'limit': 50}),
            'assignees': part(here, 'assignees_list', scope),
            'record_types': None}
        task = (parts['task'].get('data') or {}).get('task') or {}
        if task.get('record_type'):
            parts['record_types'] = part(everywhere, 'tasks_config_get', {'scope': 'global'})
        # Record types come from the files of extensions, and what failed may work again without a write.
        settled = parts['record_types'] is None and all(answer['status'] == 'ok' for answer in parts.values() if answer)
        return parts, settled and not shows_files(uow, task['id'])


def shows_files(uow, task_id):
    """Whether a record related to the Task in any scope, or named in a comment on it, may be shown from a file."""
    kinds = marks(STORED_KINDS)

    def of_scopes(table, item, kind, joined=''):
        return (f"SELECT 1 FROM (SELECT NULL AS id UNION ALL SELECT id FROM projects) p JOIN {table} r ON r.project_id IS p.id "
                f"AND r.{item}_type='task' AND r.{item}_id=? {joined} WHERE {kind} NOT IN {kinds}")
    person = " AND NOT (r.{0}_type='person' AND r.{0}_id IN (SELECT id FROM principals))"
    return uow.connection.execute(' UNION ALL '.join((
        of_scopes('relationships', 'from', 'r.to_type') + person.format('to'),
        of_scopes('relationships', 'to', 'r.from_type') + person.format('from'),
        of_scopes('thread_messages', 'item', "coalesce(json_extract(named.value,'$.type'),'')", 'JOIN json_each(r.refs_json) named'))) + ' LIMIT 1',
        (task_id, *STORED_KINDS) * 3).fetchone() is not None


def version(runtime, changes, principal_id):
    """Every write of the database, since the parts show records of any kind, and the time; read it before the parts."""
    written = changes.database_version()
    with runtime.database.read() as uow:
        return {'written': written, 'times': times(uow), 'owner': principal_id}
