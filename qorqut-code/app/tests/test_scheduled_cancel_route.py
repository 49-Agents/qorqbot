"""The owner cancels a waiting scheduled Signoff from the dashboard, through the real root operations route.

Needs the service extras (Starlette, anyio); without them the module is skipped."""
from contextlib import contextmanager
import json
from types import SimpleNamespace
import unittest

try:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    SERVICE = True
except ImportError:                                           # the service extras are not installed
    SERVICE = False

from qorqut_operations.contracts import DomainError, OperationResult

OWNER = 'owner-principal'
SIGNOFF = '3f0f0f3a-0000-4000-8000-000000000001'


@unittest.skipUnless(SERVICE, 'Starlette is not installed')
class CancelRouteTests(unittest.TestCase):
    def setUp(self):
        from qorqut.transport.http import HTTPAPI
        self.calls = []

        @contextmanager
        def read():
            repository = SimpleNamespace(get=lambda name: {'owner_principal_id': OWNER})
            yield SimpleNamespace(repository=lambda name, **options: repository)

        def invoke(context, name, args, options):
            self.calls.append((name, dict(args), options.project_id, options.idempotency_key))
            return OperationResult.ok({'signoff': {'id': args['signoff_id'], 'state': 'cancelled'}})

        def get(operation):
            raise DomainError('not_found', 'Operation is not installed')

        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = SimpleNamespace(database=SimpleNamespace(read=read), require_authority=lambda: None,
                                      paths=SimpleNamespace(runtime=None), registry=SimpleNamespace(get=get),
                                      application=SimpleNamespace(invoke=invoke))
        api.authentication = SimpleNamespace(installation_owner=lambda: (SimpleNamespace(id=OWNER, display_name='Owner'),))
        api.origins = SimpleNamespace(validate=lambda request, mutation=False: None)
        api.statuses, api.owner_routes, api.compatibility = {}, {}, None
        api.route_counters = SimpleNamespace(record=lambda *args, **options: None)
        api.context = lambda actor, slug=None, owner=False: (
            SimpleNamespace(principal_kind='human', principal_id=OWNER), None)

        async def handler(request):
            return await api(request)
        self.client = TestClient(Starlette(routes=[Route('/api/{path:path}', handler, methods=['GET', 'POST'])]))
        self.addCleanup(self.client.close)

    def post(self, body):
        return self.client.post('/api/root/operations/signoffs_cancel_scheduled', content=json.dumps(body),
                                headers={'Content-Type': 'application/json'})

    def test_the_owner_cancels_a_global_and_a_project_signoff_through_the_route(self):
        for scope in ('global', 'project'):
            self.calls.clear()
            response = self.post({'signoff_id': SIGNOFF, 'note': 'Not today', 'scope': scope,
                                  'idempotency_key': 'key-' + scope})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual([call[0] for call in self.calls], ['signoffs_cancel_scheduled'], scope)
            name, args, project, key = self.calls[0]
            self.assertEqual((args['signoff_id'], args['note'], args['scope']), (SIGNOFF, 'Not today', scope))
            # The route itself states no scope option: the Signoff's own project is found from its id.
            self.assertIsNone(project)
            self.assertEqual(key, 'key-' + scope)
        self.assertEqual(response.json()['data']['signoff']['state'], 'cancelled')

    def test_an_operation_outside_the_allow_list_is_not_reached(self):
        self.client.post('/api/root/operations/tasks_delete', content='{}', headers={'Content-Type': 'application/json'})
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
