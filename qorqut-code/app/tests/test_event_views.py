"""The views of the change stream (``/root/events?views=``) on the service as it is assembled: after each change the messages, applied by
the small reader of ``test_differences``, give what the view's own read answers."""
import asyncio
import json
from pathlib import Path
import sys
import unittest
from unittest import mock
import zlib

import anyio
import uvicorn

sys.path.insert(0, str(Path(__file__).parent))

import test_screen_reads as screens  # noqa: E402 - first, for its clients
from test_differences import applied  # noqa: E402

from qorqut_operations.contracts import DomainError, new_id  # noqa: E402

from qorqut.transport import differences, http, start, views  # noqa: E402

setUpModule, tearDownModule = screens.setUpModule, screens.tearDownModule


class Page:
    """One open stream and what its page holds of each view."""

    def __init__(self, app, query):
        self.app, self.query, self.text, self.gone = app, query, b"", asyncio.Event()
        self.frames, self.held, self.keys = asyncio.Queue(), {}, {}

    async def __aenter__(self):
        async def receive():
            await self.gone.wait()
            return {'type': 'http.disconnect'}

        async def send(message):
            *whole, self.text = (self.text + message.get('body', b'')).split(b'\n\n')
            for frame in whole:
                self.frames.put_nowait(dict(line.split(': ', 1) for line in frame.decode().splitlines()))
        self.task = asyncio.create_task(self.app({
            'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'}, 'http_version': '1.1', 'method': 'GET', 'scheme': 'http',
            'path': '/api/root/events', 'raw_path': b'/api/root/events', 'root_path': '', 'query_string': self.query.encode(),
            'client': ('127.0.0.1', 1), 'server': ('127.0.0.1', 18765), 'headers': [(b'host', b'127.0.0.1:18765')]}, receive, send))
        return self

    async def __aexit__(self, *_):
        self.gone.set()
        await asyncio.wait({self.task}, timeout=5)

    async def view(self):
        """The next view message, applied."""
        while True:
            frame = await asyncio.wait_for(self.frames.get(), 10)
            if frame.get('event') != 'view':
                continue
            assert 'id' not in frame
            message = json.loads(frame['data'])
            name, held = message['view'], self.held.get(message['view'])
            if message.get('void'):
                self.held.pop(name, None)
                return message
            assert message['base'] == (held and held[0]), (message['base'], held and held[0])
            self.keys.setdefault(name, message.get('keys'))
            self.held[name] = message['tag'], applied(held and held[1], message, self.keys[name])
            return message


