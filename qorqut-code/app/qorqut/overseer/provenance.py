import hashlib
import json

# Kind of a captured reference -> the item whose episode it belongs to.
BASE_KINDS = {'task': 'task', 'task_message': 'task',
              'action': 'action', 'action_revision': 'action', 'action_message': 'action',
              'signoff': 'signoff', 'signoff_note': 'signoff', 'signoff_response': 'signoff',
              'execution_outcome': 'signoff', 'document': 'document', 'document_revision': 'document',
              'transcript_entry': 'transcript'}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def content_hash(value):
    """Bytes and text are hashed as they are, anything else as its canonical JSON."""
    if not isinstance(value, (bytes, str)):
        value = canonical(value)
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def native_event_id(provider, conversation_id, message_id):
    return content_hash(['native-event', provider, conversation_id, message_id])
