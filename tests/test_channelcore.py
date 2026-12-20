"""The channel Core (#442 PR 2): `run_service` in channel mode in the plain suite, its gateway's side stubbed at the
app's factories and the plugin scripted over the real socket."""

import asyncio

from channelcore import ChannelCore
from helpers import MEMBER, query, wait_until
from klepa_core.host.supervisor import HostTiming

FAST = HostTiming(tick=0.05, hold_after=1.0, channel_status=0.2, process_check=0.1)


async def test_core_starts_in_channel_mode_and_opens_the_channel_after_the_gate(channel_config, monkeypatch, fake_tg):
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
