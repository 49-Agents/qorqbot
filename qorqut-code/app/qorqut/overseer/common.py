import base64
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
from uuid import UUID

from qorqut_operations.contracts import DomainError, plain, utc_now

from .provenance import canonical

MANAGE = 'manage_agentic_layer'
DIRECT_RUN = 'direct-instruction:'


def refuse(condition, code, message):
    if condition:
        raise DomainError(code, message)


def one(uow, sql, *args):
    return uow.connection.execute(sql, args).fetchone()


def completed(result, unavailable):
    """The data of an invoked operation; raises its error, or operation_unavailable with this text when it names none."""
    if result.status != 'ok':
        error = plain(result.error) if result.error else {'code': 'operation_unavailable', 'message': unavailable}
        raise DomainError(error['code'], error['message'], details=error.get('details'))
    return plain(result.data)


def write_cursor(value):
    return base64.urlsafe_b64encode(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).decode()


def read_cursor(cursor, valid, message):
    try:
        value = json.loads(base64.b64decode(cursor.encode('ascii'), altchars=b'-_', validate=True))
        if valid(value):
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise DomainError('validation_error', message)


def listing(items, next_cursor=None, gaps=()):
    return {'schema_version': 1, 'items': items, 'next_cursor': next_cursor, 'complete': not (next_cursor or gaps),
            'availability': 'partial' if gaps else 'available', 'gaps': list(gaps)}


def is_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def is_rationale(value):
    return isinstance(value, str) and 1 <= len(value.split()) <= 50


def check_selection(selection, shape=Mapping):
    # A set, so that a list or an object as the mode raises TypeError.
    refuse(not isinstance(selection, shape) or selection.get('mode') not in {'all_authorized', 'explicit'},
           'validation_error', 'Select all_authorized or explicit evidence namespaces')
    refuse(set(selection) - {'mode', 'namespaces', 'agent_ids', 'task_ids', 'work_types', 'workflow_refs'},
           'validation_error', 'Unknown evidence selection field')


def iso_now():
    """The time as ISO text ending in Z, for values handed to the learning layer; stored rows use the host's utc_now."""
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def namespace_of(project):
    return {'kind': 'project' if project else 'global', 'project_id': project or None}


def space_of(project):
    return 'project:' + project if project else 'global'


def is_namespace(value):
    kind, project = value.get('kind'), value.get('project_id')
    return kind == 'global' and project is None or kind == 'project' and isinstance(project, str) and project != ''


def scoped(ctx, project=None):
    return replace(ctx, project_id=project, review_project_id=project)


def admit(runtime, ctx, uow, operation, project=None):
    runtime.application.authorize(ctx, runtime.registry.get(operation), (), uow, namespace=space_of(project))


def locate(namespace, kind, identity, **locator):
    return {'provider': 'native_archive' if kind == 'transcript' else 'operations', 'kind': kind,
            'namespace': dict(namespace), 'record_id': identity, 'locator': locator}


def run_reference(agent, conversation, run_id=None):
    return {'provider': 'qorqut_overseer', 'agent_id': agent, 'conversation_id': conversation, 'run_id': run_id,
            'namespace': namespace_of(None)}


@contextmanager
def writing(runtime, operation):
    with runtime.database.transaction(operation=operation) as uow:
        runtime.application.ensure_writes_open(uow)
        yield uow


def queue_event(uow, key, kind, source, escaped=False):
    """escaped stores source with ASCII escapes, as native_capture and signoff events always were."""
    text = json.dumps(source, sort_keys=True, separators=(',', ':')) if escaped else canonical(source)
    uow.connection.execute("INSERT OR IGNORE INTO overseer_retention_events(event_key,kind,source_json,state,updated_at) "
                           "VALUES (?,?,?,'pending',?)", (key, kind, text, utc_now()))
