"""Channel mode (v3 phase 1b): the family bot's token is on disk only while the plugin and the start gate stand."""

import asyncio
import stat

import pytest

from klepa_core.host.channel import ChannelGate, channel_running


class FakeGateway:
    def __init__(self, gate_file, stops_after=0):
        self.calls = []
        self.running = False
        self.gate_file = gate_file
        self.file_at_call = {}
        self.stops_after = stops_after  # how many status calls still say running after a stop
        self.fail = set()

    async def rpc(self, method, params):
        self.calls.append((method, params))
        self.file_at_call[method] = self.gate_file.exists()
        if method in self.fail:
            raise OSError("gateway unreachable")
        if method == "channels.start":
            self.running = True
            return {"ok": True}
        if method == "channels.stop":
            return {"ok": True}
        if method == "channels.status":
            if self.stops_after > 0:
                self.stops_after -= 1
            else:
                self.running = False
            return {"channelAccounts": {"telegram": [{"accountId": "default", "running": self.running}]}}
        raise AssertionError(method)


class Events:
    def __init__(self):
        self.logged = []

    def log(self, kind, data=None):
        self.logged.append((kind, data))


@pytest.fixture
def stand(tmp_path):
    source = tmp_path / "telegram.token"
    source.write_text("123:real-token\n")
    target = tmp_path / "keys" / "channel-bot.token"
    target.parent.mkdir(mode=0o700)
    gateway = FakeGateway(target)
    events = Events()
    clock = [0.0]

    async def sleep(seconds):
        clock[0] += seconds

    gate = ChannelGate(source, target, gateway.rpc, events, mono=lambda: clock[0], sleep=sleep)
    return gate, gateway, events, target


def test_open_writes_the_token_privately_then_starts_the_channel(stand):
    gate, gateway, _, target = stand
    assert asyncio.run(gate.open()) is True
    assert target.read_text() == "123:real-token\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert gateway.calls == [("channels.start", {"channel": "telegram"})]
    assert gateway.file_at_call["channels.start"] is True
    assert gate.is_open


def test_a_failed_start_leaves_no_token_and_stops_what_it_may_have_started(stand):
    # review I1: a CLI that timed out may still have started the channel
    gate, gateway, events, target = stand
    gateway.fail.add("channels.start")
    assert asyncio.run(gate.open()) is False
    assert not target.exists()
    assert "channels.stop" in [method for method, _ in gateway.calls]
    assert not gate.is_open
    assert "channel_start_failed" in [kind for kind, _ in events.logged]


def test_a_failed_start_whose_stop_is_unconfirmed_stays_tracked(stand):
    gate, gateway, _, _ = stand
    gateway.fail.add("channels.start")
    gateway.running, gateway.stops_after = True, 10**6
    assert asyncio.run(gate.open()) is False
    assert gate.is_open  # the supervisor must still close it


def test_close_deletes_first_then_stops_and_confirms(stand):
    gate, gateway, events, target = stand
    asyncio.run(gate.open())
    assert asyncio.run(gate.close()) is True
    assert not target.exists()
    assert gateway.file_at_call["channels.stop"] is False
    assert [method for method, _ in gateway.calls] == ["channels.start", "channels.stop", "channels.status"]
    assert not gate.is_open
    assert ("channel_closed", None) in events.logged


def test_a_gateway_that_hangs_does_not_hold_the_close(tmp_path):
    """#280: the supervisor forces the stop once the close gives up, so each call has its bound."""
    source = tmp_path / "telegram.token"
    source.write_text("123:real-token\n")

    async def hangs(method, params):
        await asyncio.sleep(60)

    gate = ChannelGate(source, tmp_path / "keys" / "t", hangs, Events(), stop_wait=0.0, call_seconds=0.05)

    async def closed():
        return await asyncio.wait_for(gate.close(), 5)

    assert asyncio.run(closed()) is False


def test_close_reports_a_stop_it_cannot_confirm(stand):
    gate, gateway, events, target = stand
    asyncio.run(gate.open())
    gateway.stops_after = 10**6  # the channel keeps running
    assert asyncio.run(gate.close()) is False
    assert not target.exists()
    assert events.logged[-1][0] == "channel_stop_unconfirmed"


def test_close_with_an_unreachable_gateway_is_unconfirmed(stand):
    gate, gateway, _, target = stand
    target.write_text("stale")
    gateway.fail |= {"channels.stop", "channels.status"}
    assert asyncio.run(gate.close()) is False
    assert not target.exists()


def test_scrub_removes_a_stale_file(stand):
    gate, _, _, target = stand
    target.write_text("stale")
    gate.scrub()
    gate.scrub()  # twice is fine
    assert not target.exists()


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"channelAccounts": {"telegram": [{"running": True}]}}, True),
        ({"channelAccounts": {"telegram": [{"running": False}, {"running": True}]}}, True),
        ({"channelAccounts": {"telegram": [{"running": False}]}}, False),
        ({"channelAccounts": {"telegram": []}}, False),
        ({"channelAccounts": {}}, False),
        ({"channelAccounts": {"telegram": [{"running": "yes"}]}}, False),
    ],
)
def test_channel_running_reads_the_status_answer(answer, expected):
    assert channel_running(answer) is expected


def test_a_gateway_that_answers_slowly_is_looked_at_twice_before_its_stop_is_unconfirmed(tmp_path):
    """On a busy Mac one call takes longer than the whole wait: "still running" once is no refusal yet."""
    now, answers = [0.0], [True, False]

    async def slow(method, params):
        now[0] += 12.0
        running = answers.pop(0) if method == "channels.status" else True
        return {"channelAccounts": {"telegram": [{"running": running}]}}

    async def sleep(seconds):
        now[0] += seconds

    source = tmp_path / "telegram.token"
    source.write_text("123:real-token\n")
    gate = ChannelGate(source, tmp_path / "keys" / "t", slow, Events(), mono=lambda: now[0], sleep=sleep)
    assert asyncio.run(gate.close())
    assert gate.quiet
