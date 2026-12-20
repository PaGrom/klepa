import asyncio
import json
import os

import pytest

from channelcore import channel_run_until, file_turns, model_turns
from helpers import OWNER, STRANGER, copied_count, evidence_rows, query, receipts, sent_texts
from klepa_core.__main__ import main
from klepa_core.app import AlreadyRunning, run_service
from klepa_core.locale import load_locale
from test_restore_hold import enter_hold

EN = load_locale("en")


async def test_document_is_stored_copied_and_goes_to_the_model(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    fake_tg.add_document(OWNER, "Invoice.pdf", b"%PDF-1.4 invoice")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: file_turns(cfg) == 1 and copied_count(cfg) == 1)
    row = evidence_rows(cfg)[0]
    assert (row["original_name"], row["space_id"], row["authenticated_subject"]) == ("Invoice.pdf", "shared", "owner")
    assert (cfg.documents_dir / row["documents_path"]).read_bytes() == b"%PDF-1.4 invoice"
    assert sent_texts(fake_tg) == []  # channel mode: the model answers the file's turn, not v2's "got it"


async def test_private_caption_goes_to_personal_space(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    fake_tg.add_document(OWNER, "lab-results.pdf", b"%PDF", caption="just for me")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 1)
    row = evidence_rows(cfg)[0]
    assert row["space_id"] == "personal:owner"
    assert row["documents_path"].startswith("Owner/")


async def test_text_and_commands_get_fixed_replies(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    fake_tg.add_text(OWNER, "hello")
    fake_tg.add_text(OWNER, "/start")
    fake_tg.add_text(OWNER, "/model")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: len(fake_tg.sent) == 2 and bool(model_turns(cfg)))
    assert sorted(sent_texts(fake_tg)) == sorted([EN.text("start"), EN.text("no_commands")])
    assert model_turns(cfg) == [(OWNER, None)]  # channel mode: the text is the model's, not v2's stage-1 answer


async def test_stranger_is_ignored_silently(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    fake_tg.add_document(STRANGER, "x.pdf", b"x")
    fake_tg.add_text(OWNER, "ping")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))
    assert model_turns(cfg) == [(OWNER, None)]  # channel mode: the owner's ping is the model's
    assert sent_texts(fake_tg) == []
    assert "getFile" not in fake_tg.calls
    assert evidence_rows(cfg) == []
    # channel mode: OpenClaw's allowlist drops a stranger before the plugin; Core's own refusal of one that got past
    # is test_channel_intake's test_a_strangers_message_is_handled_and_makes_no_row
    assert not query(cfg, "SELECT kind FROM event_log WHERE kind='update_rejected'")


async def test_second_instance_refuses_to_start(fake_tg, channel_config, monkeypatch):
    from channelcore import ChannelCore

    cfg = channel_config()
    async with ChannelCore(cfg, monkeypatch, fake_tg):  # Core holds its lock while it runs
        await asyncio.sleep(0.3)
        with pytest.raises(AlreadyRunning):
            await run_service(cfg, asyncio.Event())


async def test_token_never_lands_on_disk(fake_tg, channel_config, monkeypatch):
    cfg = channel_config()
    fake_tg.add_document(OWNER, "a.pdf", b"%PDF")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 1)
    # A failing request of Core's own whose URL carries the token: in channel mode Core polls only in a restore's
    # hold (review I2), so a held Core meets a getUpdates that fails, logs it and goes on.
    held = enter_hold(cfg)
    fake_tg.fail("getUpdates", status=500)
    fake_tg.add_text(OWNER, "hello")
    await channel_run_until(
        held, monkeypatch, fake_tg, lambda: bool(query(held, "SELECT 1 FROM event_log WHERE kind = 'poll_error'"))
    )
    for path in list(cfg.data_dir.rglob("*")) + list(cfg.documents_dir.rglob("*")):
        if path.is_file() and path.name != "family-bot.token":
            assert b"TEST-TOKEN" not in path.read_bytes(), path


def test_cli_init_creates_the_documents_folder(make_config, install):
    make_config()
    install["documents_dir"].rmdir()
    umask = os.umask(0o022)
    try:
        assert main(["init", "--config", str(install["tmp"] / "config.toml")]) == 0
    finally:
        os.umask(umask)
    assert install["documents_dir"].is_dir()


async def test_a_press_of_no_button_of_cores_says_the_button_no_longer_works(fake_tg, channel_config, monkeypatch):
    """A press of a button Core has no row for is old or forged. Channel mode: OpenClaw answered the callback, so
    Core says so in a reply to the button's message, once (#319)."""
    cfg = channel_config()
    fake_tg.press(OWNER, {"message_id": 900001, "chat": {"id": OWNER, "type": "private"}}, "klepa:" + "f" * 32)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(fake_tg.sent))
    assert sent_texts(fake_tg) == ["This button no longer works."]
    assert fake_tg.sent[0]["params"]["reply_parameters"]["message_id"] == 900001


