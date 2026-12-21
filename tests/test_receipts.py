import asyncio

import pytest

from helpers import MEMBER, OWNER, host_peers, record
from klepa_core.gatekeeper.receipts import ReceiptBatcher
from klepa_core.host.queue import HostQueue
from klepa_core.locale import load_locale

EN = load_locale("en")


@pytest.fixture
def batching(core_db):
    """A batcher over a queue, with five photos of the owner's journalled and stored."""
    cfg, conn, journal = core_db
    journal.append_batch([{"update_id": i} for i in range(1, 6)], "t")
    for i in range(1, 6):
        record(conn, f"ev{i}", chat_id=OWNER, message_id=9 + i, kind="photo")
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    return ReceiptBatcher(journal, window_seconds=0.1, host=queue), journal, conn


def batches(conn):
    """Each message for the model, as the records it holds."""
    found = {}
    for row in conn.execute(
        "SELECT host_message_id, evidence_id FROM host_message_item ORDER BY host_message_id, position"
    ):
        found.setdefault(row[0], []).append(row[1])
    return list(found.values())


async def test_a_batch_is_one_message_per_chat_after_a_quiet_window(batching):
    batcher, journal, conn = batching
    batcher.add(OWNER, 1, 10, "photo", "ev1")
    batcher.add(OWNER, 2, 11, "photo", "ev2")
    batcher.add(MEMBER, 3, 20, "voice", "ev3")
    batcher.add(OWNER, 2, 11, "photo", "ev2")  # the same message again is ignored
    assert batcher.has_update(2)
    await asyncio.sleep(0.3)
    assert batches(conn) == [["ev1", "ev2"], ["ev3"]]
    assert [update_id for update_id, _ in journal.pending()] == [4, 5]


async def test_hold_keeps_a_slow_album_in_one_batch(batching):
    batcher, _, conn = batching
    batcher.add(OWNER, 1, 10, "photo", "ev1")
    batcher.hold(OWNER)  # the next photo takes longer than the window to download
    await asyncio.sleep(0.25)
    assert batches(conn) == []
    batcher.add(OWNER, 2, 11, "photo", "ev2")
    batcher.hold(OWNER)  # a third download fails and will be retried later
    batcher.release(OWNER)
    await asyncio.sleep(0.25)
    assert batches(conn) == [["ev1", "ev2"]]


async def test_cancel_all_drops_open_batches_which_the_next_start_takes_again(batching):
    batcher, journal, conn = batching
    batcher.add(OWNER, 1, 10, "photo", "ev1")
    batcher.cancel_all()
    await asyncio.sleep(0.2)
    assert batches(conn) == []
    assert journal.state(1) == "new"


async def test_repeated_message_after_hold_still_closes_the_batch(batching):
    batcher, journal, conn = batching
    batcher.add(OWNER, 1, 10, "photo", "ev1")
    batcher.hold(OWNER)  # a download starts ...
    batcher.add(OWNER, 2, 10, "photo", "ev2")  # ... and brings the same message under a new update_id
    assert batcher.has_update(2)
    await asyncio.sleep(0.25)
    assert batches(conn) == [["ev1"]]
    assert [update_id for update_id, _ in journal.pending()] == [3, 4, 5]


async def test_without_a_host_a_batch_waits_in_the_journal(batching):
    """A restore hold, or broken secrets: the next start takes it again."""
    _, journal, conn = batching
    batcher = ReceiptBatcher(journal, window_seconds=0.1)
    batcher.add(OWNER, 1, 10, "photo", "ev1")
    await asyncio.sleep(0.2)
    assert batches(conn) == []
    assert journal.state(1) == "new"


async def test_with_a_host_a_batch_is_one_message_for_it_and_no_receipt(core_db):
    """The model answers on what the files say: a receipt before they are read would invite a question too early."""
    cfg, conn, journal = core_db
    journal.append_batch([{"update_id": i} for i in (1, 2)], "t")
    record(conn, "ev1", chat_id=OWNER, message_id=10, kind="photo")
    record(conn, "ev2", chat_id=OWNER, message_id=11, kind="photo")
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    batcher = ReceiptBatcher(journal, window_seconds=0.1, host=queue)
    batcher.add(OWNER, 2, 11, "photo", "ev2")
    batcher.add(OWNER, 1, 10, "photo", "ev1")
    await asyncio.sleep(0.3)
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0
    [message] = conn.execute("SELECT * FROM host_message WHERE kind='attachment'").fetchall()
    assert (message["chat_id"], message["message_id"], message["source_update_id"]) == (OWNER, 10, 1)
    items = conn.execute("SELECT evidence_id FROM host_message_item ORDER BY position").fetchall()
    assert [row[0] for row in items] == ["ev1", "ev2"]  # in the order they were sent
    assert journal.pending() == []
