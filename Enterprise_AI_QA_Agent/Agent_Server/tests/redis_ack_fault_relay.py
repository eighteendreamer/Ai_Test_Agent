"""Loopback wire gate for the original ownership-checked Redis ACK."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import json
from urllib.parse import urlsplit

from redis._parsers.resp2 import _AsyncRESP2Parser
from redis.asyncio.connection import Connection
from redis.exceptions import ConnectionError as RedisConnectionError

from src.infrastructure.redis_task_scripts import CONTROL


@dataclass
class AckGate:
    url: str = ""
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    blocked: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    disconnects: list = field(default_factory=list)


@asynccontextmanager
async def redis_ack_gate(redis_url, *, stream, group, consumer, output):
    """Forward real requests/replies; never manufacture an ACK response.

    Redis 8.1.0's RESP2 parser/Connection.pack_command handle the SDK's
    command arrays. Server replies remain raw, including RESP3 and errors.
    Only test-owned loopback connections are accepted; no Redis setting changes.
    """
    origin = urlsplit(redis_url)
    assert origin.scheme == "redis" and origin.hostname in {"127.0.0.1", "localhost", "::1"}
    gate, handlers = AckGate(), set()
    target = [b"EVAL", CONTROL.encode(), b"1", stream.encode(), group.encode(), consumer.encode()]

    async def accept(reader, writer):
        handler = asyncio.current_task()
        handlers.add(handler)
        upstream, operations = None, []
        # Use the installed SDK codec rather than implementing a RESP parser.
        codec = Connection(protocol=2, decode_responses=False)
        codec._reader = reader
        parser = _AsyncRESP2Parser(socket_read_size=65536)
        parser.on_connect(codec)
        try:
            replies, upstream = await asyncio.open_connection(origin.hostname, origin.port or 6379)

            async def requests():
                while True:
                    try:
                        command = await parser.read_response(disable_decoding=True)
                    except RedisConnectionError:
                        if reader.at_eof():
                            return
                        raise
                    assert isinstance(command, list) and command and all(isinstance(v, bytes) for v in command)
                    if len(command) == 9 and command[:6] == target and command[7] == b"ack":
                        gate.blocked.append({"stream": stream, "group": group, "consumer": consumer,
                            "message_id": command[6].decode(), "action": "ack"})
                        gate.entered.set()
                        await gate.release.wait()
                        return  # Withheld ACK is never sent, even during teardown.
                    upstream.writelines(codec.pack_command(*command))
                    await upstream.drain()

            async def responses():
                while chunk := await replies.read(65536):
                    writer.write(chunk)
                    await writer.drain()

            operations = [asyncio.create_task(requests()), asyncio.create_task(responses())]
            done, _ = await asyncio.wait(operations, return_when=asyncio.FIRST_COMPLETED)
            for operation in done:
                await operation
        except (ConnectionResetError, BrokenPipeError) as exc:
            gate.disconnects.append(type(exc).__name__)
        except Exception as exc:
            gate.errors.append(type(exc).__name__)
        finally:
            for operation in operations:
                operation.cancel()
            await asyncio.gather(*operations, return_exceptions=True)
            parser.on_disconnect()
            for channel in (writer, upstream):
                if channel is not None:
                    channel.close()
                    try:
                        await channel.wait_closed()
                    except (ConnectionResetError, BrokenPipeError) as exc:
                        gate.disconnects.append(type(exc).__name__)
            handlers.discard(handler)

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    credentials = origin.netloc.rsplit("@", 1)[0] + "@" if "@" in origin.netloc else ""
    gate.url = origin._replace(netloc=credentials + f"127.0.0.1:{port}").geturl()
    try:
        yield gate
    finally:
        server.close()
        await server.wait_closed()
        gate.release.set()
        for handler in tuple(handlers):
            handler.cancel()
        await asyncio.gather(*tuple(handlers), return_exceptions=True)
        output.write_text(json.dumps({"blocked": gate.blocked, "errors": gate.errors,
            "disconnects": gate.disconnects}, indent=2), encoding="utf-8")
        assert not gate.errors, gate.errors
