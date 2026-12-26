"""Where a slow tool call spent its time: the ``MCP tool slow`` line.

Fixed names and numbers only, never an argument, an answer, a caller or an exception's text. Logging is best effort.

``admission_ms``     the request's authentication, before the call; not part of the total
``queue_ms``         the call's wait for a worker thread
``checks_ms``        the authority gate and the caller's own checks
``configuration_ms`` what this caller may do: its profile, role and instructions
``execution_ms``     the operation itself
``resume_ms``        the worker's answer waiting for the event loop, which every call shares
``shaping_ms``       making the answer the agent reads: presentation, lean passes, the size bound
``lookups_ms``       everything else after the operation: timeline, hints, notes, their own waits included
``db_wait_ms``       opening database units, a writer's turn and lock included; ``db_ms`` holding them
``running``          the most tool calls this process ran at once while this one did
``total_tool_ms``    the whole call, without admission and without the final serialization
"""
from contextlib import contextmanager
import logging
import time

import anyio

from qorqut_operations.storage.database import REQUEST_TIMING, RequestTiming

SLOW_TOOL_MS = 250
PARTS = ('admission_ms', 'queue_ms', 'checks_ms', 'configuration_ms', 'execution_ms', 'resume_ms', 'shaping_ms')
logger = logging.getLogger('qorqut.transport.mcp')
_running: dict[int, dict] = {}      # touched on the event loop only


def now() -> float:
    return time.perf_counter()


def start(admission_ms: float = 0.0) -> dict:
    """The record of one call that begins now. ``finish`` must follow."""
    timing = {'operation': 'unknown', **dict.fromkeys(PARTS, 0.0), 'admission_ms': admission_ms, 'running': 0,
              'database': RequestTiming()}
    timing['token'] = REQUEST_TIMING.set(timing['database'])      # worker threads get a copy of this context
    timing['started'] = now()
    _running[id(timing)] = timing
    for other in _running.values():
        other['running'] = max(other['running'], len(_running))
    return timing


def since(timing: dict, key: str, mark: float) -> None:
    """Add the time since ``mark`` to one part."""
    timing[key] = timing.get(key, 0.0) + (now() - mark) * 1000


@contextmanager
def phase(timing: dict, key: str):
    """Add the block's elapsed time to one part, also when it fails."""
    mark = now()
    try:
        yield
    finally:
        since(timing, key, mark)


async def in_worker(timing: dict, function):
    """Run ``function`` on a worker thread, noting the wait for the thread and then for the event loop."""
    asked = now()

    def run():
        since(timing, 'queue_ms', asked)
        try:
            return function()
        finally:
            timing['answered'] = now()

    try:
        return await anyio.to_thread.run_sync(run)
    finally:
        if 'answered' in timing:
            since(timing, 'resume_ms', timing['answered'])
            timing['resumed'] = now()
            timing['shaped_before'] = timing.get('shaping_ms', 0.0)


def finish(timing: dict, request_id: str) -> None:
    ended = now()
    del _running[id(timing)]
    REQUEST_TIMING.reset(timing['token'])
    try:
        total = (ended - timing['started']) * 1000
        if total < SLOW_TOOL_MS:
            return
        lookups = 0.0
        if 'resumed' in timing:
            lookups = max(0.0, (ended - timing['resumed']) * 1000 - (timing['shaping_ms'] - timing['shaped_before']))
        database = timing['database']
        values = [timing['operation'], request_id, *(timing[key] for key in PARTS), lookups,
                  database.db_wait_seconds * 1000, database.db_seconds * 1000, timing['running'], total]
        logger.warning('MCP tool slow: operation=%s request_id=%s '
                       + ' '.join(f'{key}=%.1f' for key in PARTS)
                       + ' lookups_ms=%.1f db_wait_ms=%.1f db_ms=%.1f running=%d total_tool_ms=%.1f', *values)
    except Exception:
        pass


def batch_finished(operation: str, request_id: str, calls: int, admission_ms: float, checks_ms: float, started: float) -> None:
    """The line of a slow batch as a whole; each of its calls that was slow also has its own."""
    try:
        total = (now() - started) * 1000
        if total >= SLOW_TOOL_MS:
            logger.warning('MCP tool slow: operation=%s request_id=%s calls=%d admission_ms=%.1f checks_ms=%.1f '
                           'total_tool_ms=%.1f', operation, request_id, calls, admission_ms, checks_ms, total)
    except Exception:
        pass
