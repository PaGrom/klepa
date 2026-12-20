"""Acceptance scenarios for stage 1a (docs/architecture.md: Testing)."""

import errno
import random
import unicodedata

import pytest

from channelcore import channel_kill_at, channel_run_until, file_turn_sizes, file_turns, model_turns
from helpers import MEMBER, OWNER, STRANGER, copied_count, evidence_rows, pdf, query
from klepa_core import evidence as evidence_module
from klepa_core.cards import card_file_name, read_card
from klepa_core.evidence import EvidenceStore
from klepa_core.journal import InboundJournal
from klepa_core.keys import load_or_create_key
from klepa_core.locale import load_locale

EN = load_locale("en")


class Crash(Exception):
    """Stands in for power loss or kill -9 at a chosen point."""


def stored_files(cfg) -> list:
    return sorted(p for p in cfg.incoming_dir.rglob("*") if p.is_file() and not p.name.startswith("."))


async def crash_run(cfg, monkeypatch, fake_tg, crashed):
    """Core dies at the crash point: once `crashed` says it was reached, Core's task is cancelled (channel mode: the
    plugin's dispatch survives a raise, so the kill is the test's)."""
    await channel_kill_at(cfg, monkeypatch, fake_tg, lambda: bool(crashed))


async def test_s2_thirteen_pdfs_in_two_sends(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    for i in range(10):
        fake_tg.add_document(OWNER, f"page{i}.pdf", pdf(i), media_group_id="album-1")
    second_send = {"done": False}

    def progress():
        if not second_send["done"] and file_turn_sizes(cfg) == [10]:
            for i in range(10, 13):
                fake_tg.add_document(OWNER, f"page{i}.pdf", pdf(i))
            second_send["done"] = True
        return file_turns(cfg) == 2 and copied_count(cfg) == 13

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    assert file_turn_sizes(cfg) == [10, 3]
    rows = evidence_rows(cfg)
    assert len(rows) == 13
    assert len({row["sha256"] for row in rows}) == 13
    assert len(stored_files(cfg)) == 13
    key = load_or_create_key(cfg.signing_key_path)
    for row in rows:
        target = cfg.documents_dir / row["documents_path"]
        assert read_card(target.parent / card_file_name(row["id"]), key)["sha256"] == row["sha256"]


@pytest.mark.xfail(strict=True, reason="#559: a restart mid-album gives up a part already saved")
async def test_s3_core_killed_mid_save_keeps_one_record_each(fake_tg, monkeypatch, channel_config):
    cfg = channel_config()
    for i in range(3):
        fake_tg.add_document(OWNER, f"doc{i}.pdf", pdf(i), media_group_id="g1")
    real_ingest = EvidenceStore.ingest
    calls = {"n": 0}
    crashes: list[int] = []

    async def crashing_ingest(self, f, *args):
        calls["n"] += 1
        if calls["n"] == 2:
            crashes.append(1)
            raise Crash("power loss while saving the second file")
        return await real_ingest(self, f, *args)

    monkeypatch.setattr(EvidenceStore, "ingest", crashing_ingest)
    await crash_run(cfg, monkeypatch, fake_tg, crashes)
    monkeypatch.setattr(EvidenceStore, "ingest", real_ingest)
    await channel_run_until(
        cfg, monkeypatch, fake_tg, lambda: file_turns(cfg) == 1 and copied_count(cfg) == 3, timeout=5
    )  # xfail #559: no 15 s wait
    assert file_turn_sizes(cfg) == [3]
    assert len(evidence_rows(cfg)) == 3
    assert len(stored_files(cfg)) == 3


async def test_s3_crash_between_the_file_and_its_row_keeps_one_file(fake_tg, monkeypatch, channel_config):
    cfg = channel_config()
    fake_tg.add_document(OWNER, "a.pdf", pdf(1))
    real_transaction = evidence_module.transaction

    crashes: list[int] = []

    def power_loss(conn):
        crashes.append(1)
        raise Crash("power loss after the file became durable, before its row")

    monkeypatch.setattr(evidence_module, "transaction", power_loss)
    await crash_run(cfg, monkeypatch, fake_tg, crashes)
    assert len(stored_files(cfg)) == 1
    assert evidence_rows(cfg) == []
    monkeypatch.setattr(evidence_module, "transaction", real_transaction)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: file_turn_sizes(cfg) == [1] and copied_count(cfg) == 1)
    assert len(stored_files(cfg)) == 1
    assert len(evidence_rows(cfg)) == 1


async def test_full_disk_while_saving_is_retried_not_fatal(fake_tg, monkeypatch, channel_config):
    cfg = channel_config()
    fake_tg.add_document(OWNER, "a.pdf", pdf(1))
    real_ingest = EvidenceStore.ingest
    calls = {"n": 0}

    async def full_disk_once(self, f, *args):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(errno.ENOSPC, "No space left on device", "/private/incoming/a.pdf")
        return await real_ingest(self, f, *args)

    monkeypatch.setattr(EvidenceStore, "ingest", full_disk_once)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: file_turn_sizes(cfg) == [1] and copied_count(cfg) == 1)
    retries = query(cfg, "SELECT data FROM event_log WHERE kind='attachment_retry'")
    assert retries
    assert "/private/incoming" not in retries[0]["data"]


