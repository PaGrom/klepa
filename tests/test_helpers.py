"""The test helpers' own guarantees."""

import itertools
import sys
import types

import helpers


def test_ports_picked_together_are_distinct_and_held_until_all_are_picked(monkeypatch):
    """#574: every socket stays bound until the last port is picked, and a port handed out again is skipped."""
    handed = iter([40001, 40001, 40002, 40001, 40003])
    made: list = []

    class Fake:
        def __init__(self):
            self.open = True
            made.append(self)

        def bind(self, address):
            pass

        def getsockname(self):
            assert all(sock.open for sock in made), "a socket was freed before every port was picked"
            return ("127.0.0.1", next(handed))

        def close(self):
            self.open = False

    monkeypatch.setattr(helpers, "socket", types.SimpleNamespace(socket=Fake))
    assert helpers.free_ports(3) == [40001, 40002, 40003]
    assert not any(sock.open for sock in made)


def test_a_gateways_block_of_ports_is_free_and_apart_from_other_workers(monkeypatch):
    """#537: a stand's local search, at its gateway's port + 5, found the port taken by another worker's stand."""
    from helpers import GATEWAY_PORTS, free_gateway_port

    blocks = []
    for worker in ("gw0", "gw1", "gw3"):
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
        blocks.append(free_gateway_port())
    monkeypatch.setenv("KLEPA_TEST_BESIDE", "1")  # a small run beside another one
    for worker in ("gw0", "gw2"):
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
        blocks.append(free_gateway_port())
    for low, high in itertools.pairwise(blocks):
        assert low + GATEWAY_PORTS <= high
    assert blocks[-1] + GATEWAY_PORTS < 49_152  # below what the system hands out


def test_a_block_with_a_taken_port_is_skipped(monkeypatch):
    import socket

    from helpers import GATEWAY_PORTS, free_gateway_port

    # a worker whose blocks no live run on a Mac has; Linux hands out ports from 32768 on, so there one below them
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1" if sys.platform == "linux" else "gw4")
    monkeypatch.setattr("random.shuffle", lambda blocks: None)
    first = free_gateway_port()
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", first + 5))
        assert free_gateway_port() >= first + GATEWAY_PORTS
