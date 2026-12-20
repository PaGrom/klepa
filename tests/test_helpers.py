"""The test helpers' own guarantees."""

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
