"""The channel Core (#442 PR 2): `run_service` in channel mode in the plain suite, its gateway's side stubbed at the
app's factories and the plugin scripted over the real socket."""

import asyncio
<<<<<<< HEAD
=======
import json
>>>>>>> origin/main
import re
from pathlib import Path

import pytest

<<<<<<< HEAD
import fakeadapter
from channelcore import ChannelCore
from helpers import MEMBER, query, wait_until
from klepa_core.host import openclaw
=======
import channelcore
import fakeadapter
from channelcore import ChannelCore
from helpers import MEMBER, query, wait_until
from klepa_core.gatekeeper.service import Gatekeeper
from klepa_core.host import openclaw
from klepa_core.host.adapter import AdapterServer
>>>>>>> origin/main
from klepa_core.host.supervisor import HostTiming

FAST = HostTiming(tick=0.05, hold_after=1.0, channel_status=0.2, process_check=0.1)


async def test_core_starts_and_opens_the_channel_after_the_gate(channel_config, monkeypatch, fake_tg):
    async with ChannelCore(channel_config(), monkeypatch, fake_tg) as core:
        assert core.state() == "RUNNING"
        steps = [step for step, _ in core.calls]
        assert steps.index("probe") < steps.index("model_probe") < steps.index("channels.start")
        assert core.cfg.channel_token_path.exists()
        assert core.cfg.channel_token_path.stat().st_mode & 0o777 == 0o600
        assert core.unexpected == []  # nothing reached OpenClaw's command line


async def test_a_members_text_dispatched_by_the_plugin_becomes_a_ledger_row(channel_config, monkeypatch, fake_tg):
    async with ChannelCore(channel_config(), monkeypatch, fake_tg) as core:
        status, answer = await core.send(fake_tg.add_text(MEMBER, "hello"))
        assert status == 200
        assert answer.get("handled") is not True
        rows = query(core.cfg, "SELECT kind, chat_id, answered_at FROM host_message WHERE kind = 'text'")
        assert [tuple(row) for row in rows] == [("text", MEMBER, None)]


async def test_a_stale_heartbeat_holds_the_host_and_closes_the_channel(channel_config, monkeypatch, fake_tg):
    async with ChannelCore(channel_config(), monkeypatch, fake_tg, timing=FAST) as core:
        core.plugin.beating = False
        await wait_until(lambda: core.state() == "HOLD", timeout=10)
        await wait_until(lambda: ("channels.stop", {"channel": "telegram"}) in core.calls, timeout=10)
        assert not core.cfg.channel_token_path.exists()  # the token goes first, so nothing polls in between
        assert not core.channel_running


async def test_core_stops_cleanly(channel_config, monkeypatch, fake_tg):
    async with ChannelCore(channel_config(), monkeypatch, fake_tg) as core:
        core.stop.set()
        await asyncio.wait_for(core.core, 10)
        assert core.events()[-1] == "core_stopped"


async def test_a_heartbeat_core_never_answers_does_not_hold_the_stop(channel_config, monkeypatch, fake_tg):
    """#566: a connection asyncio accepts just as Core's socket closes is forgotten (`Server._attach`), still open, and
    nobody answers it; the scripted plugin's last heartbeat then held the test for 300 s."""
    core = await ChannelCore(channel_config(), monkeypatch, fake_tg).__aenter__()
    lost = asyncio.Event()

    async def never_answered():
        lost.set()
        await asyncio.Event().wait()

    core.plugin.heartbeat = never_answered
    await asyncio.wait_for(lost.wait(), 10)
    async with asyncio.timeout(15):
        await core.__aexit__(None, None, None)
    assert core.core.done()


async def test_the_scripted_plugin_gives_a_heartbeat_up_when_the_real_one_does(short_dir, monkeypatch):
    source = (Path(openclaw.__path__[0]) / "adapter" / "index.ts").read_text(encoding="utf-8")
    real = int(re.search(r"REQUEST_TIMEOUT_MS = ([\d_]+)", source)[1])
    assert real / 1000 == fakeadapter.HEARTBEAT_SECONDS

    async def silent(reader, writer):
        await reader.read()  # until the plugin hangs up
        writer.close()

    monkeypatch.setattr(fakeadapter, "HEARTBEAT_SECONDS", 0.2)
    server = await asyncio.start_unix_server(silent, str(short_dir / "a.sock"))
    async with server:
        heartbeat = asyncio.create_task(fakeadapter.FakeAdapter(short_dir / "a.sock", b"key").heartbeat())
        await asyncio.wait({heartbeat}, timeout=10)
        gave_up = heartbeat.done()
        heartbeat.cancel()  # else the server's close would wait for it, 300 s
        assert gave_up
        with pytest.raises(TimeoutError):
            await heartbeat
