"""A port of a module's own for a protocol that is not HTTP (#635): bytes to one host, by the proxy's rules."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from helpers import wait_until
from klepa_core.events import EventLog
from klepa_core.host.egress import EgressProxy, open_tcp
from klepa_core.modules.bundle import BundleRefused, read_bundle
from klepa_core.modules.forward import MAX_CONNECTIONS, Forwarder
from klepa_core.modules.process import ModuleProcess
from klepa_core.processing.sandbox import sandbox_available
from modules_kit import serving, write_bundle

HOST = ("imap.example.org", 993)


class Far:
    """The host at the other end: it says hello, sends back what it gets, and says bye when the other side is done."""

    def __init__(self):
        self.open, self.asked, self.addresses = 0, [], ["93.184.216.34"]

    async def start(self):
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def serve(self, reader, writer):
        self.open += 1
        try:
            writer.write(b"* OK\r\n")
            while data := await reader.read(65536):
                writer.write(data)
            writer.write(b"bye")
            await writer.drain()
        except OSError:
            pass
        finally:
            self.open -= 1
            writer.close()

    async def resolve(self, host, port):
        self.asked.append((host, port))
        if self.addresses is None:
            raise OSError("no such name")
        return self.addresses

    async def connect(self, address, port):
        return await open_tcp("127.0.0.1", self.port)

    def proxy(self, conn, allow=(HOST,)):
        return EgressProxy(0, allow, EventLog(conn), resolve=self.resolve, connect=self.connect, quiet=True)


@pytest.fixture
async def far():
    far = Far()
    await far.start()
    yield far
    far.server.close()
    far.server.close_clients()


@asynccontextmanager
async def forwarding(proxy, host=HOST):
    forwarder = Forwarder(proxy, *host)
    port = await forwarder.start()
    try:
        yield port
    finally:
        await forwarder.stop()


async def read(reader, count=-1):
    return await asyncio.wait_for(reader.read(count) if count < 0 else reader.readexactly(count), 5)


async def test_bytes_go_both_ways_and_ends_are_passed_on(core_db, far):
    async with forwarding(far.proxy(core_db[1])) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        assert await read(reader, 6) == b"* OK\r\n"
        sent = bytes(range(256)) * 1000
        writer.write(sent)
        assert await read(reader, len(sent)) == sent
        writer.write_eof()
        assert await read(reader) == b"bye"
        writer.close()
    assert far.asked == [HOST]


@pytest.mark.parametrize("addresses", [["10.0.0.5"], ["93.184.216.34", "127.0.0.1"], [], None])
async def test_it_goes_where_the_proxy_lets_it(core_db, far, addresses, caplog):
    far.addresses = addresses
    async with forwarding(far.proxy(core_db[1])) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        assert await read(reader) == b""
        writer.close()
    assert far.open == 0
    assert HOST[0] not in caplog.text


async def test_a_host_the_proxy_does_not_have_is_refused(core_db, far):
    async with forwarding(far.proxy(core_db[1], allow=[("other.example.org", 993)])) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        assert await read(reader) == b""
        writer.close()
    assert far.asked == []


async def test_at_most_4_connections(core_db, far):
    assert MAX_CONNECTIONS == 4
    async with forwarding(far.proxy(core_db[1])) as port:
        held = [await asyncio.open_connection("127.0.0.1", port) for _ in range(4)]
        for reader, _ in held:
            await read(reader, 6)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        assert await read(reader) == b""
        writer.close()
        held[0][1].close()
        await wait_until(lambda: far.open == 3)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        assert await read(reader, 6) == b"* OK\r\n"
        for one in [writer, *(writer for _, writer in held)]:
            one.close()


async def test_stop_closes_them(core_db, far):
    async with forwarding(far.proxy(core_db[1])) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await read(reader, 6)
    assert await read(reader) == b""
    writer.close()
    await wait_until(lambda: far.open == 0)
    with pytest.raises(ConnectionRefusedError):
        await asyncio.open_connection("127.0.0.1", port)


def test_a_module_has_at_most_20_hosts(tmp_path):
    def hosts(count):
        names = ", ".join(f'"h{n}.example.org:993"' for n in range(count))
        root = tmp_path / str(count)
        return read_bundle(
            write_bundle(root, change=[('hosts = ["api.example.org:443"]', f"hosts = [{names}]")]), forbidden_hosts=()
        ).hosts

    assert len(hosts(20)) == 20
    with pytest.raises(BundleRefused, match="at most 20"):
        hosts(21)


@pytest.mark.skipif(not sandbox_available(), reason="sandbox-exec exists on macOS only")
async def test_a_module_reaches_its_forwarders_and_its_proxy_only(core_db, far, tmp_path):
    body = """
        import socket

        def call(name, args, id):
            place = args["place"]
            ports = json.loads(os.environ["KLEPA_FORWARD"])
            if place == "ports":
                return text(json.dumps(ports))
            port = ports.get(place) or int(place)
            try:
                with socket.create_connection(("127.0.0.1", port), 5) as one:
                    if place in ports:
                        one.sendall(b"ping")
                        one.shutdown(socket.SHUT_WR)
                        return text(one.makefile("rb").read().decode())
                    return text("connected")
            except OSError as error:
                return text(type(error).__name__)
    """
    hosts = 'hosts = ["api.example.org:443", "imap.example.org:993"]'
    root = write_bundle(
        tmp_path / "bundle",
        change=[('hosts = ["api.example.org:443"]', hosts)],
        files={"server.py": serving(body)},
    )
    bundle = read_bundle(root, forbidden_hosts=())
    (tmp_path / "running").mkdir()
    built = []
    process = ModuleProcess(
        bundle,
        tmp_path / "data" / "demo" / "1",
        python=Path(os.path.realpath(sys._base_executable)),
        running=tmp_path / "running",
        proxy=lambda: built.append(far.proxy(core_db[1], allow=bundle.hosts)) or built[0],
    )

    async def look(place):
        return (await process.call("look", {"place": place})).text

    try:
        await process.start()
        ports = json.loads(await look("ports"))
        assert list(ports) == ["imap.example.org:993"]
        assert await look("imap.example.org:993") == "* OK\r\npingbye"
        assert await look(str(built[0].port)) == "connected"
        assert await look(str(far.port)) == "PermissionError"  # any other port of this Mac
    finally:
        await process.stop()
    with pytest.raises(ConnectionRefusedError):
        await asyncio.open_connection("127.0.0.1", ports["imap.example.org:993"])
