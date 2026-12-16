"""Channel mode (v3 phase 1b-5): a member's files are Core's message, and OpenClaw runs no turn on it. Once the batch is
ready (read, and looked at for a draft), Core starts the person's turn itself through the gateway's agent RPC, with
delivery on, on the person's own session, and v2's served text of the batch is the turn's message."""

import asyncio

import pytest

from helpers import MEMBER, Clock, host_peers
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.gatekeeper.receipts import ReceiptBatcher
from klepa_core.gatekeeper.service import Gatekeeper
from klepa_core.host.files import FileTurns
from klepa_core.host.intake import ChannelIntake
from klepa_core.host.queue import HostQueue
from klepa_core.host.turns import TurnRegistry

NOW = 1_800_000_000.0
BOOT = "boot-current-1"


class Stand:
    def __init__(self, core_db, tmp_path):
        cfg, self.conn, self.journal = core_db
        cfg.incoming_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.clock = Clock(NOW)
        self.events = EventLog(self.conn)
        self.queue = HostQueue(
            self.conn, self.journal, cfg.members_by_telegram_id(), host_peers(cfg, 2**51 + 7), clock=self.clock
        )
        outbox = Outbox(self.conn, None, self.events)
        batcher = ReceiptBatcher(outbox, self.journal, 0.0, cfg.locale, host=self.queue)
        store = EvidenceStore(self.conn, cfg.incoming_dir, cfg.documents_dir, b"k" * 32, cfg.timezone, self.events)
        gatekeeper = Gatekeeper(cfg, None, self.journal, store, outbox, batcher, self.events, host=self.queue)
        self.inbound = tmp_path / "inbound"
        self.inbound.mkdir()
        kept = tmp_path / "channel-files"
        gatekeeper.channel_files = kept
        self.intake = ChannelIntake(
            gatekeeper, self.journal, self.queue, clock=self.clock, inbound=self.inbound, kept=kept
        )
        self.turns = TurnRegistry(self.conn, self.queue, clock=self.clock, channel=True)
        self.calls: list[dict] = []
        self.fail = False
        self.ready = True
        self.paused = False
        self.boot: str | None = BOOT
        self.files = FileTurns(
            self.conn,
            self.queue,
            self.turns,
            self.journal,
            self.rpc,
            self.events,
            lambda: self.ready,
            lambda: self.boot,
            holding=lambda: self.paused,
            clock=self.clock,
        )

    async def rpc(self, params):
        if self.fail:
            raise RuntimeError("gateway call failed")
        self.calls.append(params)
        return {"status": "accepted"}

    async def photo(self, *, message_id=10, thread_id=None, caption="the gas meter"):
        path = self.inbound / f"file_{message_id}---9a10.jpg"
        path.write_bytes(b"\xff\xd8 a photo")
        await self.intake.dispatch(
            {
                "sender_id": str(MEMBER),
                "chat_id": str(MEMBER),
                "message_id": str(message_id),
                "session_key": f"agent:main:telegram:direct:{MEMBER}",
                "text": caption,
                "date": 1797320655000,
                "update_id": str(5000 + message_id),
                "thread_id": thread_id,
                "media": True,
                "files": [{"path": str(path), "content_type": "image/jpeg", "kind": "image"}],
            }
        )
        for _ in range(5):
            await asyncio.sleep(0)  # the batch's timer makes the message
        return int(self.conn.execute("SELECT id FROM host_message WHERE kind = 'attachment'").fetchone()[0])

    def events_of(self, kind):
        return [row[0] for row in self.conn.execute("SELECT data FROM event_log WHERE kind = ?", (kind,))]


@pytest.fixture
def stand(core_db, tmp_path):
    return Stand(core_db, tmp_path)


async def test_a_ready_batch_starts_the_persons_turn_once_with_cores_text_of_it(stand):
    row_id = await stand.photo()
    await stand.files.tick()
    await stand.files.tick()  # never twice
    (call,) = stand.calls
    assert call["sessionKey"] == f"agent:main:telegram:direct:{MEMBER}"
    assert call["deliver"] is True
    assert call["idempotencyKey"] == f"replay-{row_id}"
    assert "the gas meter" in call["message"]
    assert "· record ev" in call["message"]  # v2's served text: the model reads the file through Core
    run = stand.conn.execute("SELECT host_message_id, boot_id FROM host_run WHERE run_id = ?", (f"replay-{row_id}",))
    assert tuple(run.fetchone()) == (row_id, BOOT)
    assert stand.turns.replay_person(f"replay-{row_id}", None) == (MEMBER, MEMBER)  # admitted on the person's session
    assert len(stand.events_of("file_turn_started")) == 1


async def test_a_batch_sent_in_a_topic_is_answered_there(stand):
    await stand.photo(thread_id="77")
    await stand.files.tick()
    assert stand.calls[0]["sessionKey"] == f"agent:main:telegram:direct:{MEMBER}:thread:{MEMBER}:77"


async def test_a_batch_being_read_waits(stand, monkeypatch):
    await stand.photo()
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    await stand.files.tick()
    assert stand.calls == []
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: True)
    await stand.files.tick()
    assert len(stand.calls) == 1


@pytest.mark.parametrize("why", ["paused", "not_ready", "no_boot"])
async def test_nothing_starts_while_klepa_is_paused_or_the_gateway_cannot_run_it(stand, why):
    await stand.photo()
    stand.paused, stand.ready = why == "paused", why != "not_ready"
    stand.boot = None if why == "no_boot" else BOOT
    await stand.files.tick()
    assert stand.calls == []
    stand.paused, stand.ready, stand.boot = False, True, BOOT
    await stand.files.tick()
    assert len(stand.calls) == 1


async def test_a_refused_start_is_forgotten_and_tried_again(stand):
    row_id = await stand.photo()
    stand.fail = True
    await stand.files.tick()
    assert stand.events_of("file_turn_failed") == ['{"error": "RuntimeError"}']  # its kind only: never the text
    assert stand.conn.execute("SELECT COUNT(*) FROM host_run").fetchone()[0] == 0
    stand.fail = False
    await stand.files.tick()
    (call,) = stand.calls
    assert call["idempotencyKey"] == f"replay-{row_id}"  # the same key: the gateway runs it once whatever happened