<<<<<<< HEAD
=======


async def test_a_plugin_without_the_model_request_guard_keeps_the_channel_stopped(channel_config, monkeypatch, fake_tg):
    """#564: the gate holds the scripted plugin to the reference table, as it holds the real one."""
    soon = HostTiming(tick=0.05, first_heartbeat=3.0, channel_status=0.2, process_check=0.1)
    without = {"start_running": False, "lacks": ("transforms:files",), "timing": soon}
    core = ChannelCore(channel_config(), monkeypatch, fake_tg, **without)
    async with core:
        await wait_until(lambda: core.state() == "STOPPED", timeout=20)
        last = json.loads(query(core.cfg, "SELECT data FROM event_log WHERE kind = 'host_state'")[-1]["data"])
        assert last["reason"] == "heartbeat:hook:transforms:files"
        assert not core.channel_running
        assert not core.cfg.channel_token_path.exists()


def test_the_scripted_plugin_lists_what_the_real_one_does():
    source = (Path(openclaw.__path__[0]) / "adapter" / "index.ts").read_text(encoding="utf-8")
    listed = set(re.findall(r'^export const \w+_REGISTRATION = "([^"]+)"', source, re.MULTILINE))
    for name in ("HOOKS", "CHANNEL_HOOKS"):
        block = re.search(rf"^export const {name} = \[(.*?)\] as const", source, re.MULTILINE | re.DOTALL)
        listed |= set(re.findall(r'^\s*"(\w+)"', block[1], re.MULTILINE))
    assert {*fakeadapter.HOOKS, *fakeadapter.CHANNEL_REGISTRATIONS} == listed


async def test_a_core_that_broke_down_fails_the_test(channel_config, monkeypatch, fake_tg):
    async def broken(self, *args, **kw):
        await go.wait()
        raise RuntimeError("Core broke down")

    go = asyncio.Event()
    monkeypatch.setattr(Gatekeeper, "copy_forever", broken)
    core = await ChannelCore(channel_config(), monkeypatch, fake_tg).__aenter__()
    go.set()
    await wait_until(lambda: core.core.done(), timeout=10)
    with pytest.raises(ExceptionGroup) as broke:
        await core.__aexit__(None, None, None)
    assert broke.group_contains(RuntimeError, match="Core broke down")


async def test_a_heartbeat_core_failed_fails_the_test(channel_config, monkeypatch, fake_tg):
    core = await ChannelCore(channel_config(), monkeypatch, fake_tg).__aenter__()

    def broken(self, boot_id, message):
        raise RuntimeError("Core is broken")

    monkeypatch.setattr(AdapterServer, "_heartbeat", broken)
    await wait_until(lambda: core._beat.done(), timeout=10)
    with pytest.raises(AssertionError, match="heartbeat"):
        await core.__aexit__(None, None, None)


async def test_a_hand_over_the_stand_itself_failed_fails_the_test(channel_config, monkeypatch, fake_tg):
    def broken(*args, **kw):
        raise KeyError("a bug in the facts")

    monkeypatch.setattr(channelcore, "facts_of", broken)
    core = await ChannelCore(channel_config(), monkeypatch, fake_tg).__aenter__()
    fake_tg.add_text(MEMBER, "hello")
    await wait_until(lambda: core.failed, timeout=10)
    with pytest.raises(AssertionError, match="a bug in the facts"):
        await core.__aexit__(None, None, None)


async def test_a_hand_over_core_failed_fails_the_test(channel_config, monkeypatch, fake_tg):
    """#565: the relay goes on after a 500, as OpenClaw does, so a test that asserts an absence would pass on one."""

    async def broken(self, message):
        raise RuntimeError("Core is broken")

    monkeypatch.setattr(AdapterServer, "_channel_dispatch", broken)
    core = await ChannelCore(channel_config(), monkeypatch, fake_tg).__aenter__()
    fake_tg.add_text(MEMBER, "hello")
    await wait_until(lambda: core.failed, timeout=10)
    with pytest.raises(AssertionError, match="500"):
        await core.__aexit__(None, None, None)
>>>>>>> origin/main
