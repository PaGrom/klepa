"""Acceptance scenarios for stage 1c, Core's side (docs/architecture.md: Testing).

Channel mode (#442): Core runs with its gateway's side stubbed and the scripted plugin on its socket (tests/
channelcore.py). The scenarios of v2's host API (a fake OpenClaw polling Core's fake Bot API) went with it; their
channel twins are the live suite's (tests/test_gateway_live.py) and the channel plain tests, named in #442 PR 2.
"""

import json

import pytest

from channelcore import ChannelCore, channel_run_until
from helpers import BASE_CONFIG, OWNER, query, sent_texts, wait_until, with_service_bot
from klepa_core import db
from klepa_core.app import init_layout
from klepa_core.host import replay
from klepa_core.host.adapter import sign_body
from klepa_core.host.supervisor import HostTiming

HOLD = "I'm under maintenance right now. I saved your message and will answer later."
FAST = HostTiming(tick=0.05, channel_status=0.2, process_check=0.1)


@pytest.fixture
def host_cfg(channel_config, install, service_tg):
    cfg = channel_config(base=with_service_bot(BASE_CONFIG, install["service_token_file"], service_tg.url))
    init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    conn.close()
    return cfg


def alerts(service_tg):
    return [text for text in sent_texts(service_tg) if text.startswith("⚠️")]


async def test_unsigned_adapter_messages_change_nothing(host_cfg, fake_tg, monkeypatch):
    # Scenario 14: a control message without the adapter's signature, or with another key's.
    async with ChannelCore(host_cfg, monkeypatch, fake_tg, timing=FAST) as core:
        assert core.plugin is not None
        forged = {
            "type": "turn_start",
            "boot_id": core.plugin.boot_id,
            "seq": 1_000_000,
            "run_id": "forged",
            "sender_id": str(OWNER),
            "chat_id": str(OWNER),
            "session_key": core.session_key(OWNER),
        }
        body = json.dumps(forged).encode()
        assert (await core.plugin.post(body, None))[0] == 401
        assert (await core.plugin.post(body, sign_body(b"x" * 32, body)))[0] == 401
        beat = json.dumps({"type": "heartbeat", "boot_id": "intruder-boot", "seq": 1}).encode()
        assert (await core.plugin.post(beat, None))[0] == 401
        dispatch = json.dumps({"type": "dispatch", "boot_id": core.plugin.boot_id, "seq": 1_000_001}).encode()
        assert (await core.plugin.post(dispatch, None))[0] == 401
        assert core.state() == "RUNNING"
    assert query(host_cfg, "SELECT * FROM host_run WHERE run_id='forged'") == []


async def test_pause_and_resume_from_the_service_bot(host_cfg, fake_tg, service_tg, monkeypatch):
    def last_status(button):
        for item in reversed(service_tg.sent):
            row = (item["params"].get("reply_markup") or {}).get("inline_keyboard", [[]])[0]
            if [b["text"] for b in row] == ["Status", button]:
                return item, row[1]
        return None

    monkeypatch.setattr(replay, "SPOOL_GRACE_SECONDS", 0.1)  # seconds instead of the run's 15 s on its way
    monkeypatch.setattr(replay, "TICK_SECONDS", 0.05)
    async with ChannelCore(host_cfg, monkeypatch, fake_tg, timing=FAST) as core:
        service_tg.add_text(OWNER, "/status")
        await wait_until(lambda: last_status("Pause") is not None)
        status, pause = last_status("Pause")
        assert status["params"]["text"].startswith("✅ All good · host: running")
        service_tg.press(OWNER, status["message"], pause["callback_data"])
        await wait_until(lambda: core.state() == "HOLD")
        fake_tg.add_text(OWNER, "hello")
        await wait_until(lambda: last_status("Resume") is not None)
        paused, resume = last_status("Resume")
        assert "host: paused" in paused["params"]["text"]
        await wait_until(lambda: HOLD in sent_texts(fake_tg), timeout=5)
        service_tg.press(OWNER, paused["message"], resume["callback_data"])
        # channel mode: the message kept during the pause goes to the model by Core's replay through the agent RPC
        await wait_until(lambda: any(params.get("message") == "hello" for step, params in core.calls if step == "job"))
    [replayed] = [params for step, params in core.calls if step == "job"]
    assert replayed["sessionKey"] == core.session_key(OWNER)
    assert replayed["deliver"] is True


@pytest.mark.parametrize("content", [b"", b"\xff\xfe" * 30])  # left empty by a crash; not even text
async def test_broken_host_secrets_turn_the_host_off_and_core_runs_on(
    host_cfg, fake_tg, service_tg, monkeypatch, content
):
    host_cfg.host_token_path.parent.mkdir(mode=0o700, exist_ok=True)
    host_cfg.host_token_path.write_bytes(content)
    host_cfg.host_token_path.chmod(0o600)
    await channel_run_until(
        host_cfg,
        monkeypatch,
        fake_tg,
        lambda: any("secrets:KeyFileError" in text for text in alerts(service_tg)),
        timeout=10,
    )
    assert "host_off" in [row["kind"] for row in query(host_cfg, "SELECT kind FROM event_log")]
