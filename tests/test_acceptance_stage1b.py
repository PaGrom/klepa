"""Acceptance scenarios for stage 1b (docs/architecture.md: Testing)."""

import functools
import json
import os
import threading
import time
from contextlib import closing

import pytest

from channelcore import channel_run_until, file_turn_sizes, file_turns
from helpers import (
    BASE_CONFIG,
    MEMBER,
    OWNER,
    SERVICE_TOKEN,
    STRANGER,
    copied_count,
    evidence_rows,
    pdf,
    query,
    sent_texts,
    with_service_bot,
)
from klepa_core import app, db
from klepa_core.app import init_layout
from klepa_core.documents import DocumentsFolder
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore
from klepa_core.gatekeeper.service import Gatekeeper
from klepa_core.keys import load_or_create_key
from klepa_core.servicebot import ServiceBot
from klepa_core.snapshot import Snapshotter, verify_snapshot
from test_restore_hold import held_cfg, hold_replies


async def test_album_caption_arriving_after_the_first_receipt_still_keeps_the_album_private(
    fake_tg, channel_config, monkeypatch
):
    hour = BASE_CONFIG.replace("album_quiet_seconds = 0.3", "album_quiet_seconds = 3600")
    cfg = channel_config(base=hour)
    fake_tg.add_photo(OWNER, pdf(0) * 3, media_group_id="late")
    fake_tg.add_photo(OWNER, pdf(1) * 3, media_group_id="late")
    state: dict[str, float] = {}

    def progress():
        if "receipt" not in state and file_turn_sizes(cfg) == [2]:
            state["receipt"] = time.monotonic()
        if "receipt" in state and "late" not in state and time.monotonic() - state["receipt"] > 0.5:
            fake_tg.add_photo(OWNER, pdf(2) * 3, media_group_id="late", caption="just for me")
            state["late"] = time.monotonic()
        return file_turns(cfg) == 2  # the late photo gets a receipt of its own

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    assert {row["space_id"] for row in evidence_rows(cfg)} == {"personal:owner"}
    assert copied_count(cfg) == 0
    # Once the album has been quiet long enough, all of it goes to the personal folder, none to Shared.
    await channel_run_until(channel_config(), monkeypatch, fake_tg, lambda: copied_count(cfg) == 3)
    assert not (cfg.documents_dir / "Shared").exists()


class Crash(Exception):
    """Stands in for kill -9."""


def channel_service_cfg(channel_config, install, service_tg, **schedule):
    """service_cfg in channel mode (#442)."""
    return _bound(
        channel_config(base=with_service_bot(BASE_CONFIG, install["service_token_file"], service_tg.url, **schedule))
    )


def _bound(cfg):
    init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    conn.close()
    return cfg


def all_good(text):
    """A status line with nothing wrong. Channel mode: a line sent while Core's gateway still starts says so, and
    only so (v2 had no host to wait for)."""
    return text.startswith("✅ All good") or "• Klepa is starting" in text


def documents_alerts(service_tg):
    return [text for text in sent_texts(service_tg) if text.startswith("⚠️ The documents folder is not available")]


async def test_snapshot_and_daily_line_come_once_a_day_even_across_a_restart(
    fake_tg, service_tg, install, channel_config, monkeypatch
):
    cfg = channel_service_cfg(channel_config, install, service_tg, snapshot_at="00:00", daily_line_at="00:00")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: any(all_good(t) for t in sent_texts(service_tg)))
    line = next(t for t in sent_texts(service_tg) if all_good(t))
    assert "\nsnapshot 1, journal 0 00000000" in line
    assert "documents folder" not in line
    key = load_or_create_key(cfg.signing_key_path)
    local = next((cfg.data_dir / "snapshots").iterdir())
    assert verify_snapshot(local, key)["generation"] == 1
    assert verify_snapshot(cfg.documents_dir / "_klepa" / "snapshots" / local.name, key)["generation"] == 1
    # Core starts again the same day. The scheduler looks at its jobs right at start, long before the owner's
    # /status is answered, so a second run of either job would already be logged by then.
    service_tg.add_text(OWNER, "/status")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: sum(all_good(t) for t in sent_texts(service_tg)) == 2)
    rows = query(cfg, "SELECT data FROM event_log WHERE kind='job_started'")
    jobs = [json.loads(row["data"])["job"] for row in rows]
    assert {"daily_line", "snapshot"} <= set(jobs)  # the 09:00 and 09:05 jobs too, once the day has reached them
    assert len(jobs) == len(set(jobs))  # none ran twice
    assert len(list((cfg.data_dir / "snapshots").iterdir())) == 1


