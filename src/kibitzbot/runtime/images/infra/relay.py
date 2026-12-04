"""Relay from a TCP port on the Harness network to the Orchestrator's MCP Unix socket.

The relay only moves bytes; authentication, the endpoint path check and the execution
record are the Orchestrator's MCP server's job.

    RELAY_PORT=8080  RELAY_SOCKET=/sock/mcp.sock
"""

import asyncio
import os

PORT = int(os.environ.get("RELAY_PORT", "8080"))
SOCKET = os.environ.get("RELAY_SOCKET", "/sock/mcp.sock")


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


async def handle(reader, writer):
    try:
        up_reader, up_writer = await asyncio.open_unix_connection(SOCKET)
    except OSError:
        writer.close()
        return
    await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", PORT)  # noqa: S104
    print("relay ready", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
