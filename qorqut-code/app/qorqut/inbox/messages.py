"""Host side of the direct messages; the message flow itself is Operations' ``Messages``.

``MessageHost`` is the adapter the flow calls at fixed points: owner-directed contacts, the recipient rules, and forwarding of an owner message to Ordubashy.
``Messages`` is that flow with this adapter bound, so ``InboxService`` constructs it from the inbox alone."""
from qorqut.agents.contact import owner_directed_target
from qorqut.agents.roles import WATCHER_REFUSAL, is_watcher
from qorqut_operations.contracts import DomainError
from qorqut_operations.inbox import Messages as OperationsMessages


def session_guard(ctx, recipient, uow) -> None:
    """A session messages only its manager, and only a manager messages a session."""
    sending = uow.connection.execute('SELECT manager_id FROM sessions WHERE id=?', (ctx.principal_id,)).fetchone()
    if sending is not None and recipient != sending['manager_id']:
        raise DomainError('forbidden', 'A session may message only its manager')
    receiving = uow.connection.execute('SELECT manager_id FROM sessions WHERE id=?', (recipient,)).fetchone()
    if receiving is not None and ctx.principal_id != receiving['manager_id']:
        raise DomainError('forbidden', 'Only its manager may message a session')


class MessageHost:
    def __init__(self, inbox):
        self.inbox, self.app = inbox, inbox.app

    def owner_directed_target(self, ctx, identity, uow):
        session_guard(ctx, identity, uow)       # every path that picks a recipient (messages, broadcasts) asks this
        return owner_directed_target(ctx, identity, uow)

    def validate_recipient(self, ctx, recipient, parent, uow):
        from qorqut.expert_agents import classes
        from qorqut.expert_agents.identity import class_for
        from qorqut.management.identity import configured_ordubashy
        session_guard(ctx, recipient, uow)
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

    def forward_owner_message(self, uow, *, kind, source_id, sender_id, worker_id, body, accepted_at):
        # The message host protocol retains this hook; permanent-worker forwarding is retired.
        return None


class Messages(OperationsMessages):
    def __init__(self, inbox):
        super().__init__(inbox, host=MessageHost(inbox))

    def peer(self, ctx, identity, uow, *, allow_owner=False):
        """The Watcher is nobody's peer. A message, the recipient list and every broadcast (selecting, saving and delivering
        one) come through here."""
        if is_watcher(uow.connection, identity):
            raise DomainError('validation_error', WATCHER_REFUSAL)
        return super().peer(ctx, identity, uow, allow_owner=allow_owner)
