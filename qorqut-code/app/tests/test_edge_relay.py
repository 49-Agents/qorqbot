"""The Edge relay: one bounded JSON exchange per client between the service's socket and the companion's streams."""
import asyncio
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from qorqut.browser import edge_relay
from qorqut_system import channel, places


@unittest.skipIf(sys.platform == "win32", "the relay runs in WSL, on Linux")
class EdgeRelayTest(unittest.TestCase):
    def setUp(self):
        # A short path: a socket path is limited to about 108 bytes.
        self.folder = Path(tempfile.mkdtemp(dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.folder.chmod(0o700)

    def exchange(self, request_line):
        """Connect a client in a worker thread; the awaited result is the line it reads."""
        def run():
            with channel.connect(self.folder / edge_relay.SOCKET_NAME, timeout=5) as client:
                client.sendall(request_line)
                with client.makefile("rb") as stream:
                    return stream.readline()
        return asyncio.to_thread(run)

    async def wait_for_socket(self, task):
        socket_path = self.folder / edge_relay.SOCKET_NAME
        for _ in range(200):
            if socket_path.is_socket():
                return
            if task.done():
                task.result()
            await asyncio.sleep(0.025)
        self.fail("The relay did not start listening")

    def test_a_request_goes_to_the_companion_and_its_reply_comes_back(self):
        async def scenario():
            read_end, write_end = os.pipe()
            source = os.fdopen(read_end, "rb", buffering=0)
            lines = []
            task = asyncio.create_task(edge_relay.main(self.folder, source, lines.append))
            try:
                await self.wait_for_socket(task)
                client = asyncio.ensure_future(self.exchange(b'{"op": "tabs"}\n'))
                for _ in range(200):
                    if lines:
                        break
                    await asyncio.sleep(0.025)
                self.assertEqual(len(lines), 1)
                request = json.loads(lines[0])
                self.assertEqual(request, {"id": request["id"], "request": {"op": "tabs"}})
                self.assertIsInstance(request["id"], int)
                reply = json.dumps({"id": request["id"], "result": []}).encode() + b"\n"
                os.write(write_end, reply)
                self.assertEqual(await asyncio.wait_for(client, 5), reply)
                os.close(write_end)
                write_end = None
                await asyncio.wait_for(task, 5)
                self.assertFalse((self.folder / edge_relay.SOCKET_NAME).exists())
            finally:
                if write_end is not None:
                    os.close(write_end)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                source.close()
        asyncio.run(scenario())

    def test_a_second_relay_on_the_same_folder_is_refused_while_the_first_runs(self):
        async def scenario():
            read_end, write_end = os.pipe()
            source = os.fdopen(read_end, "rb", buffering=0)
            first = asyncio.create_task(edge_relay.main(self.folder, source, lambda line: None))
            try:
                await self.wait_for_socket(first)
                with self.assertRaises(RuntimeError) as error:
                    await edge_relay.main(self.folder, source, lambda line: None)
                self.assertIn("already listening", str(error.exception))
                self.assertFalse(first.done())
            finally:
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
                os.close(write_end)
                source.close()
        asyncio.run(scenario())

    def test_a_folder_with_group_or_other_access_is_refused(self):
        self.folder.chmod(0o755)
        with self.assertRaises(RuntimeError) as error:
            asyncio.run(edge_relay.main(self.folder, io.BytesIO(), lambda line: None))
        self.assertEqual(str(error.exception), "The Edge socket directory must be private to the Qorqbot user")
        self.assertFalse((self.folder / edge_relay.SOCKET_NAME).exists())

    def test_the_socket_folder_is_under_the_home_folder_of_the_account(self):
        folder = edge_relay.socket_folder()
        self.assertTrue(str(folder).endswith(".local/state/qorqbot/edge"))
        self.assertTrue(str(folder).startswith(str(places.user_home())))


if __name__ == "__main__":
    unittest.main()
