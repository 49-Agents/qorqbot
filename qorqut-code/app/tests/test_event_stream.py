"""The dashboard's change stream (``HTTPAPI._events_stream``) over a change feed alone: where it goes on from."""
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

import no_real_clients  # noqa: E402,F401 - before every product import
from qorqut.service import changes as change_feed  # noqa: E402
from qorqut.transport.http import HTTPAPI  # noqa: E402
from qorqut.transport.shared import Shared  # noqa: E402


def reset(feed):
    return 'event: reset\ndata: ' + json.dumps({'seq': feed.position(), 'nonce': feed.nonce}, separators=(',', ':')) + '\n\n'


def commit(feed, kind='signoffs', project='project-a'):
    feed.publish_commit(captured=[{'table': kind, 'scope': project, 'kinds': {kind}}], operation='unit', project_id=project)
    return feed.position()


class ResumeTests(unittest.TestCase):
    def read(self, feed, *, query=None, headers=None, commits=0):
        """What the stream sends before it waits for a change. ``commits``: this many after it was opened, and its first turn too."""
        async def run():
            turns = iter([False] if commits else [])

            async def is_disconnected():
                return next(turns, True)
            request = SimpleNamespace(headers=headers or {}, query_params=query or {}, is_disconnected=is_disconnected)
            response = HTTPAPI._events_stream(SimpleNamespace(runtime=SimpleNamespace(changes=feed), shared_views=Shared(), _look=print), request)
            for _ in range(commits):
                commit(feed)
            return ''.join([chunk.decode() async for chunk in response.body_iterator])
        return asyncio.run(run())

    @staticmethod
    def ids(text):
        return [int(line[4:]) for line in text.splitlines() if line.startswith('id: ')]

    def test_it_goes_on_from_the_position_of_the_start(self):
        feed = change_feed.ChangeFeed()
        feed.watch_tables(['quiet_table'])
        feed.publish_commit(captured=[], operation='unit', project_id=None, touched_tables=['quiet_table'])
        since = {'since': str(feed.position()), 'nonce': feed.nonce}
        self.assertEqual(self.read(feed, query=since), '')  # also after a commit without an event
        first, second = commit(feed), commit(feed)
        text = self.read(feed, query=since)
        self.assertEqual((self.ids(text), 'reset' in text), ([first, second], False))
        self.assertIn('signoffs', json.loads(text.split('data: ')[1].split('\n')[0])['kinds'])
        self.assertEqual(self.ids(self.read(feed, query=since, headers={'last-event-id': str(first)})), [second])

    def test_another_process_or_a_position_that_left_the_ring_resets(self):
        with mock.patch.object(change_feed, 'RING_SIZE', 2):
            feed = change_feed.ChangeFeed()
        first = commit(feed)
        for _ in range(3):
            commit(feed)
        for query in ({'since': str(first), 'nonce': feed.nonce}, {'since': str(feed.position()), 'nonce': 'another'},
                      {'since': str(feed.position())}, {'since': 'x', 'nonce': feed.nonce}):
            with self.subTest(query):
                self.assertEqual(self.read(feed, query=query), reset(feed))
        self.assertEqual(self.ids(self.read(feed, query={'since': str(first + 1), 'nonce': feed.nonce})), [first + 2, first + 3])

    def test_a_reset_says_from_where_the_next_connection_goes_on(self):
        old, feed = change_feed.ChangeFeed(), change_feed.ChangeFeed()
        commit(feed)
        for name, how in {'another process': {'query': {'since': str(commit(old)), 'nonce': old.nonce}},
                          'an overflow': {'commits': 300}}.items():
            with self.subTest(name):
                text = self.read(feed, **how)
                self.assertTrue(text.startswith('event: reset\n'))
                mark = json.loads(text.split('data: ')[1].split('\n')[0])
                since = {'since': str(mark['seq']), 'nonce': mark['nonce']}
                self.assertEqual(self.read(feed, query=since), '')
                missed = commit(feed)
                text = self.read(feed, query=since)
                self.assertEqual((self.ids(text), 'reset' in text), ([missed], False))

    def test_without_the_new_parameters_it_is_as_before(self):
        feed = change_feed.ChangeFeed()
        commit(feed)
        self.assertEqual(self.read(feed), '')
        self.assertEqual(self.ids(self.read(feed, headers={'last-event-id': '0'})), [1])
        fresh = change_feed.ChangeFeed()
        self.assertEqual(self.read(fresh, headers={'last-event-id': '5'}), 'event: reset\ndata: {"seq":0,"nonce":"%s"}\n\n' % fresh.nonce)


if __name__ == '__main__':
    unittest.main()
