import anyio

from qorqut.errors import domain_error_from_agentic
from qorqut.transport.results import response
from qorqut_agentic.errors import AgenticError
from qorqut_operations.contracts import DomainError, OperationResult

from .common import refuse
from .reads import OverseerReads

PAGE = 'limit', 'cursor'
RANGES = {'limit': (1, 100), 'revision': (1, None), 'plan_revision': (1, None), 'source_index': (0, None)}
SUBJECTS = {'batches': 'batch', 'deltas': 'delta', 'applications': 'application'}


def matches(parts):
    return bool(parts) and parts[0] == 'overseer'


def _checked(name, value):
    if name not in RANGES:
        return value
    refuse(not value.isdecimal(), 'validation_error', 'Invalid numeric query value')
    number, (lowest, highest) = int(value), RANGES[name]
    refuse(number < lowest or highest is not None and number > highest,
           'validation_error', 'Numeric query value is out of range')
    return number


def _query(request, *allowed, **path):
    """The query values and those of the path, by name; the names of the path are checked first."""
    query = dict(request.query_params)
    refuse(len(request.query_params.multi_items()) != len(query) or set(query) - set(allowed),
           'validation_error', 'Unknown Overseer query parameter')
    return {name: _checked(name, value) for name, value in {**path, **query}.items()}


def _answer(service, request, parts):
    match parts:
        case ['overview']:
            return service.overview(**_query(request))
        case ['batches']:
            return service.batches(**_query(request, *PAGE))
        case ['deltas']:
            return service.deltas(**_query(request, *PAGE, 'decision'))
        case ['applications']:
            return service.applications(**_query(request, *PAGE, 'queue', 'delta_id'))
        case ['batches', identity]:
            return service.batch(identity, **_query(request))
        case ['deltas', identity]:
            return service.delta_detail(identity, **_query(request, 'revision'))
        case ['applications', identity]:
            return service.application_detail(identity, **_query(request, 'plan_revision'))
        case ['batches' | 'deltas' | 'applications' as group, identity, 'discussion']:
            return service.discussion(SUBJECTS[group], identity, **_query(request, *PAGE))
        case ['deltas', identity, 'revisions' | 'decisions' as history] | [
                'applications', identity, 'plans' | 'events' as history]:
            return getattr(service, history)(identity, **_query(request, *PAGE))
        case ['deltas', identity, 'evidence', proposal_id, index]:
            return service.evidence(identity, proposal_id, **_query(request, 'revision', source_index=index))
    raise DomainError('not_found', 'Overseer read route is unavailable')


async def route(runtime, request, context, parts, request_id):
    refuse(request.method != 'GET', 'not_found', 'Overseer mutation routes do not exist')

    def read():
        try:
            return _answer(OverseerReads(runtime, context), request, parts[1:])
        except AgenticError as error:
            raise domain_error_from_agentic(error) from error
    result = response(OperationResult.ok(await anyio.to_thread.run_sync(read), request_id=request_id))
    result.headers['Cache-Control'] = 'private, no-store'
    return result
