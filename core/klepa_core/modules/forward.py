"""A way out for a protocol that is not HTTP (#635): one port of 127.0.0.1 that leads to one host of a module's
manifest. The bytes are the module's and the host's; where they may go is the proxy's to say."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from ..host.egress import EgressProxy, Refused, Target

MAX_CONNECTIONS = 4

log = logging.getLogger(__name__)


class Forwarder:
    def __init__(self, proxy: EgressProxy, host: str, port: int) -> None:
        self.proxy = proxy
        self.target = Target(host, port)
        self._connections = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> int:
        """The port it listens on."""
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        return int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
            server.close_clients()
            await server.wait_closed()

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._connections >= MAX_CONNECTIONS:
            writer.close()
            return
        self._connections += 1
        try:
            far_reader, far_writer = await self.proxy.open(self.target)
            with contextlib.closing(far_writer):
                await self.proxy.carry((reader, writer), (far_reader, far_writer))
        except Refused as refused:
            if refused.status == 403:
                self.proxy.denied(self.target, refused.reason)
        except Exception as exc:  # one broken connection never touches the others
            log.debug("a module's connection ended with %s", type(exc).__name__)
        finally:
            self._connections -= 1
            writer.close()
