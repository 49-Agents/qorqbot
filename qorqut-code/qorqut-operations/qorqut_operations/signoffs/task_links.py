"""Which Task an owner input may link to, and the context to reach it in.

A link is a reference in the input's own handling record. It grants no authority to act, and nothing here writes the
owner's text to the Task. Every operation that links an owner input to an existing Task resolves it with ``linked_task``.
"""
from dataclasses import dataclass, replace

from qorqut_operations.contracts import DomainError, InvocationContext, InvocationOptions
from qorqut_operations.global_agents import is_coordinator

RULE = ('a Global owner input may link to a project Task where Ordubashy is authorized; a project owner input links only '
        'to its own project or to Global')
_AUTHORIZATION = frozenset({'forbidden', 'policy_denied', 'approval_required'})


@dataclass(frozen=True)
class LinkedTask:
    """One Task an input may link to. ``ctx`` selects the Task's own scope with the caller's own permissions.

    ``place`` names that scope when it is not the input's, else it is ``None``."""
    app: object
    ctx: InvocationContext
    task_id: str
    place: str | None = None

    @property
    def scope(self):
        return 'project' if self.ctx.project_id else 'global'

    def read(self, uow):
        descriptor = self.app.registry.get('tasks_get')
        args = {'task_id': self.task_id, 'scope': self.scope}
        decision = self.app.authorize(self.ctx, descriptor, (), uow,
                                      namespace=self.app.namespace(self.ctx, descriptor, args))
        if decision.mode != 'allow':
            raise DomainError('policy_denied', 'Task read is not authorized')
        return descriptor.read(self.ctx, args, InvocationOptions(), uow)['task']

    def refusal(self, error):
        """A write refused in another scope also names the Task's scope and the rule."""
        if self.place is None or error.code not in _AUTHORIZATION:
            return error
        return DomainError(error.code, f'{error.message}. Task is in {self.place}. Rule: {RULE}')


def linked_task(app, ctx, task_id, uow):
    """The Task ``task_id`` as the input in ``ctx`` (its own scope selected) may link to it, or a refusal.

    A link to another scope is for the current Ordubashy only. Only the scopes this caller may read are searched (``tasks/lookup.py``), so an unknown id and a Task out of the
    caller's reach get the same answer, which names no project."""
    own = ctx.project_id
    if uow.connection.execute('SELECT 1 FROM tasks WHERE project_id IS ? AND id=?', (own, task_id)).fetchone():
        return LinkedTask(app, ctx, task_id)
    stored, places = app.registry.get('tasks_get').locate_scope.find(ctx, uow, task_id)
    if not places:
        raise DomainError('not_found', f'Task does not exist in this scope or in any scope you may read. Rule: {RULE}')
    project_id, name = places[0]['project_id'], places[0]['project_name']
    if project_id == own:
        return LinkedTask(app, ctx, stored)
    details = {'task': {'id': stored, 'project_id': project_id, 'project_name': name}}
    if own is not None and project_id is not None:
        raise DomainError('forbidden', f'Task is in {name}. Rule: {RULE}', details=details)
    if ctx.delegation_assignment_id or not is_coordinator(uow.connection, ctx.principal_id):
        raise DomainError('forbidden', f'Task is in {name}. Only the current Ordubashy may link it from another scope. '
                          f'Rule: {RULE}', details=details)
    return LinkedTask(app, replace(ctx, project_id=project_id, review_project_id=project_id), stored, name)
