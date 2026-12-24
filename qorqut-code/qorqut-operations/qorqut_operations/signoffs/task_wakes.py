"""The owner's reply on a card brings back the Tasks that wait on it.

A snooze is a time, not a state: ``tasks/snooze.py`` ends one when it passes, and nothing else ends it. The owner
answering the card a Task waits on is the event that wait was for, so the reply ends it now, in the same transaction as
the submission: a ``waiting`` Task comes back to ``open`` and a snoozed one gives up its snooze. Any other state is left
exactly as it is -- a blocked or needing-input Task waits for something else, and a closed one is not reopened by a
comment.

Only real input wakes anything (``Submissions.blank`` says whether the submission carries anything the owner wrote or
chose), so acknowledging a document without writing anything leaves every Task as it was. The write is the installed
``tasks_update`` operation, never raw SQL, so the Task keeps its own validation, revision, thread entry and event. It
runs in the Task's own project, which may differ from the card's, and it is the owner's own act: the owner is the actor
of the event and the recorder of both thread lines. A Task the installed path refuses is skipped and logged -- a failed
wake never fails the owner's reply."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import logging

from qorqut_operations.contracts import DomainError, InvocationOptions, plain
from qorqut_operations.discussion.threads import ThreadItem, system_entry
from .ports import ABSENT

LOGGER = logging.getLogger(__name__)
SOURCE_TYPE = 'task'
SOURCE_TABLE = 'signoff_source_links'
WAITING = 'waiting'
# The states a card reply brings back. A blocked, needing-input or closed Task keeps its own state.
WAKING = frozenset({'open', 'working', WAITING})
NOT_A_RECORD = 'A card reply may only change the Task record itself'
NOT_AUTHORITY = 'Task policy requires approval; a card reply is not execution authority'


@contextmanager
def isolated(uow, name):
    """One wake's own savepoint: any failure rolls back only what that Task's wake wrote, and the reply continues."""
    uow.connection.execute('SAVEPOINT ' + name)
    try:
        yield
    except Exception:
        uow.connection.execute('ROLLBACK TO SAVEPOINT ' + name)
        uow.connection.execute('RELEASE SAVEPOINT ' + name)
        raise
    uow.connection.execute('RELEASE SAVEPOINT ' + name)


def card_title(card) -> str:
    """The title the owner saw on the card they answered."""
    return ((card.get('preview_json') or {}).get('title') or card.get('operation_name') or 'a card').strip()


class TaskWakes:
    def __init__(self, service):
        self.service = service

    def wake(self, ctx, card, uow):
        """Wake every Task this card is linked to; returns the ids of the Tasks that came back."""
        woken = []
        for link in self.links(card['id'], uow):
            try:
                with isolated(uow, 'owner_reply_wake'):
                    if self.wake_task(ctx, card, link, uow):
                        woken.append(link['source_id'])
            except Exception as error:   # any failure, not only a refusal: a wake never fails the owner's reply
                LOGGER.warning('Owner input on Signoff %s did not wake Task %s: %s', card['id'], link['source_id'],
                               getattr(error, 'message', None) or type(error).__name__)
        return woken

    def links(self, signoff_id, uow):
        """The Tasks this card is linked to as a work source, each with the project it lives in."""
        tables = self.service.database.assembly.tables
        if self.service.ports.sources is ABSENT or SOURCE_TABLE not in tables or 'tasks' not in tables:
            return []
        return [dict(row) for row in uow.connection.execute(
            'SELECT source_id,source_project_id FROM ' + SOURCE_TABLE + ' WHERE signoff_id=? AND source_type=? '
            'ORDER BY created_at,id', (signoff_id, SOURCE_TYPE))]

    def wake_task(self, ctx, card, link, uow):
        """Bring one Task back: ``waiting`` becomes ``open`` and a snooze is cleared; returns whether it changed."""
        project_id, identity = link['source_project_id'], link['source_id']
        task = uow.repository('tasks', project_id=project_id).get(identity)
        if task is None or task['archived'] or task['status'] not in WAKING:
            return False
        changes = {'status': 'open'} if task['status'] == WAITING else {}
        if task['snoozed_until'] is not None:
            changes['snoozed_until'] = None
        if not changes:
            # An open or working Task that is not snoozed is already back: the reply writes nothing to it.
            return False
        scope = self.scope(ctx, project_id)
        self.write(scope, identity, changes, uow)
        self.explain(scope, card, identity, uow)
        return True

    @staticmethod
    def scope(ctx, project_id):
        """The owner's context in the Task's own project, which may differ from the card's."""
        if project_id is None:
            return replace(ctx, project_id=None, review_project_id=None)
        return replace(ctx, project_id=project_id, review_project_id=project_id,
                       allowed_project_ids=ctx.allowed_project_ids | {project_id})

    def write(self, ctx, task_id, changes, uow):
        """The Task's own ``tasks_update``, applied inside this transaction under the owner's actual policy.

        The prepared-application boundary the signoffs code already uses for a Task operation
        (``task_followups.local_effect``): prepare under the caller's own authority, refuse anything that is not a local
        record effect or that needs approval, rebind the plan to this caller and apply it in this unit of work."""
        app = self.service.app
        name = 'tasks_update'
        descriptor = app.registry.get(name)
        if descriptor.external is not None or descriptor.effect_kind == 'read' or descriptor.transport_only:
            raise DomainError('operation_unavailable', 'A local Task record adapter is required')
        arguments = app.registry.bind_arguments(name, {'task_id': task_id, 'changes': changes,
                                                       **({'scope': 'global'} if ctx.project_id is None else {})})
        namespace = app.namespace(ctx, descriptor, arguments)
        app.authorize(ctx, descriptor, (), uow, namespace=namespace, arguments=arguments)
        plan = descriptor.prepare(ctx, arguments, InvocationOptions(), uow)
        if any(change.kind != 'record' for change in plan.changes):
            raise DomainError('forbidden', NOT_A_RECORD)
        decisions = app.current_decisions(ctx, plan, uow)
        if descriptor.signoff_category == 'platform_action' or any(decision.mode != 'allow'
                                                                  for decision in decisions.values()):
            raise DomainError('approval_required', NOT_AUTHORITY)
        plan = replace(plan, policy_binding=app._binding(ctx, decisions), review_project_id=ctx.project_id,
                       review_scope=app._review_scope(ctx, plan), encoding_version=2,
                       proposer_agent_id=ctx.agent_id, initiated_by_principal_id=ctx.initiated_by_principal_id)
        return plain(app.apply_prepared(ctx, plan, uow).data)

    def explain(self, ctx, card, task_id, uow):
        """One thread line saying why the Task came back; the change itself is the operation's own account."""
        system_entry(uow, ThreadItem(ctx.project_id, 'task', task_id), recorder_id=ctx.principal_id,
                     body='Woken: the owner replied on card "' + card_title(card) + '".',
                     change={'woken_by': {'type': 'signoff', 'id': card['id'], 'project_id': card['review_project_id']}})