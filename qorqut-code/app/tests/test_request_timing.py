"""What a dashboard answer says of its waits: for worker threads, for the event loop, and for walks of the instruction tree."""
from pathlib import Path
import re
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import anyio

from qorqut_agentic.files import DiskSource, SafeTree
from qorqut_operations.contracts import OperationResult
from qorqut_operations.storage.database import REQUEST_TIMING, RequestTiming

from qorqut.service.web import ServiceBoundary
from qorqut.transport.call_timing import run_sync
from qorqut.transport.http import HTTPAPI
from qorqut.transport.results import response


class RequestTimingTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_waits_are_summed_over_calls_that_run_together(self):
        timing = RequestTiming()
        token = REQUEST_TIMING.set(timing)
        self.addCleanup(REQUEST_TIMING.reset, token)
        limiter, started, finished = anyio.CapacityLimiter(1), threading.Event(), threading.Event()

        def work():
            started.set()
            time.sleep(.05)
            finished.set()
        async with anyio.create_task_group() as group:
            for _ in range(3):
                group.start_soon(lambda: run_sync(work, limiter=limiter))
            while not started.is_set():
                await anyio.sleep(.001)
            finished.wait(10)                                   # a busy machine can take longer than the 50 ms
            time.sleep(.2)                                      # the event loop is busy while a worker has its answer
        self.assertGreater(timing.queue_seconds, .1)            # the second waited for one call, the third for two
        self.assertGreater(timing.resume_seconds, .1)

    async def test_the_result_the_error_and_a_call_outside_a_request_are_as_without_timing(self):
        self.assertIsNone(REQUEST_TIMING.get())
        self.assertEqual(await run_sync(max, 1, 2), 2)
        token = REQUEST_TIMING.set(RequestTiming())
        self.addCleanup(REQUEST_TIMING.reset, token)
        self.assertEqual(await run_sync(max, 1, 2), 2)
        with self.assertRaises(ZeroDivisionError):
            await run_sync(lambda: 1 / 0)

    def test_the_header_names_the_waits_and_the_walks_of_the_whole_tree(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tree, walks = SafeTree(Path(directory.name)), 0

        def read():
            for _ in range(walks):
                with mock.patch.object(tree, 'inventory', lambda area: time.sleep(.01) or ({}, {})):
                    DiskSource(tree)
            DiskSource(tree, 'roles')                           # a part of the tree is not counted
            return response(OperationResult.ok({}, request_id='r'))
        api = HTTPAPI.__new__(HTTPAPI)
        api.origins = SimpleNamespace(validate=lambda request, mutation=False: None)
        api.authentication = SimpleNamespace(installation_owner=lambda: (SimpleNamespace(id='owner', display_name='Owner'),))
        api.runtime = SimpleNamespace(require_authority=lambda: None)
        api.route_counters = SimpleNamespace(record=lambda *args, **options: None)

        async def route(api, request, actor, request_id):
            return await run_sync(read)
        api.owner_routes = {('GET', ('root', 'probe')): route}
        from starlette.applications import Starlette
        from starlette.routing import Route
        from starlette.testclient import TestClient

        async def handler(request):
            return await api(request)
        app = ServiceBoundary(Starlette(routes=[Route('/api/{path:path}', handler)]), api.origins)
        with TestClient(app) as client:
            for walks in (0, 2):
                answer = client.get('/api/root/probe')
                self.assertEqual(answer.status_code, 200, answer.text)
                found = dict(re.findall(r'(\w+);dur=([\d.]+)', answer.headers['server-timing']))
                self.assertLessEqual({'total', 'db', 'queue', 'resume', 'files'}, found.keys())
                self.assertGreater(float(found['queue']) + float(found['resume']), 0)
                self.assertEqual(float(found['files']) >= 100, walks == 2)     # six folders, twice
                self.assertEqual(float(found['files']) == 0, walks == 0)


if __name__ == '__main__':
    unittest.main()