async def test_documents_folder_missing_at_start_alerts_once_and_copies_catch_up(
    fake_tg, service_tg, install, channel_config, monkeypatch
):
    cfg = channel_service_cfg(channel_config, install, service_tg)
    cfg.documents_dir.rmdir()  # its volume is not mounted yet
    fake_tg.add_document(OWNER, "a.pdf", pdf(1))

    def progress():
        if not cfg.documents_dir.exists() and file_turns(cfg) and documents_alerts(service_tg):
            cfg.documents_dir.mkdir()  # the volume mounts while Core runs
        return copied_count(cfg) == 1

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    assert len(documents_alerts(service_tg)) == 1


async def test_documents_folder_gone_mid_run_alerts_once_and_intake_goes_on(
    fake_tg, service_tg, install, channel_config, monkeypatch
):
    cfg = channel_service_cfg(channel_config, install, service_tg)
    away = install["tmp"] / "unmounted"
    fake_tg.add_document(OWNER, "a.pdf", pdf(1))
    state: set[str] = set()

    def progress():
        if "gone" not in state and copied_count(cfg) == 1:
            os.rename(cfg.documents_dir, away)  # the volume goes away while Core runs
            state.add("gone")
            fake_tg.add_document(OWNER, "b.pdf", pdf(2))
            service_tg.add_text(OWNER, "/status")
        attention = any(t.startswith("⚠️ Needs attention") for t in sent_texts(service_tg))
        noticed = file_turns(cfg) == 2 and attention and documents_alerts(service_tg)
        if "gone" in state and "back" not in state and noticed:
            os.rename(away, cfg.documents_dir)  # and comes back
            state.add("back")
        return "back" in state and copied_count(cfg) == 2

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    assert len(documents_alerts(service_tg)) == 1  # one alert, not one per failed copy
    status = next(t for t in sent_texts(service_tg) if t.startswith("⚠️ Needs attention"))
    assert "The documents folder is not available. New files" in status


# Channel mode: OpenClaw polls the family bot; Core's own poller is a restore hold's (#442): these run on a held Core
async def test_revoked_family_bot_token_alerts_the_owner(fake_tg, service_tg, channel_config, install, monkeypatch):
    cfg = held_cfg(channel_config, install, service_tg)
    fake_tg.token_valid = False
    await channel_run_until(
        cfg, monkeypatch, fake_tg, lambda: any(t.startswith("⚠️ Telegram refuses") for t in sent_texts(service_tg))
    )
    assert "Unauthorized" in next(t for t in sent_texts(service_tg) if t.startswith("⚠️ Telegram refuses"))


CONFLICT = "Conflict: terminated by other getUpdates request; make sure that only one bot instance is running"


async def test_a_single_conflict_after_a_lost_poll_alerts_nobody(
    fake_tg, service_tg, channel_config, install, monkeypatch
):
    """The owner's alert of 2026-12-02: the network dropped Core's long poll, Telegram still held it, and the next poll
    got one Conflict. Core's own request, gone a moment later: logged, never an alert."""
    from klepa_core.gatekeeper import service as service_module

    monkeypatch.setattr(service_module, "CONFLICT_RETRY_SECONDS", 0.05)
    cfg = held_cfg(channel_config, install, service_tg)
    fake_tg.fail("getUpdates", status=409, description=CONFLICT)
    fake_tg.add_text(MEMBER, "hello")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: len(hold_replies(fake_tg, MEMBER)) == 1)
    assert not any(t.startswith("⚠️ Telegram refuses") for t in sent_texts(service_tg))
    assert query(cfg, "SELECT COUNT(*) FROM event_log WHERE kind = 'channel_conflict'")[0][0] == 1


