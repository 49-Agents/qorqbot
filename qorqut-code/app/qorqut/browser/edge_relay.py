"""Private WSL socket to the Windows companion's standard streams. One bounded JSON exchange per client.

The Windows companion starts this module through the Python that runs Qorqbot in WSL, as the account that owns the
installation: ``python -I -B -u -m qorqut.browser.edge_relay``. The service reaches the socket through
``socket_folder()``, so the location is defined once, for both sides.
"""
import asyncio
import itertools
import json
from pathlib import Path
import sys

from qorqut_system import channel, locks, places, private_files
from qorqut_system.errors import PrivateFileError

SOCKET_NAME = "companion.sock"
LOCK_NAME = "listener.lock"
CLIENT_LIMIT = 262144
COMPANION_LIMIT = 12 * 1024 * 1024
PENDING_LIMIT = 32
REQUEST_SECONDS = 2
REPLY_SECONDS = 18


def socket_folder() -> Path:
    """The folder of the relay's socket, under the home folder of the account, not of the packaged service."""
    return places.user_home() / ".local/state/qorqbot/edge"


def _print_line(line):
    print(line, flush=True)


async def main(folder=None, source=None, send=None):
    """Serve the socket in ``folder`` until ``source`` ends; each request goes out through ``send`` as one JSON line."""
    folder = socket_folder() if folder is None else Path(folder)
    source = sys.stdin.buffer if source is None else source
    send = _print_line if send is None else send
    try:
        with private_files.private_umask():
            private_files.require_private_directory(folder, create=True)
    except PrivateFileError as error:
        raise RuntimeError("The Edge socket directory must be private to the Qorqbot user") from error
    guard = locks.open_lock(folder, LOCK_NAME)
    try:
        try:
            guard.acquire(wait=False)
        except BlockingIOError as error:
            raise RuntimeError("Another Edge relay is already listening for this Qorqbot user") from error
        await _serve(folder / SOCKET_NAME, source, send)
    finally:
        guard.close()


async def _serve(path, source, send):
    pending, sequence = {}, itertools.count(1)
    loop = asyncio.get_running_loop()

    async def client(reader, writer):
        key = next(sequence)
        try:
            if len(pending) >= PENDING_LIMIT:
                return
            request = json.loads(await asyncio.wait_for(reader.readline(), REQUEST_SECONDS))
            reply = pending[key] = loop.create_future()
            send(json.dumps({"id": key, "request": request}))
            writer.write(await asyncio.wait_for(reply, REPLY_SECONDS))
            await writer.drain()
        except (ValueError, OSError, TimeoutError):
            pass
        finally:
            pending.pop(key, None)
            writer.close()

    listener = channel.listen(path)
    try:
        server = await asyncio.start_unix_server(client, sock=listener, limit=CLIENT_LIMIT)
    except BaseException:
        listener.close()
        raise
    try:
        reader = asyncio.StreamReader(limit=COMPANION_LIMIT)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), source)
        async with server:
            while line := await reader.readline():
                message = json.loads(line)
                reply = pending.get(message["id"])
                if reply and not reply.done():
                    reply.set_result(line)
    finally:
        server.close()
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(main())