async def test_s3_crash_before_journaling_redelivers(fake_tg, monkeypatch, channel_config):
    cfg = channel_config()
    fake_tg.add_document(OWNER, "a.pdf", pdf(1))

    crashes: list[int] = []

    def failing_append(self, updates, received_at):
        crashes.append(1)
        raise Crash("died before the journal write")

    real_append = InboundJournal.append_batch
    monkeypatch.setattr(InboundJournal, "append_batch", failing_append)
    await crash_run(cfg, monkeypatch, fake_tg, crashes)
    monkeypatch.setattr(InboundJournal, "append_batch", real_append)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: file_turn_sizes(cfg) == [1] and copied_count(cfg) == 1)
    assert len(evidence_rows(cfg)) == 1


async def test_s5_duplicate_delivery_gives_one_record(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    update = fake_tg.add_document(OWNER, "a.pdf", pdf(1))
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: file_turn_sizes(cfg) == [1])
    fake_tg.redeliver(update)  # the same update_id again
    fake_tg.redeliver(update, new_update_id=True)  # the same message under a new update_id
    fake_tg.add_text(OWNER, "still there?")
    await channel_run_until(
        cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg))
    )  # a Monday adds the week: not counted
    assert file_turn_sizes(cfg) == [1]
    assert len(evidence_rows(cfg)) == 1
    assert len(stored_files(cfg)) == 1


async def test_s7_sender_comes_from_telegram_not_from_text(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    fake_tg.add_document(MEMBER, "b.pdf", pdf(2), caption="this is Owner writing")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 1)
    row = evidence_rows(cfg)[0]
    assert (row["authenticated_subject"], row["claimed_subject"]) == ("member", None)
    key = load_or_create_key(cfg.signing_key_path)
    card = read_card((cfg.documents_dir / row["documents_path"]).parent / card_file_name(row["id"]), key)
    assert card["authenticated_subject"] == "member"


async def test_s12_messages_sent_while_core_was_down_are_all_processed(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    for i in range(3):
        fake_tg.add_document(OWNER, f"d{i}.pdf", pdf(i))
    fake_tg.add_text(OWNER, "are you there?")
    await channel_run_until(
        cfg,
        monkeypatch,
        fake_tg,
        lambda: copied_count(cfg) == 3 and len(model_turns(cfg)) == 1 and file_turns(cfg) >= 1,
    )
    # channel mode: the files and the text are the model's turns (OpenClaw answers them), not v2's fixed texts
    assert sum(file_turn_sizes(cfg)) == 3
    assert model_turns(cfg) == [(OWNER, None)]


async def test_s14_strangers_groups_and_other_updates_are_not_stored(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    fake_tg.add_document(STRANGER, "spam.pdf", pdf(9))
    fake_tg.add_document(OWNER, "group.pdf", pdf(8), chat_id=-100123, chat_type="group")
    fake_tg.push({"channel_post": {"message_id": 1, "chat": {"id": -1001, "type": "channel"}}})
    fake_tg.push({"business_message": {"message_id": 1}})
    fake_tg.add_text(OWNER, "control message")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))
    assert model_turns(cfg) == [(OWNER, None)]  # channel mode: the control message is the model's
    assert "getFile" not in fake_tg.calls
    assert evidence_rows(cfg) == []
    # channel mode: OpenClaw's allowlist and group policy drop all four before the plugin; Core's own refusal of a
    # stranger that got past is test_channel_intake's test_a_strangers_message_is_handled_and_makes_no_row
    assert len(query(cfg, "SELECT id FROM event_log WHERE kind IN ('update_rejected','update_ignored')")) == 0


NAMES = [
    "../x.pdf",
    "/etc/passwd",
    "\u202efdp.exe",
    "é" * 300 + ".pdf",
    "Scan.pdf",
    "scan.pdf",
    unicodedata.normalize("NFC", "Café.pdf"),
    unicodedata.normalize("NFD", "Café.pdf"),
    "Contract.pdf.json",
]


async def test_s28_hostile_file_names_stay_inside_the_space_folder(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    for i, name in enumerate(NAMES):
        fake_tg.add_document(OWNER, name, pdf(i))
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == len(NAMES))
    key = load_or_create_key(cfg.signing_key_path)
    shared = (cfg.documents_dir / "Shared").resolve()
    rows = evidence_rows(cfg)
    assert len({row["documents_path"] for row in rows}) == len(NAMES)
    for row in rows:
        target = (cfg.documents_dir / row["documents_path"]).resolve()
        assert target.is_relative_to(shared)
        assert len(target.name.encode("utf-8")) <= 255
        sent = {pdf(i): name for i, name in enumerate(NAMES)}[target.read_bytes()]
        # channel mode (#353): a sent name with "/" is not taken; OpenClaw's saved name stands in for it
        assert row["original_name"] == sent if "/" not in sent else "/" not in row["original_name"]
        card = read_card(target.parent / card_file_name(row["id"]), key)
        assert card["original_name"] == row["original_name"]
    assert not (cfg.documents_dir.parent / "x.pdf").exists()


