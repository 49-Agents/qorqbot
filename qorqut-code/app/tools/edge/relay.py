"""Private WSL socket to the Windows companion's standard streams. One bounded JSON exchange per client."""
import asyncio
import fcntl
import itertools
import json
import os
from pathlib import Path
import sys


async def main():
    os.umask(0o077)
    directory = Path.home() / ".local/state/qorqbot/edge"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise RuntimeError("The Edge socket directory must be private to the Qorqbot user")
    guard = (directory / "listener.lock").open("a")
    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    path = directory / "companion.sock"
    path.unlink(missing_ok=True)
    pending, sequence = {}, itertools.count(1)
    loop = asyncio.get_running_loop()

    async def client(reader, writer):
        key = next(sequence)
        try:
            if len(pending) >= 32:
                return
            request = json.loads(await asyncio.wait_for(reader.readline(), 2))
            reply = pending[key] = loop.create_future()
            print(json.dumps({"id": key, "request": request}), flush=True)
            writer.write(await asyncio.wait_for(reply, 18))
            await writer.drain()
        except (ValueError, OSError, TimeoutError):
            pass
        finally:
            pending.pop(key, None)
            writer.close()

    server = await asyncio.start_unix_server(client, path=path, limit=262144)
    try:
        reader = asyncio.StreamReader(limit=12 * 1024 * 1024)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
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