class ViewTests(screens.ScreenCase):
    def full(self, name):
        if start.PARTS[name] is None:
            return self.call('schedules_list', {'shape': 'reminder', 'due': True, 'limit': 100,
                                                'recipient_id': screens.SERVICE.created['owner_principal_id']})
        return self.get(start.PARTS[name]).json()['data']

    def signoff(self, title):
        return self.call('signoffs_input_create', {'request_key': new_id(), 'form': {
            'title': title, 'explanation': 'One of them', 'kind': 'question', 'selection_mode': 'none'}})['signoff']['id']

    def test_after_each_change_the_views_are_what_their_reads_answer(self):
        ids = []
        changes = {
            'added': lambda: ids.append(self.signoff('First')), 'one more': lambda: ids.append(self.signoff('Second')),
            'a third': lambda: ids.append(self.signoff('Third')),
            'changed': lambda: self.sql('UPDATE signoffs SET status_revision=status_revision+1 WHERE id=?', ids[1]),
            'reordered': lambda: self.sql('UPDATE signoffs SET updated_sequence=(SELECT MAX(updated_sequence)+1 FROM signoffs), '
                                          "updated_at='2099-01-01T00:00:00.000000Z' WHERE id=?", ids[0]),
            'removed': lambda: self.sql("UPDATE signoffs SET state='cancelled' WHERE id=?", ids[1])}

        async def settled(page, wanted):
            for name in wanted:
                full = await anyio.to_thread.run_sync(self.full, name)
                while page.held.get(name, (None, None))[1] != full:
                    await page.view()

        async def run():
            async with Page(self.app, 'views=signoffs,nothing,attention-queue,reminders-due,reply-notifications&tags=') as page:
                await settled(page, views.KEYS)
                self.assertEqual(page.keys, views.KEYS)
                for name, change in changes.items():
                    with self.subTest(name):
                        await anyio.to_thread.run_sync(change)
                        await settled(page, ('signoffs', 'attention-queue'))
        asyncio.run(run())
        self.assertEqual(len(self.app.state.http_api.shared_views), 0)

    def test_a_current_tag_sends_nothing_an_old_one_the_full_answer_and_lost_access_a_void(self):
        self.signoff('Waits')
        tag = differences.Answer(self.full('signoffs'), views.KEYS['signoffs']).sent.tag

        async def run():
            async with Page(self.app, f'views=signoffs&tags={tag}') as current, Page(self.app, 'views=signoffs&tags=old') as old:
                self.assertIn('full', await old.view())
                await asyncio.sleep(0.3)
                self.assertTrue(current.frames.empty())
                current.held['signoffs'] = tag, await anyio.to_thread.run_sync(self.full, 'signoffs')
                await anyio.to_thread.run_sync(self.signoff, 'Another')
                message = await current.view()
                self.assertEqual((message['base'], message['keys']), (tag, {'items': 'id'}))
                await old.view()
                self.assertEqual(current.held, old.held)
                refused = mock.patch.object(self.runtime, 'require_authority', side_effect=DomainError('authority_invalid', 'No'))
                with refused:
                    self.runtime.changes.publish_wildcard()
                    self.assertEqual(await current.view(), {'view': 'signoffs', 'void': True})
                await asyncio.sleep(views.LOOK_SECONDS)
                self.runtime.changes.publish_wildcard()
                message = await current.view()
                self.assertEqual((message['base'], 'full' in message), (None, True))
        asyncio.run(run())

    def test_the_tag_of_a_start_line_is_the_one_at_which_the_stream_is_silent(self):
        self.signoff('Before the start')

        def begin(*names):
            answer = self.get('/root/start?parts=' + ','.join(names))
            return {line['part']: line for line in map(json.loads, answer.text.splitlines()) if 'part' in line}
        lines = begin('session', *views.KEYS)
        self.assertEqual({name for name, line in lines.items() if 'tag' in line}, views.KEYS.keys())
        tags = {name: lines[name]['tag'] for name in views.KEYS}

        async def run():
            async with Page(self.app, f'views={",".join(tags)}&tags={",".join(tags.values())}') as page:
                await asyncio.sleep(1)
                self.assertTrue(page.frames.empty())
                with mock.patch.object(views, 'Answer', side_effect=AssertionError('The stream has it')):
                    self.assertEqual((await anyio.to_thread.run_sync(begin, 'signoffs'))['signoffs']['tag'], tags['signoffs'])
                page.held['signoffs'] = tags['signoffs'], lines['signoffs']['body']['data']
                page.held['attention-queue'] = tags['attention-queue'], lines['attention-queue']['body']['data']
                await anyio.to_thread.run_sync(self.signoff, 'After it')
                self.assertIn((await page.view())['base'], tags.values())
        asyncio.run(run())
        with mock.patch.object(http, '_due_reminders', side_effect=DomainError('busy', 'Later')):
            line = begin('reminders-due')['reminders-due']
        self.assertEqual((line['status'], 'tag' in line), (503, False))

    def test_a_compressed_stream_gives_its_head_and_each_message_at_once(self):
        with self.runtime.database.read() as uow:
            agent = uow.connection.execute("SELECT agent_id FROM agent_profiles LIMIT 1").fetchone()[0]

        writers = []

        async def opened(port, path, *more):
            reader, writer = await asyncio.open_connection('127.0.0.1', port)
            writers.append(writer)
            writer.write('\r\n'.join((f'GET /api/root/{path} HTTP/1.1', 'Host: 127.0.0.1:18765', *more, '', '')).encode())
            head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
            return reader, dict(line.split(': ', 1) for line in head.decode().lower().splitlines()[1:] if line)

        async def chunk(reader):
            size = int(await asyncio.wait_for(reader.readline(), 5), 16)
            return (await reader.readexactly(size + 2))[:-2]

        async def run():
            server = uvicorn.Server(uvicorn.Config(self.app, host='127.0.0.1', port=0, log_level='warning', lifespan='off',
                                                   timeout_graceful_shutdown=5))
            serving = asyncio.create_task(server.serve())
            try:
                while not server.started:
                    await asyncio.sleep(0.01)
                port = server.servers[0].sockets[0].getsockname()[1]
                # The Chat has nothing to say: its head must not wait for a first message.
                for path in (f'agents/{agent}/chat/events?cursor=0', 'events'):
                    reader, headers = await opened(port, path, 'Accept-Encoding: gzip, br')
                    self.assertEqual([headers.get(name) for name in ('content-encoding', 'vary', 'cache-control', 'x-accel-buffering')],
                                     ['gzip', 'accept-encoding', 'no-store', 'no'])
                plain, headers = await opened(port, 'events')
                self.assertNotIn('content-encoding', headers)
                unpack = zlib.decompressobj(31)
                for title in ('One', 'Two'):
                    await anyio.to_thread.run_sync(self.signoff, title)
                    message = await chunk(plain)
                    self.assertTrue(message.startswith(b'id: ') and message.endswith(b'\n\n'))
                    self.assertEqual(unpack.decompress(await chunk(reader)), message)
            finally:
                for writer in writers:
                    writer.close()
                server.should_exit = True
                await serving
        asyncio.run(run())

    def test_a_version_is_built_once_for_all_connections_and_a_slow_view_holds_nothing_back(self):
        built, invoke = [], http._invoke

        async def slow(runtime, context, operation, *args, **options):
            if operation == 'signoffs_list':
                built.append(operation)
                await asyncio.sleep(0.5)
            return await invoke(runtime, context, operation, *args, **options)

        async def run():
            async with Page(self.app, 'views=signoffs') as one, Page(self.app, 'views=signoffs') as two, Page(self.app, 'views=signoffs') as three:
                pages = one, two, three
                for page in pages:
                    await page.view()
                self.assertEqual(len(built), 1)
                await anyio.to_thread.run_sync(self.signoff, 'Seen by all')
                self.assertIn('signoffs', json.loads((await asyncio.wait_for(one.frames.get(), 0.4))['data'])['kinds'])
                for page in pages:
                    await page.view()
                self.assertEqual(len(built), 2)
                full = await anyio.to_thread.run_sync(self.full, 'signoffs')
                self.assertEqual([page.held['signoffs'][1] for page in pages], [full] * 3)
        with mock.patch.object(http, '_invoke', slow):
            asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