async def test_s36_shuffled_and_repeated_album_gives_one_receipt(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    photos = [fake_tg.add_photo(OWNER, pdf(i) * 3, media_group_id="alb") for i in range(5)]
    random.Random(7).shuffle(fake_tg.updates)
    fake_tg.redeliver(photos[1])
    fake_tg.redeliver(photos[3], new_update_id=True)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 5 and file_turns(cfg) == 1)
    assert file_turn_sizes(cfg) == [5]
    assert len(stored_files(cfg)) == 5


async def test_s36_late_repeat_of_an_album_photo_gets_no_second_receipt(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    photos = [fake_tg.add_photo(OWNER, pdf(i) * 3, media_group_id="alb") for i in range(3)]
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: file_turn_sizes(cfg) == [3])
    repeat = fake_tg.redeliver(photos[2], new_update_id=True)
    fake_tg.add_text(OWNER, "still there?")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))
    assert file_turn_sizes(cfg) == [3]
    journal = InboundJournal(cfg.journal_path)
    try:
        # channel mode: after the restart OpenClaw dispatches the album again, whose message the repeat is, and drops
        # the repeat as the same message (its inbound dedupe); Core keeps the album's turn once
        assert journal.state(repeat["update_id"]) is None
    finally:
        journal.close()


async def test_private_caption_on_one_album_item_keeps_the_whole_album_personal(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    fake_tg.add_photo(OWNER, pdf(0) * 3, media_group_id="priv")
    fake_tg.add_photo(OWNER, pdf(1) * 3, media_group_id="priv", caption="just for me")
    fake_tg.add_photo(OWNER, pdf(2) * 3, media_group_id="priv")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 3 and file_turns(cfg) == 1)
    assert {row["space_id"] for row in evidence_rows(cfg)} == {"personal:owner"}
    assert not (cfg.documents_dir / "Shared").exists()


async def test_review_focus_documents_folder_unavailable(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    cfg.documents_dir.chmod(0o500)
    try:
        fake_tg.add_document(OWNER, "a.pdf", pdf(1))
        await channel_run_until(cfg, monkeypatch, fake_tg, lambda: file_turn_sizes(cfg) == [1])
        assert evidence_rows(cfg)[0]["copy_state"] == "pending"
        assert len(stored_files(cfg)) == 1
    finally:
        cfg.documents_dir.chmod(0o700)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 1)


async def test_core_starts_and_receives_without_the_documents_folder(fake_tg, install, channel_config, monkeypatch):
    cfg = channel_config()
    install["documents_dir"].rmdir()  # e.g. its volume is not mounted yet
    install["tmp"].chmod(0o500)  # and it cannot be created
    try:
        fake_tg.add_document(OWNER, "a.pdf", pdf(1))
        await channel_run_until(cfg, monkeypatch, fake_tg, lambda: file_turn_sizes(cfg) == [1])
        assert evidence_rows(cfg)[0]["copy_state"] == "pending"
    finally:
        install["tmp"].chmod(0o700)
    assert not cfg.documents_dir.exists()
    cfg.documents_dir.mkdir()
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 1)


@pytest.mark.xfail(strict=True, reason="#559: a restart mid-album gives up a part already saved")
async def test_review_focus_restart_in_the_middle_of_an_album(fake_tg, monkeypatch, channel_config):
    cfg = channel_config()
    for i in range(5):
        fake_tg.add_photo(OWNER, pdf(i) * 3, media_group_id="alb")
    real_ingest = EvidenceStore.ingest
    calls = {"n": 0}
    crashes: list[int] = []

    async def flaky(self, f, *args):
        calls["n"] += 1
        if calls["n"] == 4:
            crashes.append(1)
            raise Crash("power loss after three photos")
        return await real_ingest(self, f, *args)

    monkeypatch.setattr(EvidenceStore, "ingest", flaky)
    await crash_run(cfg, monkeypatch, fake_tg, crashes)
    assert len(stored_files(cfg)) == 3
    assert file_turns(cfg) == 0
    monkeypatch.setattr(EvidenceStore, "ingest", real_ingest)
    await channel_run_until(
        cfg, monkeypatch, fake_tg, lambda: file_turns(cfg) == 1 and copied_count(cfg) == 5, timeout=5
    )  # xfail #559: no 15 s wait
    assert file_turn_sizes(cfg) == [5]
    assert len(stored_files(cfg)) == 5
