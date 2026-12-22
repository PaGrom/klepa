"""Stage 4c part 4B: the HOLD of restore (spec 9.1 steps 1, 7 and 8; acceptance 22). After a restore Core only
journals what people send and answers them once with a fixed text; the owner gets the report with a button, and only
that button lets Core go on, serving what was journalled meanwhile. Core has a channel host (#442): a host-less Core
never holds; OpenClaw's side is stubbed (tests/channelcore.py) and the hold's own poller reads the fake Telegram."""

import asyncio
import contextlib
import sqlite3
from contextlib import closing

from channelcore import ChannelCore, channel_kill_at, channel_run_until
from helpers import BASE_CONFIG, MEMBER, OWNER, STRANGER, evidence_rows, pdf, query, sent_texts, with_service_bot
from klepa_core import db
from klepa_core.app import init_layout
from klepa_core.journal import InboundJournal
from klepa_core.restore import Report


def journal_rows(cfg, sql):
    with closing(sqlite3.connect(cfg.journal_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql).fetchall()


HOLD_TEXT = "I'm under maintenance right now. I saved your message and will answer later."


def held_cfg(channel_config, install, service_tg, *, bound=True):
    cfg = channel_config(base=with_service_bot(BASE_CONFIG, install["service_token_file"], service_tg.url))
    init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    if bound:
        conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    conn.close()
    return enter_hold(cfg)


def enter_hold(cfg):
    """A restore's marker in core.db: the next start of Core holds until the owner leaves it."""
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    report = Report(
        epoch=1,
        generation=3,
        snapshot_at="2027-01-15T02:30:00.000+00:00",
        window_hours=7,
        hides_applied=1,
        window_messages={"member": 2},
        members=[{"name": "Owner", "role": "owner"}, {"name": "Member", "role": "member"}],
    )
    conn.execute(
        "INSERT INTO restore(epoch, at, generation, typed_generation, typed_seq, rollback, state, report) "
        "VALUES (1, 't', 3, 3, 0, 0, 'hold', ?)",
        (report.to_json(),),
    )
    conn.close()
    return cfg


def report_message(service_tg):
    for item in service_tg.sent:
        markup = item["params"].get("reply_markup")
        if markup and "Snapshot #3" in item["params"]["text"]:
            return item
    return None


def leave_button(item):
    row = item["params"]["reply_markup"]["inline_keyboard"][0]
    return next(button["callback_data"] for button in row if button["text"] == "Leave the restore")


def hold_replies(fake_tg, chat):
    return [item for item in fake_tg.sent if item["params"]["chat_id"] == chat and item["params"]["text"] == HOLD_TEXT]


async def until(condition, task, timeout=15.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if task.done():
            task.result()
            raise AssertionError("Core stopped before the condition was reached")
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.05)


async def test_the_hold_answers_once_and_serves_after_the_button(
    fake_tg, service_tg, channel_config, install, monkeypatch
):
    cfg = held_cfg(channel_config, install, service_tg)
    fake_tg.add_text(MEMBER, "hello")
    fake_tg.add_text(MEMBER, "are you there?")
    fake_tg.add_text(STRANGER, "hi")
    async with ChannelCore(cfg, monkeypatch, fake_tg, start_running=False) as core:
        task = core.core
        await until(lambda: report_message(service_tg) is not None and len(hold_replies(fake_tg, MEMBER)) == 1, task)
        await until(lambda: len(query(cfg, "SELECT 1 FROM event_log WHERE kind='restore_hold_answered'")) == 1, task)
        await asyncio.sleep(0.3)  # the second message is journalled, not answered again
        assert len(journal_rows(cfg, "SELECT update_id FROM inbound_update")) == 3
        assert {row["state"] for row in journal_rows(cfg, "SELECT state FROM inbound_update")} == {"new"}
        assert len(hold_replies(fake_tg, MEMBER)) == 1
        assert hold_replies(fake_tg, STRANGER) == []
        assert [item["params"]["text"] for item in fake_tg.sent] == [HOLD_TEXT]  # nothing else goes out
        item = report_message(service_tg)
        text = item["params"]["text"]
        assert "member 2" in text.lower() or "Member: 2" in text
        service_tg.press(OWNER, item["message"], leave_button(item))
        assert await asyncio.wait_for(task, 15) is True  # Core starts again, into its usual run
    assert query(cfg, "SELECT state FROM restore")[0]["state"] == "done"
    assert any(text == "Restore is done; Klepa is working again." for text in sent_texts(service_tg))
    # the usual run serves what was journalled during the hold (the channel intake's settle)
    await channel_run_until(
        cfg, monkeypatch, fake_tg, lambda: not journal_rows(cfg, "SELECT 1 FROM inbound_update WHERE state='new'")
    )


async def test_a_file_sent_during_the_hold_is_fetched_after_it(
    fake_tg, service_tg, channel_config, install, monkeypatch
):
    """The hold journals a member's file and fetches nothing; the usual run after it takes the file from Telegram
    itself (the channel intake's settle): OpenClaw never saw it."""
    cfg = held_cfg(channel_config, install, service_tg)
    fake_tg.add_document(MEMBER, "a.pdf", pdf(1))
    async with ChannelCore(cfg, monkeypatch, fake_tg, start_running=False) as core:
        task = core.core
        await until(lambda: report_message(service_tg) is not None and len(hold_replies(fake_tg, MEMBER)) == 1, task)
        assert evidence_rows(cfg) == []
        assert "getFile" not in fake_tg.calls
        item = report_message(service_tg)
        service_tg.press(OWNER, item["message"], leave_button(item))
        assert await asyncio.wait_for(task, 15) is True
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: len(evidence_rows(cfg)) == 1)
    assert "getFile" in fake_tg.calls  # Core's own download, of the update the hold journalled
    assert not journal_rows(cfg, "SELECT 1 FROM inbound_update WHERE state='new'")