async def test_a_conflict_that_goes_on_alerts_the_owner(fake_tg, service_tg, channel_config, install, monkeypatch):
    """Another program polls the family bot: the conflicts go on, and the owner hears of it once."""
    from klepa_core.gatekeeper import service as service_module

    monkeypatch.setattr(service_module, "CONFLICT_RETRY_SECONDS", 0.05)
    cfg = held_cfg(channel_config, install, service_tg)
    fake_tg.fail("getUpdates", status=409, description=CONFLICT, times=service_module.CONFLICT_ALERT_AFTER)
    await channel_run_until(
        cfg, monkeypatch, fake_tg, lambda: any(t.startswith("⚠️ Telegram refuses") for t in sent_texts(service_tg))
    )
    assert "Conflict" in next(t for t in sent_texts(service_tg) if t.startswith("⚠️ Telegram refuses"))


async def test_restart_after_a_crash_is_reported(fake_tg, service_tg, install, monkeypatch, channel_config):
    cfg = channel_service_cfg(channel_config, install, service_tg)

    real_copy = Gatekeeper.copy_forever

    async def crash(self, stop):
        raise Crash("kill -9")

    monkeypatch.setattr(Gatekeeper, "copy_forever", crash)
    with pytest.raises(ExceptionGroup):
        await channel_run_until(cfg, monkeypatch, fake_tg, lambda: False)
    monkeypatch.setattr(Gatekeeper, "copy_forever", real_copy)
    await channel_run_until(
        cfg, monkeypatch, fake_tg, lambda: any(t.startswith("⚠️ Core restarted") for t in sent_texts(service_tg))
    )


async def test_service_bot_answers_only_the_owner(fake_tg, service_tg, install, channel_config, monkeypatch):
    cfg = channel_service_cfg(channel_config, install, service_tg)
    service_tg.add_text(STRANGER, "/status")
    service_tg.add_text(MEMBER, "/status")
    service_tg.add_text(OWNER, "/status")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: any(all_good(t) for t in sent_texts(service_tg)))
    assert all(item["params"]["chat_id"] == OWNER for item in service_tg.sent)
    assert len(query(cfg, "SELECT id FROM event_log WHERE kind='service_update_rejected'")) == 2


async def test_a_broken_service_bot_token_turns_the_bot_off_not_intake(
    fake_tg, service_tg, install, channel_config, monkeypatch
):
    cfg = channel_service_cfg(channel_config, install, service_tg)
    install["service_token_file"].chmod(0o644)  # e.g. after the owner typed it in again
    fake_tg.add_document(OWNER, "a.pdf", pdf(1))
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 1)
    assert query(cfg, "SELECT id FROM event_log WHERE kind='service_bot_off'")
    assert service_tg.calls == []
    told = cfg.locale.service_text("service_bot_unread", path=cfg.service_token_file)
    rows = query(cfg, "SELECT payload FROM outbound WHERE bot='family' AND idempotency_key LIKE 'service_bot_dead:%'")
    assert [json.loads(row[0])["text"] for row in rows] == [told]  # the family bot says it (#228)


async def test_a_refused_service_token_is_told_by_the_family_bot(
    fake_tg, service_tg, install, channel_config, monkeypatch
):
    """#228 through Core as it runs."""
    cfg = channel_service_cfg(channel_config, install, service_tg)
    service_tg.token_valid = False
    told = cfg.locale.service_text("service_bot_refused", path=cfg.service_token_file)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: told in sent_texts(fake_tg))


async def test_the_family_bots_token_given_to_the_service_bot_is_named(
    fake_tg, service_tg, install, channel_config, monkeypatch
):
    """Not "cannot be read": the owner would put the same token in again."""
    cfg = channel_service_cfg(channel_config, install, service_tg)
    install["service_token_file"].write_text(cfg.token_file.read_text())
    told = cfg.locale.service_text("service_bot_same", path=cfg.service_token_file)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(sent_texts(fake_tg)))
    assert sent_texts(fake_tg) == [told]


async def test_an_owner_the_service_bot_does_not_know_is_told_by_the_family_bot(
    fake_tg, service_tg, install, channel_config, monkeypatch
):
    """#903 through Core as it runs."""
    cfg = channel_service_cfg(channel_config, install, service_tg)
    with closing(db.connect(cfg.core_db_path)) as conn:
        conn.execute("DELETE FROM service_binding")
    told = cfg.locale.service_text("service_bot_unbound")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: told in sent_texts(fake_tg))


