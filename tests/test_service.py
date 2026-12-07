import asyncio
import json
import os

import pytest

from helpers import OWNER, STRANGER, copied_count, evidence_rows, query, receipts, run_until, sent_texts
from klepa_core.__main__ import main
from klepa_core.app import AlreadyRunning, run_service
from klepa_core.locale import load_locale

EN = load_locale("en")


async def test_document_is_stored_copied_and_acknowledged(fake_tg, make_config):
    cfg = make_config(api_root=fake_tg.url)
    update = fake_tg.add_document(OWNER, "Invoice.pdf", b"%PDF-1.4 invoice")
    await run_until(cfg, lambda: sent_texts(fake_tg) == ["📄 got it"] and copied_count(cfg) == 1)
    row = evidence_rows(cfg)[0]
    assert (row["original_name"], row["space_id"], row["authenticated_subject"]) == ("Invoice.pdf", "shared", "owner")
    assert (cfg.documents_dir / row["documents_path"]).read_bytes() == b"%PDF-1.4 invoice"
    assert fake_tg.sent[-1]["params"]["reply_parameters"]["message_id"] == update["message"]["message_id"]


async def test_private_caption_goes_to_personal_space(fake_tg, make_config):
    cfg = make_config(api_root=fake_tg.url)
    fake_tg.add_document(OWNER, "lab-results.pdf", b"%PDF", caption="just for me")
    await run_until(cfg, lambda: copied_count(cfg) == 1)
    row = evidence_rows(cfg)[0]
    assert row["space_id"] == "personal:owner"
    assert row["documents_path"].startswith("Owner/")


async def test_text_and_commands_get_fixed_replies(fake_tg, make_config):
    cfg = make_config(api_root=fake_tg.url)
    fake_tg.add_text(OWNER, "hello")
    fake_tg.add_text(OWNER, "/start")
    fake_tg.add_text(OWNER, "/model")
    await run_until(cfg, lambda: len(fake_tg.sent) == 3)
    assert sorted(sent_texts(fake_tg)) == sorted([EN.text("stage1"), EN.text("start"), EN.text("no_commands")])


async def test_stranger_is_ignored_silently(fake_tg, make_config):
    cfg = make_config(api_root=fake_tg.url)
    fake_tg.add_document(STRANGER, "x.pdf", b"x")
    fake_tg.add_text(OWNER, "ping")
    await run_until(cfg, lambda: len(fake_tg.sent) == 1)
    assert sent_texts(fake_tg) == [EN.text("stage1")]
    assert "getFile" not in fake_tg.calls
    assert evidence_rows(cfg) == []
    assert query(cfg, "SELECT kind FROM event_log WHERE kind='update_rejected'")


async def test_second_instance_refuses_to_start(fake_tg, make_config):
    cfg = make_config(api_root=fake_tg.url)
    stop = asyncio.Event()
    first = asyncio.create_task(run_service(cfg, stop, copy_interval=0.05))
    await asyncio.sleep(0.3)
    with pytest.raises(AlreadyRunning):
        await run_service(cfg, asyncio.Event())
    stop.set()
    await asyncio.wait_for(first, 20)


async def test_token_never_lands_on_disk(fake_tg, make_config):
    cfg = make_config(api_root=fake_tg.url)
    fake_tg.fail("getUpdates", status=500)
    fake_tg.add_document(OWNER, "a.pdf", b"%PDF")
    await run_until(cfg, lambda: copied_count(cfg) == 1)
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


async def test_a_press_without_a_host_says_the_button_no_longer_works(fake_tg, make_config):
    """Without a host Core shows no buttons in the family bot: a press there is old or forged."""
    cfg = make_config(api_root=fake_tg.url)
    fake_tg.press(OWNER, {"message_id": 900001, "chat": {"id": OWNER, "type": "private"}}, "f" * 32)
    await run_until(cfg, lambda: fake_tg.answered)
    assert fake_tg.answered == [{"callback_query_id": "cb1", "text": "This button no longer works."}]