async def test_a_document_sent_again_is_kept_once_and_goes_to_the_model_twice(fake_tg, channel_config, monkeypatch):
    """#62: the second sending is an arrival of the document the space already holds."""
    cfg = channel_config()
    fake_tg.add_document(OWNER, "Invoice.pdf", b"%PDF-1.4 invoice")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 1)
    fake_tg.add_document(OWNER, "Invoice (1).pdf", b"%PDF-1.4 invoice", caption="again")
    await channel_run_until(
        cfg, monkeypatch, fake_tg, lambda: len(query(cfg, "SELECT 1 FROM arrival")) == 2 and file_turns(cfg) == 2
    )
    assert len(evidence_rows(cfg)) == 1
    assert len([p for p in cfg.incoming_dir.rglob("*") if p.is_file()]) == 1
    assert receipts(fake_tg) == []  # channel mode: each sending is the model's turn to answer, not v2's receipt


async def test_the_same_file_twice_in_an_album_is_one_document(fake_tg, channel_config, monkeypatch):
    """#62: the album's twins merge once it is quiet, before anything is copied."""
    cfg = channel_config()
    fake_tg.add_document(OWNER, "a.pdf", b"%PDF-1.4 same", media_group_id="g")
    fake_tg.add_document(OWNER, "b.pdf", b"%PDF-1.4 same", media_group_id="g")
    await channel_run_until(
        cfg,
        monkeypatch,
        fake_tg,
        lambda: copied_count(cfg) == 1 and query(cfg, "SELECT 1 FROM merged_record WHERE cleaned"),
    )
    assert len(evidence_rows(cfg)) == 1
    assert len(list(cfg.documents_dir.rglob("*.pdf"))) == 1
    assert len([p for p in cfg.incoming_dir.rglob("*") if p.is_file()]) == 1


async def test_an_imported_original_is_copied_and_a_resend_is_an_arrival(
    fake_tg, tmp_path, channel_config, monkeypatch
):
    """Stage 3c, the final review's I5: a vault record is ready to copy at once, and settled for #62."""
    from klepa_core import importer
    from klepa_core.app import init_layout
    from test_vault import original

    cfg = channel_config()
    init_layout(cfg)
    root = tmp_path / "Family Brain"
    original(root, "raw/pasha/2026/11/Invoice.pdf", data=b"%PDF-1.4 invoice")
    importer.run(cfg, root)
    fake_tg.add_document(OWNER, "Invoice.pdf", b"%PDF-1.4 invoice")
    await channel_run_until(
        cfg, monkeypatch, fake_tg, lambda: copied_count(cfg) == 1 and len(query(cfg, "SELECT 1 FROM arrival")) == 2
    )
    assert len(evidence_rows(cfg)) == 1


async def test_a_member_who_blocked_the_bot_raises_an_alert_for_the_owner(fake_tg, channel_config, monkeypatch):
    """Fenced delivery closed (2026-12-06): the family outbox's blocked chat reaches the owner's alerts."""
    from helpers import MEMBER

    cfg = channel_config()
    fake_tg.fail("sendMessage", status=403, description="Forbidden: bot was blocked by the user")
    # channel mode: the model answers her text through OpenClaw, so Core's own send to her is a stale button's reply
    fake_tg.press(MEMBER, {"message_id": 900001, "chat": {"id": MEMBER, "type": "private"}}, "klepa:" + "f" * 32)
    await channel_run_until(
        cfg,
        monkeypatch,
        fake_tg,
        lambda: query(cfg, "SELECT 1 FROM event_log WHERE kind='alert_unsent' AND data LIKE '%member_blocked%'"),
    )
    assert [tuple(r) for r in query(cfg, "SELECT person_id FROM blocked_chat")] == [("member",)]


async def test_a_message_from_a_member_who_had_blocked_the_bot_clears_it(fake_tg, channel_config, monkeypatch):
    from helpers import MEMBER
    from klepa_core import db
    from klepa_core.blocked import mark

    cfg = channel_config()
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    mark(conn, MEMBER, "member")
    conn.close()
    fake_tg.add_text(MEMBER, "hello again")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))  # channel mode: her turn
    events = [json.loads(r[0]) for r in query(cfg, "SELECT data FROM event_log WHERE kind='member_unblocked_bot'")]
    assert events == [{"person": "member", "by": "message"}]
    assert query(cfg, "SELECT COUNT(*) FROM blocked_chat")[0][0] == 0


async def test_core_without_a_host_does_not_start(make_config):
    """#442: a host-less Core is refused before anything runs, a restore hold included."""
    from klepa_core import app
    from klepa_core.config import ConfigError

    cfg = make_config()
    with pytest.raises(ConfigError, match=r"\[host\]"):
        await asyncio.wait_for(app.run_service(cfg), 10)  # without the refusal: a timeout, not a hang
    assert not cfg.core_db_path.exists()
