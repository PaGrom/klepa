"""An own Telegram Bot API server in --local mode (part b of #137, 2026-12-05): files up to 2 GB, taken from the
server's disk. Channel mode (#442): OpenClaw downloads a member's file itself; Core's own download is its poller's,
in a restore's hold and for what the hold journalled, which the usual run's settle processes. Here the hold's
gatekeeper runs on its own against the fake Telegram, processing as the settle does."""

import asyncio

import aiohttp

from helpers import BASE_CONFIG, OWNER, evidence_rows, host_peers, query, sent_texts
from klepa_core import botapi, db
from klepa_core.app import init_layout
from klepa_core.config import read_token
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.gatekeeper.receipts import ReceiptBatcher
from klepa_core.gatekeeper.service import Gatekeeper
from klepa_core.host.queue import HostQueue
from klepa_core.journal import InboundJournal
from klepa_core.locale import load_locale
from klepa_core.telegram.client import BotApi

EN = load_locale("en")
BIG = 25 * 1024 * 1024


def local(make_config, fake_tg, tmp_path, *, mode="local"):
    """The family bot on the fake as its own local server: the config allows it, and Core's state says it is in use."""
    port = int(fake_tg.url.rsplit(":", 1)[1])
    text = BASE_CONFIG.replace(
        'api_root = "{api_root}"', f'api_root = "{{api_root}}"\nbot_api = "local"\nbot_api_port = {port}'
    )
    cfg = make_config(api_root=fake_tg.url, text=text)  # the fake plays the cloud and the own server both
    fake_tg.local_dir = cfg.data_dir / "botapi"
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    conn.execute("INSERT INTO host_setting(key, value) VALUES ('botapi_mode', ?)", (mode,))
    conn.close()
    return cfg


def handed_on(cfg):
    """The file's batch became one message for the model."""
    return len(query(cfg, "SELECT id FROM host_message WHERE kind = 'attachment'")) == 1


async def run_until(cfg, predicate, *, timeout=15.0):
    """Core's own poller of the family bot and its gatekeeper, host-less, as app._restore_hold builds them:
    each update is journalled, then processed, as the usual run's settle does after the hold."""
    init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    journal = InboundJournal(cfg.journal_path)
    stop = asyncio.Event()
    try:
        events = EventLog(conn)
        store = EvidenceStore(conn, cfg.incoming_dir, cfg.documents_dir, b"k" * 32, cfg.timezone, events)
        async with aiohttp.ClientSession() as session:
            root, local_dir = botapi.family_root(cfg, conn)
            api = BotApi(session, root, read_token(cfg), local_dir=local_dir)
            outbox = Outbox(conn, api, events)
            queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
            batcher = ReceiptBatcher(journal, cfg.batch_window_seconds, host=queue)
            gatekeeper = Gatekeeper(cfg, api, journal, store, outbox, batcher, events, copy_interval=0.05,
                                    retry_seconds=0.2)  # fmt: skip

            async def journalled(update_id, update):
                """The hold answers nothing here: the update waits in the journal."""
                arrived.set()

            async def usual_run():
                """What the run after the hold does: settle takes the journalled updates once, and the file loop what
                waits for a retry (ChannelIntake.settle and process_files)."""
                while not stop.is_set():
                    if arrived.is_set():
                        arrived.clear()
                        await gatekeeper.process_pending()
                    await gatekeeper.process_waiting()
                    await asyncio.sleep(0.05)

            arrived = asyncio.Event()
            gatekeeper.holding = journalled
            loops = [asyncio.create_task(gatekeeper.poll_forever(stop)), asyncio.create_task(usual_run()),
                     asyncio.create_task(outbox.run(stop))]  # fmt: skip
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            try:
                while not predicate():
                    for task in loops:
                        if task.done():
                            task.result()
                    if loop.time() > deadline:
                        raise AssertionError("condition not reached in time")
                    await asyncio.sleep(0.05)
            finally:
                stop.set()
                await asyncio.wait_for(asyncio.gather(*loops), 20)
    finally:
        journal.close()
        conn.close()


async def test_local_mode_takes_a_big_file_from_the_servers_disk(fake_tg, make_config, tmp_path):
    cfg = local(make_config, fake_tg, tmp_path)
    data = b"PK archive" * 100
    fake_tg.add_document(OWNER, "photos.zip", data, mime="application/zip", file_size=BIG)
    fake_tg.files["FILE1"]["size"] = len(data)  # what the server really holds
    await run_until(cfg, lambda: handed_on(cfg))
    row = evidence_rows(cfg)[0]
    assert row["state"] == "stored"
    assert (cfg.incoming_dir / row["incoming_path"]).read_bytes() == data
    assert not any(path.is_file() for path in (cfg.data_dir / "botapi").rglob("*"))  # the server's copy is gone


async def test_a_big_file_is_announced_before_its_download(fake_tg, make_config, tmp_path):
    cfg = local(make_config, fake_tg, tmp_path)
    fake_tg.add_document(OWNER, "photos.zip", b"PK", mime="application/zip", file_size=BIG)
    await run_until(cfg, lambda: handed_on(cfg) and sent_texts(fake_tg))
    assert sent_texts(fake_tg)[0] == EN.text("big_file_downloading")


async def test_a_path_outside_the_servers_folder_is_refused(fake_tg, make_config, tmp_path):
    cfg = local(make_config, fake_tg, tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    fake_tg.local_dir = outside  # the server says a path Core never gave it
    fake_tg.add_document(OWNER, "x.pdf", b"%PDF")
    await run_until(cfg, lambda: EN.text("failed") in sent_texts(fake_tg), timeout=20)
    assert evidence_rows(cfg) == []


async def test_a_download_cut_by_a_dead_server_is_tried_again(fake_tg, make_config, tmp_path):
    cfg = local(make_config, fake_tg, tmp_path)
    fake_tg.add_document(OWNER, "x.pdf", b"%PDF")
    fake_tg.fail("getFile", drop=True)
    await run_until(cfg, lambda: len(evidence_rows(cfg)) == 1)
    assert fake_tg.calls.count("getFile") == 2
    assert evidence_rows(cfg)[0]["state"] == "stored"


async def test_over_two_gigabytes_is_too_large_with_its_own_text(fake_tg, make_config, tmp_path):
    cfg = local(make_config, fake_tg, tmp_path)
    fake_tg.add_document(OWNER, "huge.mkv", b"x", mime="video/x-matroska", file_size=2100 * 1024 * 1024)
    await run_until(cfg, lambda: sent_texts(fake_tg) == [EN.text("too_large_local")])
    assert evidence_rows(cfg)[0]["state"] == "too_large"
    assert "getFile" not in fake_tg.calls