async def test_a_document_sent_again_is_kept_once_and_acknowledged_twice(fake_tg, make_config):
    """#62: the second sending is an arrival of the document the space already holds."""
    cfg = make_config(api_root=fake_tg.url)
    fake_tg.add_document(OWNER, "Invoice.pdf", b"%PDF-1.4 invoice")
    await run_until(cfg, lambda: copied_count(cfg) == 1)
    fake_tg.add_document(OWNER, "Invoice (1).pdf", b"%PDF-1.4 invoice", caption="again")
    await run_until(cfg, lambda: len(query(cfg, "SELECT 1 FROM arrival")) == 2 and len(receipts(fake_tg)) == 2)
    assert len(evidence_rows(cfg)) == 1
    assert len([p for p in cfg.incoming_dir.rglob("*") if p.is_file()]) == 1
    assert receipts(fake_tg) == ["📄 got it", "📄 got it"]  # a Monday adds the week: not a receipt


async def test_the_same_file_twice_in_an_album_is_one_document(fake_tg, make_config):
    """#62: the album's twins merge once it is quiet, before anything is copied."""
    cfg = make_config(api_root=fake_tg.url)
    fake_tg.add_document(OWNER, "a.pdf", b"%PDF-1.4 same", media_group_id="g")
    fake_tg.add_document(OWNER, "b.pdf", b"%PDF-1.4 same", media_group_id="g")
    await run_until(cfg, lambda: copied_count(cfg) == 1 and query(cfg, "SELECT 1 FROM merged_record WHERE cleaned"))
    assert len(evidence_rows(cfg)) == 1
    assert len(list(cfg.documents_dir.rglob("*.pdf"))) == 1
    assert len([p for p in cfg.incoming_dir.rglob("*") if p.is_file()]) == 1


async def test_an_imported_original_is_copied_and_a_resend_is_an_arrival(fake_tg, make_config, tmp_path):
    """Stage 3c, the final review's I5: a vault record is ready to copy at once, and settled for #62."""
    from klepa_core import importer
    from klepa_core.app import init_layout
    from test_vault import original

    cfg = make_config(api_root=fake_tg.url)
    init_layout(cfg)
    root = tmp_path / "Family Brain"
    original(root, "raw/pasha/2026/11/Invoice.pdf", data=b"%PDF-1.4 invoice")
    importer.run(cfg, root)
    fake_tg.add_document(OWNER, "Invoice.pdf", b"%PDF-1.4 invoice")
    await run_until(cfg, lambda: copied_count(cfg) == 1 and len(query(cfg, "SELECT 1 FROM arrival")) == 2)
    assert len(evidence_rows(cfg)) == 1


async def test_a_member_who_blocked_the_bot_raises_an_alert_for_the_owner(fake_tg, make_config):
    """Fenced delivery closed (2026-12-06): the family outbox's blocked chat reaches the owner's alerts."""
    from helpers import MEMBER

    cfg = make_config(api_root=fake_tg.url)
    fake_tg.fail("sendMessage", status=403, description="Forbidden: bot was blocked by the user")
    fake_tg.add_text(MEMBER, "hello")
    await run_until(
        cfg, lambda: query(cfg, "SELECT 1 FROM event_log WHERE kind='alert_unsent' AND data LIKE '%member_blocked%'")
    )
    assert [tuple(r) for r in query(cfg, "SELECT person_id FROM blocked_chat")] == [("member",)]


async def test_a_message_from_a_member_who_had_blocked_the_bot_clears_it(fake_tg, make_config):
    from helpers import MEMBER
    from klepa_core import db
    from klepa_core.blocked import mark

    cfg = make_config(api_root=fake_tg.url)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    mark(conn, MEMBER, "member")
    conn.close()
    fake_tg.add_text(MEMBER, "hello again")
    await run_until(cfg, lambda: len(fake_tg.sent) == 1)
    events = [json.loads(r[0]) for r in query(cfg, "SELECT data FROM event_log WHERE kind='member_unblocked_bot'")]
    assert events == [{"person": "member", "by": "message"}]
    assert query(cfg, "SELECT COUNT(*) FROM blocked_chat")[0][0] == 0
