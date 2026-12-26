import base64
import json
from types import SimpleNamespace
import unittest

from qorqut.domains.startup_inventory import StartupInventory
from qorqut_operations.contracts import DomainError, canonical_hash

from test_mcp_context_fastpath import A, B, AGENT, OTHER_AGENT, App, Resolver, agent_context, agent_ctx


class PagedRegistry:
    def __init__(self, queues):
        self.queues = queues

    def get(self, name):
        def read(ctx, args, options, uow):
            kind = 'tasks' if name == 'tasks_list' else 'signoffs'
            rows = self.queues[kind][ctx.project_id]
            start = int(args.get('cursor', '0'))
            end = min(start + args['limit'], len(rows))
            return {('tasks' if kind == 'tasks' else 'items'): rows[start:end],
                    'next_cursor': str(end) if end < len(rows) else None}
        return SimpleNamespace(effect_kind='read', read=read)

    def bind_arguments(self, name, args):
        return args


class PagedInbox:
    def __init__(self, rows):
        self.rows = rows

    def context(self, ctx, uow):
        return ctx

    def pending(self, ctx, uow, after, limit):
        rows = [row for row in self.rows if row['id'] > after]
        page = rows[:limit]
        return {'items': page, 'next_cursor': page[-1]['id'] if len(rows) > limit else None}


class StartupInventoryPageSizeTests(unittest.TestCase):
    def setUp(self):
        self.scopes = (None, A, B)
        self.queues = {
            kind: {scope: [{'id': f'{kind}-{index}-{number}',
                            **({'review_project_id': scope} if kind == 'signoffs' else {})}
                           for number in range(12)]
                   for index, scope in enumerate(self.scopes)}
            for kind in ('tasks', 'signoffs')
        }
        self.inbox = [{'id': number} for number in range(1, 37)]
        self.app = App({A, B})
        self.app.registry = PagedRegistry(self.queues)
        self.app.inbox = PagedInbox(self.inbox)

    def inventory(self, *, identity=AGENT, allowed=(A, B), app=None, project_id=None):
        app = app or self.app
        return StartupInventory(agent_context(app, Resolver(allowed)),
                                agent_ctx(allowed=allowed, principal_id=identity, project_id=project_id), identity, object())

    def test_limit_can_change_in_either_direction_without_losing_items(self):
        expected = {kind: [row['id'] for scope in self.scopes for row in self.queues[kind][scope]]
                    for kind in ('tasks', 'signoffs')}
        expected['inbox'] = [row['id'] for row in self.inbox]
        for first_limit, next_limit in ((5, 25), (25, 5)):
            with self.subTest(first_limit=first_limit, next_limit=next_limit):
                page = self.inventory().page(limit=first_limit)
                found = {kind: [row['id'] for row in page[kind]] for kind in expected}
                self.assertTrue(all(len(found[kind]) == first_limit for kind in expected))
                while page['next_cursor']:
                    page = self.inventory().page(page['next_cursor'], limit=next_limit)
                    for kind in expected:
                        found[kind].extend(row['id'] for row in page[kind])
                self.assertTrue(page['complete'])
                self.assertEqual(found, expected)

    def test_a_cursor_keeps_its_scope_when_the_selection_changes(self):
        expected = {kind: [row['id'] for scope in self.scopes for row in self.queues[kind][scope]]
                    for kind in ('tasks', 'signoffs')}
        expected['inbox'] = [row['id'] for row in self.inbox]
        page = self.inventory().page(limit=5)
        found = {kind: [row['id'] for row in page[kind]] for kind in expected}
        # The next page is asked for from a selected project with another page size: the handle's own directory wins.
        while page['next_cursor']:
            page = self.inventory(project_id=A).page(page['next_cursor'], limit=25)
            self.assertEqual((page['unavailable'], page['complete']), ([], page['next_cursor'] is None))
            for kind in expected:
                found[kind].extend(row['id'] for row in page[kind])
        self.assertTrue(page['complete'])
        self.assertEqual(found, expected)

    def test_handle_binding_expiry_and_legacy_cursor(self):
        first = self.inventory().page(limit=5)
        cursor = first['next_cursor']
        with self.assertRaises(DomainError) as raised:
            self.inventory(identity=OTHER_AGENT).page(cursor, limit=25)
        self.assertEqual((raised.exception.code, str(raised.exception)),
                         ('validation_error', 'Inventory cursor does not match this agent or scope'))
        with self.assertRaises(DomainError) as raised:
            self.inventory().page('i' + 'z' * 15, limit=25)
        self.assertEqual((raised.exception.code, str(raised.exception)),
                         ('inventory_cursor_expired', 'Inventory continuation expired or is unavailable; '
                          'restart with inventory=true and no inventory_after'))
        positions = {'tasks': [0, '5'], 'signoffs': [0, '5'], 'inbox': 5}
        value = {'binding': canonical_hash({'agent': AGENT, 'scopes': list(self.scopes)}), 'positions': positions}
        legacy = base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')
        page = self.inventory().page(legacy, limit=25)
        for kind in ('tasks', 'signoffs'):
            self.assertEqual(page[kind][0]['id'], self.queues[kind][None][5]['id'])
        self.assertEqual(page['inbox'][0]['id'], 6)


if __name__ == '__main__':
    unittest.main()
