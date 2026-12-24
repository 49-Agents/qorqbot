"""A private notice to Ordubashy of each accepted owner message to a worker.

The owner may message a worker directly. Ordubashy manages the team, so the complete accepted message also reaches his
private inbox, with the worker, the original input and its time. The notice is a plain `agent_messages` row with its
inbox event and recipient, written in the same transaction that accepted the original. Its identity is derived from the
source kind, the original durable message or input ID and the manager, so the existing primary key is the only guard
against a second copy: there is no ledger. The inbox summary is fixed. The body never reaches an event summary, a Task
thread, shared status, Context or operational history.

Only an accepted owner message to an active worker is forwarded. Agent-authored messages, broadcasts, command pings, raw
terminal input and messages to Ordubashy or Learning Applier never are, and the notice is written here rather
than through a send operation, so it cannot be forwarded again.
"""

import uuid


NOTICE_SUMMARY = 'Owner message to a worker'
NAMESPACE = uuid.UUID('4f0d6d5e-8f55-4c4e-9c5a-6a1e0b3f2d17')
# The original acceptance point, named for the reader of the notice.
KINDS = {'chat': 'Chat input', 'agent_message': 'inbox message'}
# The wrapper (everything but the owner's text) stays well inside WRAPPER_LIMIT: fixed text, two UUIDs, a timestamp and
# a display name cut at NAME_LIMIT. The original body is never cut.
WRAPPER_LIMIT = 1000
NAME_LIMIT = 100


def forwarded_id(kind, source_id, manager_id):
    return str(uuid.uuid5(NAMESPACE, ':'.join((kind, source_id, manager_id))))