@pytest.mark.parametrize("away", [False, True])
async def test_an_owner_the_service_bot_knows_never_reads_that_it_does_not(
    fake_tg, service_tg, install, channel_config, monkeypatch, away
):
    """The binding alone decides, at each start: another version before this one, or Telegram away, changes nothing."""
    cfg = channel_service_cfg(channel_config, install, service_tg)
    told = cfg.locale.service_text("service_bot_unbound")
    with closing(db.connect(cfg.core_db_path)) as conn:
        EventLog(conn).log("core_started", {"version": "0.0.1"})  # the one before an upgrade
    if away:
        service_tg.fail("getUpdates", status=502, description="Bad Gateway", times=1000)
        service_tg.fail("sendMessage", status=502, description="Bad Gateway", times=1000)
    started = "SELECT id FROM event_log WHERE kind='core_started'"
    for number in (2, 3):  # two starts of Core
        await channel_run_until(cfg, monkeypatch, fake_tg, lambda n=number: len(query(cfg, started)) == n)
    assert told not in sent_texts(fake_tg) + sent_texts(service_tg)
    assert query(cfg, "SELECT 1 FROM outbound WHERE idempotency_key LIKE 'service_bot_unbound%'") == []


async def test_a_failing_service_loop_never_stops_intake(fake_tg, service_tg, install, monkeypatch, channel_config):
    cfg = channel_service_cfg(channel_config, install, service_tg)

    async def broken(self, stop):
        raise RuntimeError("a bug in the service bot")

    monkeypatch.setattr(ServiceBot, "poll_forever", broken)
    fake_tg.add_document(OWNER, "a.pdf", pdf(1))
    failed = "SELECT id FROM event_log WHERE kind='loop_failed'"
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 1 and bool(query(cfg, failed)))
    assert evidence_rows(cfg)[0]["copy_state"] == "copied"


async def test_service_token_never_lands_on_disk(fake_tg, service_tg, install, channel_config, monkeypatch):
    cfg = channel_service_cfg(channel_config, install, service_tg, snapshot_at="00:00", daily_line_at="00:00")
    fake_tg.add_document(OWNER, "a.pdf", pdf(1))
    await channel_run_until(
        cfg,
        monkeypatch,
        fake_tg,
        lambda: copied_count(cfg) == 1 and any(all_good(t) for t in sent_texts(service_tg)),
    )
    secret = SERVICE_TOKEN.encode()
    for path in list(cfg.data_dir.rglob("*")) + list(cfg.documents_dir.rglob("*")):
        if path.is_file() and path.name != "service-bot.token":
            assert secret not in path.read_bytes(), path


async def test_a_failing_snapshot_sweep_never_stops_intake(fake_tg, service_tg, install, monkeypatch, channel_config):
    cfg = channel_service_cfg(channel_config, install, service_tg)

    def broken(self):
        raise PermissionError(13, "Permission denied")  # e.g. a snapshot folder Core may no longer remove

    monkeypatch.setattr(Snapshotter, "sweep", broken)
    fake_tg.add_document(OWNER, "a.pdf", pdf(1))
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 1)
    assert query(cfg, "SELECT id FROM event_log WHERE kind='snapshot_sweep_failed'")


async def test_a_hanging_documents_folder_never_blocks_intake_or_the_service_bot(
    fake_tg, service_tg, install, monkeypatch, channel_config
):
    cfg = channel_service_cfg(channel_config, install, service_tg)
    release = threading.Event()
    write_copy = EvidenceStore._write_copy

    def hanging(self, *args):
        release.wait(60)  # e.g. a macOS permission prompt nobody answers
        return write_copy(self, *args)

    monkeypatch.setattr(EvidenceStore, "_write_copy", hanging)
    monkeypatch.setattr(app, "DocumentsFolder", functools.partial(DocumentsFolder, timeout=0.5))
    fake_tg.add_document(OWNER, "a.pdf", pdf(1))
    asked: set[str] = set()

    def hang_alerts():
        return [text for text in sent_texts(service_tg) if text.startswith("⚠️ The documents folder does not answer")]

    def progress():
        # Ask only once the copy has timed out: from then on the folder is stuck, and the probe must say so.
        if not asked and hang_alerts():
            service_tg.add_text(OWNER, "/status")
            asked.add("status")
        attention = any(t.startswith("⚠️ Needs attention") for t in sent_texts(service_tg))
        return file_turns(cfg) >= 1 and attention

    try:
        await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    finally:
        release.set()
    status = next(t for t in sent_texts(service_tg) if t.startswith("⚠️ Needs attention"))
    assert "The documents folder does not answer. New files" in status
    assert "prompt" in hang_alerts()[0]
