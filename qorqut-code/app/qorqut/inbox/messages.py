"""Host side of the direct messages; the message flow itself is Operations' ``Messages``.

``MessageHost`` is the adapter the flow calls at fixed points: owner-directed contacts, the delegated worker's assignment
binding and attribution, and forwarding of an owner message to Ordubashy.
``Messages`` is that flow with this adapter bound, so ``InboxService`` constructs it from the inbox alone."""
from qorqut.agents.contact import owner_directed_target
from qorqut.agents.roles import WATCHER_REFUSAL, is_watcher
from qorqut_operations.contracts import DomainError
from qorqut_operations.inbox import Messages as OperationsMessages
from .owner_forwarding import forward_owner_message


# The most characters of one message from a permanent worker to Ordubashy.
WORKER_MESSAGE_LIMIT = 1200


class MessageHost:
    def __init__(self, inbox):
        self.inbox, self.app = inbox, inbox.app

    def owner_directed_target(self, ctx, identity, uow):
        return owner_directed_target(ctx, identity, uow)

    def binding(self, ctx, uow):
        """The running assignment of a delegated worker, refused unless it and its binding are the current ones."""
        if ctx.delegation_assignment_id is None:
            return None
        assignment = uow.repository('operational_assignments').get(ctx.delegation_assignment_id)
        binding = uow.repository('operational_delegation_bindings').get(ctx.delegation_binding_id)
        if (assignment is None or assignment['parent_principal_id'] != ctx.principal_id
                or assignment['state'] != 'running'
                or assignment['execution_generation'] != ctx.delegation_generation
                or binding is None or binding['assignment_id'] != assignment['id']
                or binding['execution_generation'] != ctx.delegation_generation
                or binding['revoked_at'] is not None):
            raise DomainError('forbidden', 'Worker message requires its current assignment binding')
        return assignment

    def validate_recipient(self, ctx, recipient, parent, binding, uow):
        from qorqut.expert_agents import classes
        from qorqut.expert_agents.identity import class_for
        from qorqut.management.identity import configured_ordubashy
        paths = getattr(getattr(self.inbox, 'resolver', None), 'paths', None)
        root = getattr(paths, 'expert_agents', None)
        if root is not None:
            expert_class = class_for(root, recipient)
            if expert_class is not None:
                known = ', '.join(item.id for item in classes.load(root)[0]) or '(none)'
                raise DomainError(
                    'forbidden',
                    f'Use expert_message_send with a session_id (or pass class_id="{expert_class.id}" to list active sessions) '
                    'to message an Expert. Known classes: ' + known,
                )
            if class_for(root, ctx.principal_id) is not None and recipient != configured_ordubashy(uow):
                raise DomainError('forbidden', 'Experts may message only Ordubashy')
        if binding is None:
            return
        linked_threads = set(binding['links_json'].get('message_threads', ()))
        if parent and parent['delegation_assignment_id'] != binding['id'] and parent['thread_id'] not in linked_threads:
            raise DomainError('forbidden', 'Worker may reply only within a thread bound to its assignment')
        if recipient not in binding['internal_recipients_json']:
            raise DomainError('forbidden', 'Message recipient is outside the approved assignment')

    def message_limit(self, ctx, recipient, uow):
        """A permanent worker's message to Ordubashy is at most ``WORKER_MESSAGE_LIMIT`` characters; nobody else is bounded.

        Every such message is read in full by the coordinator, so a long report costs him context on each one. The
        result of finished work is the Task's closing result, and evidence belongs in the Task or a linked file."""
        from qorqut.agents.worker_access import is_worker
        from qorqut.management.identity import configured_ordubashy
        if ctx.principal_kind == 'agent' and recipient == configured_ordubashy(uow) and is_worker(uow.connection, ctx.principal_id):
            return WORKER_MESSAGE_LIMIT
        return None

    def attribution(self, ctx, parent, uow):
        assignment_id = ctx.delegation_assignment_id
        generation = ctx.delegation_generation
        binding_id = ctx.delegation_binding_id
        plan_revision = None
        if assignment_id is not None:
            assignment = uow.repository('operational_assignments').get(assignment_id, required=True)
            plan_revision = assignment['plan_revision']
        elif parent and parent['delegation_assignment_id'] is not None:
            assignment_id = parent['delegation_assignment_id']
            generation = parent['delegation_generation']
            plan_revision = parent['delegation_plan_revision']
        return assignment_id, generation, binding_id, plan_revision

    def history_scope(self, ctx, thread_id, uow):
        if ctx.delegation_assignment_id is None:
            return [], []
        assignment = uow.repository('operational_assignments').get(ctx.delegation_assignment_id, required=True)
        if thread_id in set(assignment['links_json'].get('message_threads', ())):
            return ['(delegation_assignment_id=? OR thread_id=?)'], [ctx.delegation_assignment_id, thread_id]
        return ['delegation_assignment_id=?'], [ctx.delegation_assignment_id]

    def forward_owner_message(self, uow, *, kind, source_id, sender_id, worker_id, body, accepted_at):
        forward_owner_message(uow, kind=kind, source_id=source_id, sender_id=sender_id, worker_id=worker_id,
                              body=body, accepted_at=accepted_at)


class Messages(OperationsMessages):
    def __init__(self, inbox):
        super().__init__(inbox, host=MessageHost(inbox))

    def peer(self, ctx, identity, uow, *, allow_owner=False):
        """The Watcher is nobody's peer. A message, the recipient list and every broadcast (selecting, saving and delivering
        one) come through here."""
        if is_watcher(uow.connection, identity):
            raise DomainError('validation_error', WATCHER_REFUSAL)
        return super().peer(ctx, identity, uow, allow_owner=allow_owner)