async def test_a_file_of_the_hold_whose_first_download_fails_is_fetched_again(
    fake_tg, service_tg, channel_config, install, monkeypatch
):
    """The review of #442 PR 3b, I2: nothing of the usual run tried it again before the next start of Core."""
    cfg = held_cfg(channel_config, install, service_tg)
    fake_tg.add_document(MEMBER, "a.pdf", pdf(1))
    async with ChannelCore(cfg, monkeypatch, fake_tg, start_running=False) as core:
        task = core.core
        await until(lambda: report_message(service_tg) is not None and len(hold_replies(fake_tg, MEMBER)) == 1, task)
        item = report_message(service_tg)
        service_tg.press(OWNER, item["message"], leave_button(item))
        assert await asyncio.wait_for(task, 15) is True
    fake_tg.fail("getFile", drop=True)
    monkeypatch.setattr("klepa_core.host.intake.FILE_TICK_SECONDS", 0.1)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: len(evidence_rows(cfg)) == 1)
    assert fake_tg.calls.count("getFile") == 2


class Crash(Exception):
    """Stands in for power loss or kill -9 at the journal write."""


async def test_a_crash_before_the_holds_journal_write_leaves_the_update_with_telegram(
    fake_tg, service_tg, channel_config, install, monkeypatch
):
    """The hold's poller journals a batch before the next getUpdates offset acknowledges it (spec 6.1): Core dying at
    the journal write leaves the update with Telegram, and the next held Core journals it and answers it once."""
    cfg = held_cfg(channel_config, install, service_tg)
    fake_tg.add_text(MEMBER, "hello")
    crashes: list[int] = []

    def failing_append(self, updates, received_at):
        crashes.append(1)
        raise Crash("died at the journal write")

    real_append = InboundJournal.append_batch
    monkeypatch.setattr(InboundJournal, "append_batch", failing_append)
    with contextlib.suppress(Crash):  # Core dies there, whether the kill or the raise ends it first
        await channel_kill_at(cfg, monkeypatch, fake_tg, lambda: bool(crashes))
    monkeypatch.setattr(InboundJournal, "append_batch", real_append)
    assert hold_replies(fake_tg, MEMBER) == []
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: len(hold_replies(fake_tg, MEMBER)) == 1)
    assert len(journal_rows(cfg, "SELECT update_id FROM inbound_update")) == 1


async def test_only_the_owner_leaves_the_hold(fake_tg, service_tg, channel_config, install, monkeypatch):
    cfg = held_cfg(channel_config, install, service_tg)
    state = {}

    def pressed():
        item = report_message(service_tg)
        if item is not None and "pressed" not in state:
            service_tg.press(MEMBER, item["message"], leave_button(item))
            state["pressed"] = True
        return "pressed" in state and len(query(cfg, "SELECT 1 FROM event_log WHERE kind='service_update_rejected'"))

    await channel_run_until(cfg, monkeypatch, fake_tg, pressed)
    assert query(cfg, "SELECT state FROM restore")[0]["state"] == "hold"


async def test_the_report_is_sent_once(fake_tg, service_tg, channel_config, install, monkeypatch):
    cfg = held_cfg(channel_config, install, service_tg)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: report_message(service_tg) is not None)
    service_tg.add_text(OWNER, "/status")  # the second run is up once its status answer is out
    await channel_run_until(
        cfg, monkeypatch, fake_tg, lambda: any(text.startswith(("✅", "⚠️")) for text in sent_texts(service_tg))
    )
    assert sum("Snapshot #3" in text for text in sent_texts(service_tg)) == 1
    assert query(cfg, "SELECT state FROM restore")[0]["state"] == "hold"


async def test_without_a_service_bot_the_hold_still_holds(fake_tg, service_tg, channel_config, install, monkeypatch):
    cfg = held_cfg(channel_config, install, service_tg, bound=False)
    fake_tg.add_text(OWNER, "hello")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: len(hold_replies(fake_tg, OWNER)) == 1)
    assert query(cfg, "SELECT 1 FROM event_log WHERE kind='restore_report_unsent'")


async def test_in_the_hold_too_the_family_bot_tells_of_a_refused_service_token(
    fake_tg, service_tg, channel_config, install, monkeypatch
):
    """#228: only the service bot's button leaves the hold, so here its silence costs the most."""
    cfg = held_cfg(channel_config, install, service_tg)
    service_tg.token_valid = False
    told = cfg.locale.service_text("service_bot_refused", path=cfg.service_token_file)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: told in sent_texts(fake_tg))


async def test_the_hold_quiets_the_channel_before_its_intake_polls(
    fake_tg, service_tg, channel_config, install, monkeypatch
):
    """#279: in channel mode a gateway that outlived Core holds the family bot's token: the hold's own poller would
    share it (409). The channel is quiet first; the usual run after the hold starts the gateway and forgets sessions."""
    from klepa_core import app
    from klepa_core.gatekeeper.service import Gatekeeper

    cfg = held_cfg(channel_config, install, service_tg)
    order = []

    async def quiet(cfg, events):
        order.append("quiet")

    real = Gatekeeper.poll_forever

    async def poll(self, stop):
        order.append("poll")
        return await real(self, stop)

    monkeypatch.setattr(app, "_quiet_channel", quiet)
    monkeypatch.setattr(Gatekeeper, "poll_forever", poll)
    async with ChannelCore(cfg, monkeypatch, fake_tg, start_running=False) as core:
        await until(lambda: "poll" in order, core.core)
    assert order[:2] == ["quiet", "poll"]
