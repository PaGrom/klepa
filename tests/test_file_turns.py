"""Channel mode (v3 phase 1b-5): a member's files are Core's message, and OpenClaw runs no turn on it. Once the batch is
ready (read, and looked at for a draft), Core starts the person's turn itself through the gateway's agent RPC, with
delivery on, on the person's own session, and v2's served text of the batch is the turn's message."""

import asyncio
import functools
import json
import sqlite3
from datetime import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER, OWNER, Clock, host_peers, topic_table
from klepa_core.db import transaction
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.gatekeeper.receipts import ReceiptBatcher
from klepa_core.gatekeeper.service import Gatekeeper
from klepa_core.host.files import FileTurns
from klepa_core.host.intake import (
    COMING_SECONDS,
    FILE_HOLD_SECONDS,
    JOIN_SECONDS,
    LOOK_SECONDS,
    TOGETHER_SECONDS,
    ChannelIntake,
)
from klepa_core.host.ledger import MISS_SECONDS, Ledger, after_pause
from klepa_core.host.queue import PART_STRIDE, HostQueue
from klepa_core.host.replay import ENDED_GRACE_SECONDS, RESUME_WINDOW_SECONDS, SPOOL_GRACE_SECONDS, Replay
from klepa_core.host.skipped import Skipped
from klepa_core.host.turns import TurnRegistry

NOW = 1_800_000_000.0
BOOT = "boot-current-1"


class Stand:
    def __init__(self, core_db, tmp_path):
        cfg, self.conn, self.journal = core_db
        cfg.incoming_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.clock, self.mono = Clock(NOW), Clock(5_000.0)
        self.events = EventLog(self.conn)
        self.queue = HostQueue(self.conn, self.journal, cfg.members_by_telegram_id(), host_peers(), clock=self.clock)
        outbox = self.outbox = Outbox(self.conn, None, self.events)
        batcher = ReceiptBatcher(self.journal, 0.0, host=self.queue)
        store = EvidenceStore(self.conn, cfg.incoming_dir, cfg.documents_dir, b"k" * 32, cfg.timezone, self.events)
        gatekeeper = Gatekeeper(cfg, None, self.journal, store, outbox, batcher, self.events, host=self.queue)
        self.inbound = tmp_path / "inbound"
        self.inbound.mkdir()
        kept = tmp_path / "channel-files"
        gatekeeper.channel_files = kept
        self.intake = ChannelIntake(
            gatekeeper, self.journal, self.queue, clock=self.clock, inbound=self.inbound, kept=kept
        )
        self.turns = TurnRegistry(self.conn, self.queue, clock=self.clock)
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
            mono=self.mono,
        )
        self.ledger = Ledger(
            self.conn, self.journal, outbox, cfg.locale, self.events, lambda: True,
            clock=self.clock, mono=self.mono, boot=lambda: self.boot, waits=self.intake.waits_for_files,
            quiet=cfg.quiet_hours, zone=ZoneInfo("Europe/Berlin"),
        )  # fmt: skip

    def later(self, seconds):
        self.clock.advance(seconds)
        self.mono.advance(seconds)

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
        await self.intake.process_files()  # the file loop's pass
        for _ in range(5):
            await asyncio.sleep(0)  # the batch's timer makes the message
        row = self.conn.execute(
            "SELECT id FROM host_message WHERE kind = 'attachment' AND message_id = ?", (message_id,)
        ).fetchone()
        return int(row[0])

    async def take_only(self, *, message_id=10, thread_id=None):
        """A photo's dispatch alone: its file is journaled 'new', and the file loop has not taken it through yet."""
        path = self.inbound / f"file_{message_id}---9a10.jpg"
        path.write_bytes(b"\xff\xd8 a photo")
        await self.intake.dispatch(
            {
                "sender_id": str(MEMBER),
                "chat_id": str(MEMBER),
                "message_id": str(message_id),
                "session_key": f"agent:main:telegram:direct:{MEMBER}",
                "text": "the gas meter",
                "date": 1797320655000,
                "update_id": str(5000 + message_id),
                "thread_id": thread_id,
                "media": True,
                "files": [{"path": str(path), "content_type": "image/jpeg", "kind": "image"}],
            }
        )

    async def text(self, words="and the passport too", *, message_id=11, thread_id=None):
        """A member's text as OpenClaw dispatched it: True, Core keeps it and OpenClaw runs no turn."""
        return await self.intake.dispatch(
            {
                "sender_id": str(MEMBER),
                "chat_id": str(MEMBER),
                "message_id": str(message_id),
                "session_key": f"agent:main:telegram:direct:{MEMBER}",
                "text": words,
                "date": 1797320656000,
                "update_id": str(5000 + message_id),
                "thread_id": thread_id,
            }
        )

    def replay(self):
        return Replay(
            self.conn, self.intake, self.turns, self.journal, self.rpc, self.events, lambda: self.ready,
            lambda: self.boot, clock=self.clock, mono=self.mono,
        )  # fmt: skip

    def end(self, row_id, run="replay"):
        """The run of the row ended with no answer the person got: blocked, refused, or its model failed."""
        self.turns.ended(f"{run}-{row_id}" if run == "replay" else run)

    def lost_notes(self):
        return [
            row[0]
            for row in self.conn.execute("SELECT idempotency_key FROM outbound WHERE idempotency_key LIKE 'lost:%'")
        ]

    def events_of(self, kind):
        return [row[0] for row in self.conn.execute("SELECT data FROM event_log WHERE kind = ?", (kind,))]


def one_talk(stand, replay):
    """As Core wires it (#718): the tab is the chat's conversation, and a held question starts with the files' turn."""
    stand.turns.agents.tab_of = lambda chat: 77
    stand.files.release = replay.press
    stand.files.waits = functools.partial(stand.intake.waits_for_files, started=True)
    stand.intake.starting = stand.files.starting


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
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))  # a topic Klepa made (#330: no other thread is one)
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


async def test_a_refused_start_is_tried_again_once_then_left_to_the_ledger(stand):
    row_id = await stand.photo()
    stand.fail = True
    await stand.files.tick()
    assert stand.events_of("file_turn_failed") == ['{"error": "RuntimeError"}']  # its kind only: never the text
    stand.later(ENDED_GRACE_SECONDS + 1)
    await stand.files.tick()  # once more, under the same key: the gateway may have taken the first (re-review N2)
    await stand.files.tick()
    assert len(stand.events_of("file_turn_failed")) == 2
    assert [row[0] for row in stand.conn.execute("SELECT run_id FROM host_run")] == [f"replay-{row_id}"]
    stand.fail = False
    stand.later(60)
    await stand.files.tick()
    assert stand.calls == []  # twice is all: the ledger tells the person
    stand.later(MISS_SECONDS)
    stand.ledger.sweep()
    stand.later(MISS_SECONDS)
    stand.ledger.sweep()
    assert stand.lost_notes() == [f"lost:{MEMBER}:10"]
    assert row_id


@pytest.mark.parametrize("how", ["blocked", "send_failed"])
async def test_a_file_turn_with_no_answer_the_person_got_is_started_again_once(stand, how):
    row_id = await stand.photo()
    await stand.files.tick()
    run = f"replay-{row_id}"
    if how == "blocked":  # a pause or a refusal at turn_start: the run ends, its row stays open
        stand.end(row_id)
    else:  # its reply closed the row, then OpenClaw failed to send it
        stand.conn.execute("UPDATE host_message SET answered_at = ? WHERE id = ?", (stand.clock(), row_id))
        assert stand.turns.reopen(run) == row_id
    await stand.files.tick()
    assert len(stand.calls) == 1  # a failed send is reported a little after the end
    stand.later(ENDED_GRACE_SECONDS + 1)
    await stand.files.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [run, f"{run}-again"]
    assert stand.calls[1]["message"] == stand.calls[0]["message"]
    stand.end(row_id, run=f"{run}-again")
    stand.later(60)
    await stand.files.tick()
    assert len(stand.calls) == 2


async def test_a_deleted_tab_costs_the_files_no_try(stand):
    """#719: one more start after the two, and never another."""
    row_id = await stand.photo()
    runs = [f"replay-{row_id}", f"replay-{row_id}-again", f"replay-{row_id}-tab-again"]
    for number, run_id in enumerate(runs, 1):
        stand.later(ENDED_GRACE_SECONDS + 1)
        await stand.files.tick()
        assert [call["idempotencyKey"] for call in stand.calls] == runs[:number]
        stand.turns.close(run_id)
        assert stand.turns.tab_gone(run_id) if number == 2 else stand.turns.reopen(run_id, refused=True)
        stand.turns._tab_cost.clear()  # as after a restart of Core
    stand.later(60)
    await stand.files.tick()
    assert len(stand.calls) == 3


async def test_a_file_turn_whose_answer_may_have_arrived_is_not_started_again(stand):
    row_id = await stand.photo()
    await stand.files.tick()
    assert stand.turns.leave(f"replay-{row_id}")
    stand.later(ENDED_GRACE_SECONDS + 60)
    await stand.files.tick()
    assert len(stand.calls) == 1
    assert stand.ledger.unsure() == 1


async def test_a_files_answer_goes_where_its_place_is_now(stand):
    """#719: the tab it was sent in may be gone."""

    async def place(chat, thread):
        return {77: 88}[thread]

    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    stand.files.place = place
    await stand.photo(thread_id="77")
    await stand.files.tick()
    assert stand.calls[0]["threadId"] == "88"


async def test_the_line_for_a_later_file_of_an_album_names_a_message_telegram_knows(stand):
    row_id = await stand.photo()
    stand.conn.execute("UPDATE host_message SET message_id = ? WHERE id = ?", (2 * PART_STRIDE + 10, row_id))
    await stand.files.tick()
    assert stand.turns.leave(f"replay-{row_id}")
    stand.later(30)
    assert stand.ledger.unsure() == 1
    row = stand.conn.execute("SELECT payload FROM outbound WHERE idempotency_key = ?", (f"unsure:{MEMBER}:10",))
    assert json.loads(row.fetchone()[0])["reply_to"] == 10


async def test_a_file_turn_that_died_with_the_gateway_is_started_again_after_the_resume_window(stand):
    row_id = await stand.photo()
    await stand.files.tick()
    stand.boot = "boot-after-a-crash"
    await stand.files.tick()
    assert len(stand.calls) == 1  # OpenClaw may resume it itself
    stand.later(RESUME_WINDOW_SECONDS + 1)
    await stand.files.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}", f"replay-{row_id}-again"]


async def test_a_long_file_turn_whose_gateway_died_is_not_told_lost_before_its_second_start(stand):
    """The gateway was back before the ledger looked: its ten minutes went on, and were over before the wait was."""
    replay = stand.replay()
    stand.ledger.owes, stand.ledger.gone = replay.owes, replay.gone
    row_id = await stand.photo()
    await stand.files.tick()
    stand.ledger.sweep()
    stand.later(MISS_SECONDS)
    stand.boot = "boot-newer-1"
    for _ in range(int(RESUME_WINDOW_SECONDS / 5) + 1):
        await replay.tick()
        await stand.files.tick()
        assert stand.ledger.sweep() == 0
        stand.later(5)
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}", f"replay-{row_id}-again"]
    stand.boot = "boot-newer-2"  # and that one died too: told once the wait is over
    await replay.tick()
    assert stand.ledger.sweep() == 0
    stand.later(RESUME_WINDOW_SECONDS)
    await replay.tick()
    await stand.files.tick()
    assert stand.ledger.sweep() == 1
    assert len(stand.calls) == 2


async def test_a_question_whose_turn_died_with_its_files_starts_again_behind_them(stand):
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    replay = stand.replay()
    one_talk(stand, replay)
    reading = stand.queue.read_ended
    stand.queue.read_ended = lambda row: False
    batch = await stand.photo(message_id=10, thread_id="77")
    await stand.text("what is the number?", message_id=11)
    stand.queue.read_ended = reading
    await stand.files.tick()
    assert len(stand.calls) == 2
    stand.boot = "boot-newer-1"
    await replay.tick()
    await stand.files.tick()
    stand.later(RESUME_WINDOW_SECONDS)
    await replay.tick()  # the replay's tick comes first
    assert len(stand.calls) == 2
    await stand.files.tick()
    await replay.tick()
    question = stand.conn.execute("SELECT id FROM host_message WHERE message_id = 11").fetchone()[0]
    assert [call["idempotencyKey"] for call in stand.calls][2:] == [f"replay-{batch}-again", f"replay-{question}-again"]


async def test_a_text_does_not_wait_for_files_nobody_starts_any_more(stand):
    """Their turn died over a day ago, and the gateway was away since."""
    replay = stand.replay()
    await stand.photo(message_id=10)
    await stand.files.tick()
    stand.boot, stand.ready = None, False
    stand.later(25 * 3600)
    stand.boot, stand.ready = "boot-newer-1", True
    await stand.text("hello?", message_id=11)
    question = stand.conn.execute("SELECT id FROM host_message WHERE message_id = 11").fetchone()[0]
    assert await replay.press(5011) is True
    stand.boot = "boot-newer-2"
    await replay.tick()
    stand.later(RESUME_WINDOW_SECONDS)
    await replay.tick()
    assert [call["idempotencyKey"] for call in stand.calls][1:] == [f"replay-{question}", f"replay-{question}-again"]


async def test_an_answered_file_turn_is_never_started_again(stand):
    row_id = await stand.photo()
    await stand.files.tick()
    stand.conn.execute("UPDATE host_message SET answered_at = ? WHERE id = ?", (stand.clock(), row_id))
    stand.end(row_id)
    stand.later(MISS_SECONDS / 2)
    await stand.files.tick()
    assert len(stand.calls) == 1


async def test_a_text_left_open_does_not_hold_the_chats_files(stand):
    """A text of the chat with no update of its own (OpenClaw's, or a paused one the ledger told lost) is never
    in the way of a later photo (final review I2)."""
    stand.conn.execute(
        "INSERT INTO host_message(kind, chat_id, sender_id, message_id, source_update_id, date, created_at, missed_at) "
        "VALUES ('text', ?, ?, 5, 5005, 0, ?, ?)",
        (MEMBER, MEMBER, stand.clock(), stand.clock()),
    )
    await stand.photo()
    await stand.files.tick()
    assert len(stand.calls) == 1


async def test_a_chats_later_batch_waits_for_its_earlier_one(stand, monkeypatch):
    first = await stand.photo(message_id=10)
    await stand.photo(message_id=11)
    real = stand.queue.ready
    monkeypatch.setattr(stand.queue, "ready", lambda row: int(row["id"]) != first and real(row))
    await stand.files.tick()
    assert stand.calls == []
    monkeypatch.setattr(stand.queue, "ready", real)
    await stand.files.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{first}", f"replay-{first + 1}"]


async def test_a_file_turn_never_answered_is_told_lost_ten_minutes_after_it_started(stand, monkeypatch):
    """The ledger's note, as for a text; the time a batch was read does not count (Review Focus 5)."""
    await stand.photo()
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    stand.later(MISS_SECONDS * 2)  # read for long
    stand.ledger.sweep()
    assert stand.lost_notes() == []
    monkeypatch.undo()
    row_id = int(stand.conn.execute("SELECT id FROM host_message WHERE kind = 'attachment'").fetchone()[0])
    await stand.files.tick()
    stand.end(row_id)  # no answer, and none from its second start either
    stand.later(ENDED_GRACE_SECONDS + 1)
    await stand.files.tick()
    stand.end(row_id, run=f"replay-{row_id}-again")
    stand.ledger.sweep()
    stand.later(MISS_SECONDS / 2)
    stand.ledger.sweep()
    assert stand.lost_notes() == []
    stand.later(MISS_SECONDS / 2)
    stand.ledger.sweep()
    assert stand.lost_notes() == [f"lost:{MEMBER}:10"]


async def test_a_start_whose_call_failed_though_the_gateway_took_it_is_not_started_again(stand):
    """The CLI gave up on the answer, but the run came (re-review N2): it is the turn, and no second one starts."""
    row_id = await stand.photo()
    stand.fail = True
    await stand.files.tick()
    run = f"replay-{row_id}"
    stand.conn.execute("UPDATE host_run SET prompt_built_at = ? WHERE run_id = ?", (stand.clock(), run))
    stand.fail = False
    stand.later(ENDED_GRACE_SECONDS + 1)
    await stand.files.tick()
    assert stand.calls == []
    ended = stand.conn.execute("SELECT ended_at FROM host_run WHERE run_id = ?", (run,)).fetchone()[0]
    assert ended is None  # live again: its own end or reply closes the row


async def test_a_refused_start_retried_under_its_own_key_reaches_the_person(stand):
    row_id = await stand.photo()
    stand.fail = True
    await stand.files.tick()
    stand.fail = False
    stand.later(ENDED_GRACE_SECONDS + 1)
    await stand.files.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}"]
    assert stand.turns.replay_person(f"replay-{row_id}", None) == (MEMBER, MEMBER)


# ---- #342: words sent while the chat's file is read go with it (v2's #198) ----
async def test_a_text_sent_while_the_file_is_read_waits_and_reaches_the_model_after_it(stand, monkeypatch):
    row_id = await stand.photo(message_id=10)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    assert await stand.text(message_id=11) is True  # Core keeps it: OpenClaw runs no turn on it
    await stand.files.tick()
    assert stand.calls == []
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: True)
    await stand.files.tick()
    (call,) = stand.calls
    assert call["idempotencyKey"] == f"replay-{row_id}"
    message = call["message"]
    assert message.index("the gas meter") < message.index("and the passport too")
    [joined] = stand.conn.execute("SELECT joined_to FROM host_message WHERE kind = 'text'").fetchall()
    assert joined[0] == row_id


async def test_a_text_sent_before_the_file_loop_took_its_file_waits_too(stand):
    await stand.take_only(message_id=10)
    assert await stand.text(message_id=11) is True


@pytest.mark.parametrize("taken", [False, True])
async def test_a_text_in_another_topic_or_sent_before_the_file_does_not_wait(stand, monkeypatch, taken):
    """`taken`: the file loop made the batch; otherwise the file is still journaled 'new' and the batcher may be open
    (I3: nothing chat-wide holds a text)."""
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    topic_table(stand.journal.conn, (MEMBER, "week", 88))  # a topic Klepa made for something else
    if taken:
        await stand.photo(message_id=10, thread_id="88")
    else:
        await stand.take_only(message_id=10, thread_id="88")
    assert await stand.text(message_id=11) is False  # the chat itself: OpenClaw's turn
    assert await stand.text(message_id=9, thread_id="88") is False  # written before the photo


@pytest.mark.parametrize("taken", [True, False])
@pytest.mark.parametrize(("file_in", "text_in"), [("77", None), (None, "77")], ids=["file in the tab", "file in all"])
async def test_a_question_in_all_waits_for_the_file_in_the_tab_and_is_answered_where_it_was_asked(
    stand, monkeypatch, file_in, text_in, taken
):
    """#718: they are one conversation, so the question goes after the file; it has a turn of its own, for the file's
    answers in the other place."""
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    stand.turns.agents.tab_of = lambda chat: 77
    read = {"over": False}
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: read["over"])
    await (stand.photo if taken else stand.take_only)(message_id=10, thread_id=file_in)
    assert await stand.text("what is the number?", message_id=11, thread_id=text_in) is True
    replay = stand.replay()
    stand.later(SPOOL_GRACE_SECONDS + 1)
    assert replay.due() == []
    if not taken:
        await stand.intake.process_files()
        for _ in range(5):
            await asyncio.sleep(0)
    one_talk(stand, replay)
    read["over"] = True
    await stand.files.tick()
    await stand.files.tick()  # never twice
    turn, asked = stand.calls  # the question right behind the file, so nothing written later overtakes it
    chat = f"agent:main:telegram:direct:{MEMBER}"
    assert "what is the number?" not in turn["message"]
    assert (turn["sessionKey"], turn.get("threadId")) == (chat, file_in)
    assert "what is the number?" in asked["message"]
    assert (asked["sessionKey"], asked.get("threadId")) == (chat, text_in)


@pytest.mark.parametrize(("file_in", "word_in"), [("77", None), (None, 77)], ids=["file in the tab", "file in all"])
async def test_a_cancel_word_knows_of_a_file_still_coming_in_the_other_place_of_the_conversation(
    stand, file_in, word_in
):
    """#562 with #718: said in the chat, it may mean the file just sent into the tab, and the other way round."""
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    await stand.take_only(message_id=10, thread_id=file_in)
    assert stand.intake.file_coming(MEMBER, 11, word_in) is True
    assert stand.intake.file_coming(MEMBER, 11, 5) is False  # another topic
    assert stand.intake.file_coming(MEMBER, 9, word_in) is False  # said before the file


async def test_what_is_written_while_the_files_turn_is_being_started_goes_behind_it_in_order(stand, monkeypatch):
    """The call of the gateway takes seconds: what came in them went to OpenClaw at once, before the file."""
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    one_talk(stand, stand.replay())
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    await stand.photo(message_id=10, thread_id="77")
    assert await stand.text("first?", message_id=11) is True
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: True)
    accepts = stand.rpc

    async def slow(params):
        if not stand.calls:  # the file's own
            assert await stand.text("second?", message_id=12, thread_id="77") is True
        elif len(stand.calls) == 1:
            assert await stand.text("third?", message_id=13) is True
        return await accepts(params)

    stand.files.rpc = stand.files.release.__self__.rpc = slow
    await stand.files.tick()
    assert [next((w for w in ("first?", "second?", "third?") if w in c["message"]), "file") for c in stand.calls] == [
        "file", "first?", "second?", "third?"
    ]  # fmt: skip
    assert [call.get("threadId") for call in stand.calls] == ["77", None, "77", None]
    assert await stand.text("later?", message_id=14) is False  # OpenClaw's own turn, which it queues behind these


async def test_a_question_waits_for_the_files_second_start_when_the_first_failed(stand):
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    one_talk(stand, stand.replay())
    stand.queue.read_ended = lambda row: False
    row_id = await stand.photo(message_id=10, thread_id="77")
    await stand.text("what is the number?", message_id=11)
    stand.queue.read_ended = lambda row: True
    stand.fail = True
    await stand.files.tick()
    assert stand.calls == []
    stand.fail = False
    stand.later(ENDED_GRACE_SECONDS + 1)
    await stand.files.tick()
    assert ["what is the number?" in call["message"] for call in stand.calls] == [False, True]
    assert stand.calls[0]["idempotencyKey"] == f"replay-{row_id}"


async def test_a_question_goes_behind_a_start_that_was_taken_though_its_call_failed(stand):
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    one_talk(stand, stand.replay())
    stand.queue.read_ended = lambda row: False
    row_id = await stand.photo(message_id=10, thread_id="77")
    await stand.text("what is the number?", message_id=11)
    stand.queue.read_ended = lambda row: True
    stand.fail = True
    await stand.files.tick()
    stand.fail = False
    stand.turns.prompt_built(f"replay-{row_id}", BOOT, MEMBER, MEMBER)  # the gateway had it all the same
    stand.later(ENDED_GRACE_SECONDS + 1)
    await stand.files.tick()
    [asked] = stand.calls
    assert "what is the number?" in asked["message"]


async def test_a_start_that_breaks_holds_nobodys_texts(stand, monkeypatch):
    await stand.photo(message_id=10)

    def locked(row):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(stand.queue, "issue", locked)
    with pytest.raises(sqlite3.OperationalError):
        await stand.files.tick()
    assert stand.files.starting == set()


async def test_a_question_the_gateway_does_not_take_is_not_overtaken_by_the_next(stand):
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    one_talk(stand, stand.replay())
    stand.queue.read_ended = lambda row: False
    await stand.photo(message_id=10, thread_id="77")
    await stand.text("first?", message_id=11)
    await stand.text("second?", message_id=12)
    stand.queue.read_ended = lambda row: True
    accepts = stand.rpc

    async def refuses_first(params):
        if "first?" in params["message"]:
            raise RuntimeError("gateway call failed")
        return await accepts(params)

    stand.files.rpc = stand.files.release.__self__.rpc = refuses_first
    await stand.files.tick()
    assert len(stand.calls) == 1  # the file's alone


async def test_a_file_cancelled_while_the_one_before_it_starts_has_no_turn(stand):
    first = await stand.photo(message_id=10)
    second = await stand.photo(message_id=12)
    accepts = stand.rpc

    async def cancels(params):
        stand.conn.execute("UPDATE host_message SET cancelled_at = 1, answered_at = 1 WHERE id = ?", (second,))
        return await accepts(params)

    stand.files.rpc = cancels
    await stand.files.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{first}"]


async def test_a_question_in_all_waits_for_every_file_before_it(stand, monkeypatch):
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    stand.turns.agents.tab_of = lambda chat: 77
    replay = stand.replay()
    one_talk(stand, replay)
    first = await stand.photo(message_id=10, thread_id="77")
    await stand.photo(message_id=11, thread_id="77")
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: row["id"] == first)
    assert await stand.text("which is newer?", message_id=12) is True
    await stand.files.tick()
    assert len(stand.calls) == 1
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: True)
    await stand.files.tick()
    assert ["which is newer?" in call["message"] for call in stand.calls] == [False, False, True]


def spoken_to(stand):
    """The message id of each file's turn, with the words of the person's it took."""
    words = ("and this one?", "of the first")
    ids = {f"replay-{row['id']}": row["message_id"] for row in stand.conn.execute("SELECT * FROM host_message")}
    return [(ids[call["idempotencyKey"]], [w for w in words if w in call["message"]]) for call in stand.calls]


@pytest.mark.parametrize("second", ["being read", "read too", "only taken"])
async def test_words_after_two_files_go_with_the_second_though_the_first_starts_late(stand, monkeypatch, second):
    """#733: all of it came while the first was still being read; its turn does not have the second."""
    stand.files.later_file = stand.intake.waits_for_later_file
    first = await stand.photo(message_id=10)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    await stand.text("of the first", message_id=11)
    if second == "only taken":
        await stand.take_only(message_id=12)
    else:
        await stand.photo(message_id=12)
    await stand.text("and this one?", message_id=13)
    await stand.files.tick()
    assert stand.calls == []
    if second != "read too":
        monkeypatch.setattr(stand.queue, "read_ended", lambda row: row["id"] == first)
        await stand.files.tick()
        assert spoken_to(stand) == [(10, ["of the first"])]
        [waits] = stand.conn.execute("SELECT joined_to FROM host_message WHERE message_id = 13")
        assert waits["joined_to"] is None
    await stand.intake.process_files()
    for _ in range(5):
        await asyncio.sleep(0)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: True)
    await stand.files.tick()
    assert spoken_to(stand) == [(10, ["of the first"]), (12, ["and this one?"])]


async def test_a_file_of_the_first_message_itself_is_no_later_one(stand):
    """A second file of one message is known by an id of Core's own (PART_STRIDE), and may still be journaled."""
    await stand.take_only(message_id=10)
    assert stand.intake.file_coming(MEMBER, 13, None, after=9) is True
    assert stand.intake.file_coming(MEMBER, 13, None, after=10) is False
    second = {"chat": {"id": MEMBER}, "from": {"id": MEMBER}, "message_id": 10 + PART_STRIDE}
    assert stand.intake._before(second, MEMBER, MEMBER, 13, None, after=9) is True
    assert stand.intake._before(second, MEMBER, MEMBER, 13, None, after=10) is False


@pytest.mark.parametrize("why", ["cancelled", "read for too long", "someone else's", "in another topic"])
async def test_words_go_with_the_first_file_when_no_other_one_takes_them(stand, monkeypatch, why):
    topic_table(stand.journal.conn, (MEMBER, "week", 88))
    stand.files.later_file = stand.intake.waits_for_later_file
    first = await stand.photo(message_id=10)
    second = await stand.photo(message_id=11, thread_id="88" if why == "in another topic" else None)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    await stand.text("and this one?", message_id=12)
    if why == "cancelled":
        stand.conn.execute("UPDATE host_message SET cancelled_at = 1, answered_at = 1 WHERE id = ?", (second,))
    elif why == "someone else's":
        stand.conn.execute("UPDATE host_message SET sender_id = sender_id + 1 WHERE id = ?", (second,))
    elif why == "read for too long":
        stand.later(FILE_HOLD_SECONDS + 1)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: row["id"] == first)
    await stand.files.tick()
    assert spoken_to(stand) == [(10, ["and this one?"])]


async def test_a_held_text_is_not_replayed_while_its_file_is_read_and_is_once_the_batch_is_cancelled(
    stand, monkeypatch
):
    row_id = await stand.photo(message_id=10)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    await stand.text(message_id=11)
    replay = stand.replay()
    stand.later(SPOOL_GRACE_SECONDS + 1)
    assert replay.due() == []
    stand.conn.execute("UPDATE host_message SET cancelled_at = ?, answered_at = ? WHERE id = ?", (NOW, NOW, row_id))
    [due] = replay.due()
    assert due["message_id"] == 11  # the words go on their own


async def test_a_held_text_is_not_told_lost_while_a_long_file_is_read(stand, monkeypatch):
    await stand.photo(message_id=10)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    await stand.text(message_id=11)
    stand.ledger.sweep()
    stand.later(MISS_SECONDS + 1)
    assert stand.ledger.sweep() == 0
    assert stand.lost_notes() == []


async def test_a_held_text_goes_on_alone_once_the_hold_is_over(stand, monkeypatch):
    """Final review of 1b-7b, I1: a file read for longer than the hold lets the text go to the replay within the
    ledger's ten minutes, never to "lost"."""
    await stand.photo(message_id=10)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    await stand.text(message_id=11)
    replay = stand.replay()
    stand.later(FILE_HOLD_SECONDS - 1)
    assert replay.due() == []
    stand.later(2)
    [due] = replay.due()
    assert due["message_id"] == 11
    assert stand.ledger.sweep() == 0


async def test_a_text_joined_to_a_file_turn_is_never_handed_to_openclaw_again(stand, monkeypatch):
    """I2: a dispatch of a joined text between the file turn's start and its close is handled: no second answer."""
    await stand.photo(message_id=10)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    await stand.text(message_id=11)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: True)
    await stand.files.tick()
    assert len(stand.calls) == 1
    assert await stand.text(message_id=11) is True


async def test_a_text_held_for_a_batch_that_is_gone_goes_on_alone(stand, monkeypatch):
    """M1: a batch whose message cannot be made any more lets the texts held for it go to the replay."""
    await stand.photo(message_id=10)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    await stand.text(message_id=11)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: True)
    monkeypatch.setattr(stand.queue, "_message", lambda row: None)
    await stand.files.tick()
    assert stand.calls == []
    [row] = stand.conn.execute("SELECT joined_to FROM host_message WHERE kind = 'text'").fetchall()
    assert row[0] is None
    stand.later(SPOOL_GRACE_SECONDS + 1)
    assert [r["message_id"] for r in stand.replay().due()] == [11]


# ---- #345, #346: a pause does not count, and a run's own end stays an end ----
async def test_a_file_turn_blocked_by_a_long_pause_is_started_again_after_resume(stand):
    row_id = await stand.photo()
    await stand.files.tick()
    pause = stand.clock()
    stand.end(row_id)  # its turn_start found Klepa paused
    stand.paused = True
    stand.later(3 * MISS_SECONDS)
    await stand.files.tick()
    assert len(stand.calls) == 1
    stand.paused = False
    after_pause(stand.conn, pause, stand.clock())
    await stand.files.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}", f"replay-{row_id}-again"]


async def test_a_text_blocked_by_a_long_pause_is_replayed_after_resume(stand):
    assert await stand.text(message_id=11) is False  # OpenClaw's turn
    row_id = stand.conn.execute("SELECT id FROM host_message WHERE kind = 'text'").fetchone()[0]
    stand.turns.preregister("run-of-openclaw", BOOT, row_id)
    pause = stand.clock()
    stand.turns.ended("run-of-openclaw")
    stand.later(3 * MISS_SECONDS)
    after_pause(stand.conn, pause, stand.clock())
    assert stand.conn.execute("SELECT spooled_at FROM host_message WHERE id = ?", (row_id,)).fetchone()[0] is not None
    assert [row["message_id"] for row in stand.replay().due()] == [11]


async def test_a_file_turn_that_just_failed_is_started_again_before_anybody_hears_lost(stand):
    replay = stand.replay()
    stand.ledger.owes = replay.owes
    row_id = await stand.photo()
    await stand.files.tick()
    stand.ledger.sweep()
    stand.later(MISS_SECONDS - 5)  # it waited behind a long turn
    stand.end(row_id)
    stand.later(ENDED_GRACE_SECONDS + 1)
    assert stand.ledger.sweep() == 0
    await stand.files.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}", f"replay-{row_id}-again"]


async def test_a_text_held_for_its_file_goes_with_it_after_a_sleep_of_the_mac(stand, monkeypatch):
    """The hold is counted while the gateway runs: after a night the file's turn has not had its time yet."""
    replay = stand.replay()
    stand.intake.running_time = replay.running_time
    await stand.photo(message_id=10)
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: False)
    assert replay.due() == []  # the gateway runs from now
    await stand.text(message_id=11)
    stand.clock.advance(8 * 3600)  # asleep: the monotonic clock stood still
    assert replay.due() == []
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: True)
    await stand.files.tick()
    [call] = stand.calls
    assert call["message"].startswith("[written ")  # and it says how old it is
    assert stand.conn.execute("SELECT joined_to FROM host_message WHERE message_id = 11").fetchone()[0] is not None


async def test_what_was_told_lost_before_the_pause_is_not_started_after_it(stand):
    row_id = await stand.photo()
    await stand.files.tick()
    stand.end(row_id)
    await stand.text(message_id=11)
    text_id = stand.conn.execute("SELECT id FROM host_message WHERE kind = 'text'").fetchone()[0]
    stand.turns.preregister("run-of-openclaw", BOOT, text_id)
    stand.turns.ended("run-of-openclaw")
    stand.ledger.sweep()
    stand.later(MISS_SECONDS + 1)
    assert stand.ledger.sweep() == 2
    pause = stand.clock()
    stand.later(60)
    after_pause(stand.conn, pause, stand.clock())
    await stand.files.tick()
    assert len(stand.calls) == 1
    assert stand.replay().due() == []


async def test_a_file_turn_cut_by_a_long_absence_of_the_gateway_is_started_again(stand):
    row_id = await stand.photo()
    await stand.files.tick()
    stand.end(row_id)
    stand.later(8 * 3600)  # the Mac slept: the ledger counts none of it
    await stand.files.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}", f"replay-{row_id}-again"]


async def test_a_text_behind_a_long_turn_is_not_replayed_for_a_pause(stand):
    """It has no run: OpenClaw may still hold it, and two runs of it would answer it twice."""
    await stand.text(message_id=11)
    pause = stand.clock()
    stand.later(60)
    after_pause(stand.conn, pause, stand.clock())
    assert stand.conn.execute("SELECT spooled_at FROM host_message WHERE kind = 'text'").fetchone()[0] is None


@pytest.mark.parametrize("first", ["the hook", "the call"])
async def test_a_run_whose_end_was_reported_is_not_taken_for_live_when_its_call_failed(stand, first):
    """#346: the gateway took the start, blocked the turn, and the CLI gave up on its answer: the turn is over, so the
    one restart is due."""
    row_id = await stand.photo()
    run = f"replay-{row_id}"
    stand.fail = True
    if first == "the hook":
        real = stand.files.rpc

        async def slow(params):
            stand.conn.execute("UPDATE host_run SET prompt_built_at = ? WHERE run_id = ?", (stand.clock(), run))
            stand.end(row_id)
            return await real(params)

        stand.files.rpc = slow
        await stand.files.tick()
        stand.files.rpc = real
    else:
        await stand.files.tick()
        stand.conn.execute("UPDATE host_run SET prompt_built_at = ? WHERE run_id = ?", (stand.clock(), run))
        stand.end(row_id)
    stand.fail = False
    stand.later(ENDED_GRACE_SECONDS + 1)
    await stand.files.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"{run}-again"]


async def test_settle_leaves_the_files_taken_at_dispatch_to_the_file_loop(stand):
    """#346: a large file left by a stop must not hold the first dispatches after a start."""
    await stand.take_only(message_id=10)
    assert await stand.text(message_id=11) is True
    await stand.intake.settle()
    assert stand.intake.journal.state(5010) == "new"
    await stand.intake.process_files()
    for _ in range(5):
        await asyncio.sleep(0)
    assert stand.intake.journal.state(5010) == "done"
    await stand.files.tick()
    (call,) = stand.calls
    assert call["message"].index("the gas meter") < call["message"].index("and the passport too")


# ---- #728: a comment comes before the photos it is about ----
SENT = 1797320655  # when the photos of this file's stand were sent


def comes(message_id=10, *, after=0, kind="photo", sender=MEMBER, thread=None):
    """A message OpenClaw took from Telegram and has not handed over yet."""
    message = {
        "message_id": message_id,
        "date": SENT + after,
        "chat": {"id": MEMBER},
        "from": {"id": sender},
        kind: [{}],
    }
    return message if thread is None else message | {"message_thread_id": thread, "is_topic_message": True}


class Behind:
    """OpenClaw's queue as Core looks into it: `later` is there at once, `late` once Core looked `looks` times."""

    def __init__(self, stand, *later, late=(), looks=0):
        self.asked, self.slept = 0, 0.0
        self.later, self.late, self.looks, self.stand = list(later), list(late), looks, stand
        stand.intake.later, stand.intake.sleep, stand.intake.mono = self.read, self.sleep, stand.mono

    async def read(self, chat, after):
        self.asked += 1
        found = self.later + (self.late if self.asked > self.looks else [])
        return [message for message in found if message["message_id"] > after]

    async def sleep(self, seconds):
        self.slept += seconds
        self.stand.mono.advance(seconds)


async def comment(stand, words, *, message_id=9, thread_id=None, raw=None):
    if raw is not None:

        async def updates(update_id):
            return {"message_id": message_id, "date": SENT, "chat": {"id": MEMBER}} | raw

        stand.intake.updates = updates
    facts = {
        "sender_id": str(MEMBER), "chat_id": str(MEMBER), "message_id": str(message_id), "text": words,
        "session_key": f"agent:main:telegram:direct:{MEMBER}", "date": SENT * 1000,
        "update_id": str(5000 + message_id), "thread_id": thread_id,
    }  # fmt: skip
    held = await stand.intake.dispatch(facts)
    stand.intake.updates = None
    return held


async def test_a_comment_goes_with_the_photo_right_behind_it_as_one_message(stand):
    behind = Behind(stand, comes(10))
    assert await comment(stand, "the new contract") is True  # Core keeps it: OpenClaw runs no turn
    assert behind.slept == 0
    await stand.replay().tick()
    assert stand.calls == []
    row_id = await stand.photo(message_id=10, caption="")
    stand.later(SPOOL_GRACE_SECONDS + 1)
    await stand.replay().tick()  # the file is Core's now, and its turn not started yet
    assert stand.calls == []
    await stand.files.tick()
    (call,) = stand.calls
    assert call["idempotencyKey"] == f"replay-{row_id}"
    assert call["message"].index("the new contract") < call["message"].index("record ev")  # in the order sent
    stand.later(SPOOL_GRACE_SECONDS + 1)
    await stand.replay().tick()
    assert len(stand.calls) == 1


async def test_a_comment_stays_with_its_photo_when_the_gateway_dies_under_their_turn(stand):
    Behind(stand, comes(10))
    replay = stand.replay()
    stand.ledger.owes, stand.ledger.gone = replay.owes, replay.gone
    assert await comment(stand, "the new contract") is True
    row_id = await stand.photo(message_id=10, caption="")
    await stand.files.tick()
    stand.boot = "boot-newer-1"
    for _ in range(int(RESUME_WINDOW_SECONDS / 5) + 1):
        await replay.tick()
        await stand.files.tick()
        stand.ledger.sweep()
        stand.later(5)
    assert [(call["idempotencyKey"], "the new contract" in call["message"]) for call in stand.calls] == [
        (f"replay-{row_id}", True),
        (f"replay-{row_id}-again", True),
    ]
    assert stand.lost_notes() == []


async def test_a_plain_message_costs_one_look_and_no_wait(stand):
    behind = Behind(stand)
    assert await comment(stand, "remind me to call the bank tomorrow") is False
    assert await comment(stand, "what is this?", message_id=8) is False  # a question is never slower
    assert await comment(stand, "do this", message_id=7, raw={"reply_to_message": {"message_id": 3}}) is False
    assert await comment(stand, "this " + "and more of it " * 6, message_id=6) is False
    assert (behind.asked, behind.slept) == (4, 0)


async def test_words_that_point_at_something_are_worth_a_short_wait(stand):
    behind = Behind(stand, late=[comes(10, after=2)], looks=4)
    assert await comment(stand, "Add this too") is True
    assert 0 < behind.slept <= LOOK_SECONDS
    behind = Behind(stand)
    assert await comment(stand, "Add this too", message_id=8) is False  # nothing came: OpenClaw's own turn
    assert LOOK_SECONDS - 0.5 <= behind.slept <= LOOK_SECONDS


@pytest.mark.parametrize(
    "other",
    [
        comes(10, after=TOGETHER_SECONDS + 1),
        comes(10, sender=OWNER),
        comes(10, thread=77),
        comes(10, kind="sticker"),
        comes(10, kind="text"),
    ],
    ids=["later", "somebody else's", "in another topic", "a sticker", "a text"],
)
async def test_a_comment_waits_for_nothing_else(stand, other):
    Behind(stand, other)
    assert await comment(stand, "the new contract") is False


async def test_a_forwarded_text_is_no_comment(stand):
    behind = Behind(stand, comes(10))
    assert await comment(stand, "this", raw={"forward_origin": {"type": "user"}}) is False
    assert behind.asked == 0


async def test_a_look_that_fails_holds_nothing(stand):
    async def broken(chat, after):
        raise OSError("disk")

    stand.intake.later = broken
    assert await comment(stand, "add this too") is False


async def test_a_comment_whose_file_gets_no_turn_is_answered_alone_at_once(stand):
    """Too large, or a kind Core cannot read."""
    Behind(stand, comes(10))
    replay = stand.replay()
    stand.intake.pressed = replay.press
    assert await comment(stand, "the new contract") is True
    facts = {"sender_id": str(MEMBER), "chat_id": str(MEMBER), "message_id": "10", "text": "", "media": True,
             "date": SENT * 1000, "update_id": "5010"}  # fmt: skip
    await stand.intake.dispatch(facts | {"message_id": "5", "update_id": "5005"})  # an earlier one's: not its file
    await asyncio.sleep(0)
    assert stand.calls == []
    await stand.intake.dispatch(facts)
    for _ in range(5):
        await asyncio.sleep(0)
    (call,) = stand.calls
    assert "the new contract" in call["message"]


async def test_only_the_awaited_file_ends_the_wait(stand):
    """A sticker, or a first file that gets no turn, in between."""
    Behind(stand, comes(11), comes(12))
    replay = stand.replay()
    stand.intake.pressed = replay.press
    assert await comment(stand, "the new contract") is True
    facts = {"sender_id": str(MEMBER), "chat_id": str(MEMBER), "text": "", "media": True, "date": SENT * 1000}
    for message_id in (10, 11):
        await stand.intake.dispatch(facts | {"message_id": str(message_id), "update_id": str(5000 + message_id)})
        await asyncio.sleep(0)
    assert stand.calls == []
    await stand.photo(message_id=12)
    await stand.files.tick()
    assert ["the new contract" in call["message"] for call in stand.calls] == [True]


# ---- #385: a press of a quick answer while a file of the same person is still being read ----
def pressed(stand, words="Tomorrow", *, update_id=77, message_id=20):
    """The button of a question Klepa asked after the file came: its turn began before, so it is not about the file."""
    key = f"answers:{MEMBER}:{message_id}"
    stand.outbox.enqueue_unbutton(key, MEMBER, message_id, {"inline_keyboard": []})
    stand.conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
        ("b" * 32, f"answer:{words}", MEMBER, key, NOW + 3600),
    )
    press = {"id": "cb", "from": {"id": MEMBER}, "data": "klepa:" + "b" * 32,
             "message": {"message_id": message_id, "chat": {"id": MEMBER}}}  # fmt: skip
    stand.journal.append_batch([{"update_id": update_id, "callback_query": press}], "t")
    stand.queue.enqueue(update_id, MEMBER, message_id, MEMBER, int(NOW))
    stand.conn.execute("UPDATE host_message SET spooled_at = ? WHERE source_update_id = ?", (NOW - 60, update_id))


def reads(stand, monkeypatch, over):
    monkeypatch.setattr(stand.queue, "read_ended", lambda row: over)


@pytest.mark.parametrize("taken", [True, False], ids=["a batch", "only taken"])
async def test_a_press_waits_for_no_file(stand, monkeypatch, taken):
    """As it always did when it could start at once; the tests below are of one that could not."""
    replay = stand.replay()
    one_talk(stand, replay)
    reads(stand, monkeypatch, False)
    await (stand.photo() if taken else stand.take_only())
    pressed(stand)
    assert await replay.press(77) is True
    assert [call["message"] for call in stand.calls] == ["Tomorrow"]


@pytest.mark.parametrize("why", ["the gateway was away", "the chat was held", "Core started since"])
async def test_a_press_that_could_not_start_goes_alone_and_never_into_the_files_turn(stand, monkeypatch, why):
    replay = stand.replay()
    one_talk(stand, replay)
    reads(stand, monkeypatch, False)
    await stand.photo()
    pressed(stand)
    if why == "the chat was held":
        stand.queue.held = lambda chat: chat is not None
        assert await replay.press(77) is False
        stand.queue.held = lambda chat: False
        assert await replay.release(MEMBER) is True
    elif why == "the gateway was away":
        stand.ready = False
        assert await replay.press(77) is False
        stand.ready = True
        await replay.tick()
    else:
        await replay.tick()
    assert [call["message"] for call in stand.calls] == ["Tomorrow"]
    reads(stand, monkeypatch, True)
    await stand.files.tick()
    assert ["Tomorrow" in call["message"] for call in stand.calls] == [True, False]


async def test_a_press_the_gateway_did_not_take_yet_is_left_out_of_the_files_turn(stand):
    """The file's turn starts first: the words of a button do not stand under the file as if said about it."""
    replay = stand.replay()
    one_talk(stand, replay)
    stand.ready = False
    await stand.photo()
    pressed(stand)
    assert await replay.press(77) is False
    stand.ready = True
    await stand.files.tick()
    assert next("Tomorrow" in call["message"] for call in stand.calls) is False
    await replay.tick()
    assert [call["message"] for call in stand.calls[1:]] == ["Tomorrow"]


async def test_after_days_an_old_press_is_told_unanswered_and_does_not_go_with_a_file(stand, core_db, monkeypatch):
    replay = stand.replay()
    one_talk(stand, replay)
    skipped = resume_of(stand, core_db[0])
    reads(stand, monkeypatch, False)
    await stand.photo()
    pressed(stand)
    stand.later(2 * 86_400)
    with transaction(stand.conn):
        assert skipped.at_resume(stand.clock() - 2 * 86_400, stand.clock()) == 1
    missed = stand.conn.execute("SELECT kind FROM host_message WHERE missed_at IS NOT NULL").fetchall()
    assert [row["kind"] for row in missed] == ["text"]
    reads(stand, monkeypatch, True)
    await replay.tick()
    await stand.files.tick()
    assert ["Tomorrow" in call["message"] for call in stand.calls] == [False]


async def test_words_before_a_file_do_not_go_with_the_file_before_them(stand):
    stand.files.is_comment = stand.intake.is_comment
    first = await stand.photo(message_id=8, caption="")
    Behind(stand, comes(10, after=1))
    assert await comment(stand, "the new contract") is True
    await stand.files.tick()
    second = await stand.photo(message_id=10, caption="")
    await stand.files.tick()
    assert [(call["idempotencyKey"], "the new contract" in call["message"]) for call in stand.calls] == [
        (f"replay-{first}", False),
        (f"replay-{second}", True),
    ]


@pytest.mark.parametrize("known", [False, True], ids=["after the question", "with the question"])
async def test_a_question_between_two_files_is_about_the_first(stand, known):
    """The second comes while the first is still read: the answers must not be crossed."""
    stand.files.is_comment = stand.intake.is_comment
    reading = stand.queue.read_ended
    stand.queue.read_ended = lambda row: False
    first = await stand.photo(message_id=8, caption="")
    Behind(stand, *([comes(10, after=2)] if known else []))
    assert await comment(stand, "what is this?") is True
    second = await stand.photo(message_id=10, caption="")
    assert await stand.text("and this?", message_id=11) is True
    stand.queue.read_ended = lambda row: int(row["id"]) == first and reading(row)
    await stand.files.tick()
    (call,) = stand.calls
    assert call["idempotencyKey"] == f"replay-{first}"
    assert "what is this?" in call["message"]
    assert second != first


async def test_a_cancel_word_between_two_files_does_not_stand_with_the_later_one(stand):
    """The first is read already, so there is nothing left to cancel: the word is still about it."""
    stand.files.is_comment = stand.intake.is_comment
    stand.intake.gatekeeper.attachments = SimpleNamespace(
        is_cancel_word=lambda text: text == "Cancel", cancel_word=lambda *args: False
    )
    first = await stand.photo(message_id=8, caption="")
    Behind(stand, comes(10, after=2))
    assert await comment(stand, "Cancel") is True
    second = await stand.photo(message_id=10, caption="")
    await stand.files.tick()
    assert [(call["idempotencyKey"], "Cancel" in call["message"]) for call in stand.calls] == [
        (f"replay-{first}", True),
        (f"replay-{second}", False),
    ]


async def test_a_question_in_the_other_place_does_not_wait_for_a_later_file(stand):
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    one_talk(stand, stand.replay())
    stand.files.is_comment = stand.intake.is_comment
    reading = stand.queue.read_ended
    stand.queue.read_ended = lambda row: False
    first = await stand.photo(message_id=8, caption="", thread_id="77")
    Behind(stand)
    assert await comment(stand, "what is this?") is True  # in "All"
    await stand.photo(message_id=10, caption="")
    stand.queue.read_ended = lambda row: int(row["id"]) == first and reading(row)
    await stand.files.tick()
    assert ["what is this?" in call["message"] for call in stand.calls] == [False, True]  # right behind the first


async def test_forwards_that_come_under_the_last_ones_later_date_take_the_comment(stand):
    Behind(stand, comes(10, after=4), comes(11, after=7))
    assert await comment(stand, "the new contract") is True
    stand.conn.execute("UPDATE host_message SET date = date - 7")  # the photos of this stand have one date
    await stand.photo(message_id=11)
    stand.later(SPOOL_GRACE_SECONDS + 1)
    await stand.replay().tick()
    assert stand.calls == []
    await stand.files.tick()
    assert ["the new contract" in call["message"] for call in stand.calls] == [True]


async def test_a_comment_waits_on_while_openclaw_fetches_a_big_file(stand):
    behind = Behind(stand, comes(10))
    replay = stand.replay()
    stand.intake.running_time = stand.mono
    assert await comment(stand, "the new film") is True
    for _ in range(40):
        stand.later(5)
        await replay.tick()
    assert stand.calls == []
    stand.later(FILE_HOLD_SECONDS)  # no text waits longer for any file
    await replay.tick()
    assert len(stand.calls) == 1
    assert behind.asked < 20


async def test_a_message_core_got_late_is_looked_for_once(stand):
    behind = Behind(stand)
    facts = {"sender_id": str(MEMBER), "chat_id": str(MEMBER), "message_id": "9", "text": "add this too",
             "date": SENT * 1000, "update_id": "5009"}  # fmt: skip
    await stand.replay().take(facts)
    assert (behind.asked, behind.slept) == (1, 0)


async def test_a_topics_own_mark_is_no_reply(stand):
    behind = Behind(stand)
    in_tab = {"message_thread_id": 77, "is_topic_message": True, "reply_to_message": {"message_id": 77}}
    await comment(stand, "add this too", raw=in_tab)
    assert behind.slept > 0


async def test_a_comment_whose_file_never_comes_is_answered_after_a_minute(stand):
    behind = Behind(stand, comes(10))
    replay = stand.replay()
    assert await comment(stand, "the new contract") is True
    behind.later = []  # OpenClaw gave it up
    stand.later(COMING_SECONDS - 1)
    await replay.tick()
    assert stand.calls == []
    stand.ledger.sweep()
    stand.later(2)
    await replay.tick()
    assert ["the new contract" in call["message"] for call in stand.calls] == [True]


async def test_a_comment_goes_on_alone_when_its_file_is_cancelled(stand):
    Behind(stand, comes(10))
    assert await comment(stand, "the new contract") is True
    row_id = await stand.photo(message_id=10)
    stand.conn.execute("UPDATE host_message SET cancelled_at = 1, answered_at = 1 WHERE id = ?", (row_id,))
    stand.later(SPOOL_GRACE_SECONDS + 1)
    await stand.replay().tick()
    assert ["the new contract" in call["message"] for call in stand.calls] == [True]


async def test_a_comment_in_klepas_tab_is_answered_with_its_file_there(stand):
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    one_talk(stand, stand.replay())
    Behind(stand, comes(10, thread=77))
    assert await comment(stand, "the new contract", thread_id="77") is True
    await stand.photo(message_id=10, thread_id="77")
    await stand.files.tick()
    (call,) = stand.calls
    assert "the new contract" in call["message"]
    assert call["threadId"] == "77"


async def test_an_old_text_is_not_drawn_into_a_photos_turn(stand):
    """One of long before that waited for something else, as in a pause."""
    stand.paused = True
    stand.intake.holding = lambda: stand.paused
    assert await stand.text("an old question", message_id=5) is True
    stand.conn.execute("UPDATE host_message SET date = ?", (SENT - JOIN_SECONDS - 1,))
    stand.paused = False
    await stand.photo(message_id=10)
    await stand.files.tick()
    assert ["an old question" in call["message"] for call in stand.calls] == [False]


def resume_of(stand, cfg):
    return Skipped(
        stand.conn, stand.journal, stand.outbox, cfg.locale, stand.events, (time(23), time(8)), ZoneInfo("UTC"),
        stand.turns.agents, lambda row: stand.queue.read_ended(row), lambda: stand.boot, stand.intake.goes_with_files,
    )  # fmt: skip


@pytest.mark.parametrize("read", [False, True], ids=["still read", "read"])
@pytest.mark.parametrize("message_id", [9, 11], ids=["a comment before it", "words after it"])
async def test_words_of_days_ago_go_as_their_file_goes_at_resume(stand, core_db, message_id, read):
    """#323: a file still being read has its turn when it is. Its words are not told unanswered meanwhile, also when a
    restart of Core forgot that they were a comment."""
    replay = stand.replay()
    one_talk(stand, replay)
    stand.files.is_comment = stand.intake.is_comment
    skipped = resume_of(stand, core_db[0])
    reading = stand.queue.read_ended
    stand.queue.read_ended = lambda row: False
    stand.intake.holding = lambda: stand.paused
    stand.paused = True
    if message_id == 9:
        await comment(stand, "what does it say", message_id=9)
        await stand.photo(message_id=10, caption="")
    else:
        await stand.photo(message_id=10, caption="")
        await stand.text("what does it say", message_id=11)
    stand.later(2 * 86_400)
    stand.queue.read_ended = lambda row: read
    with transaction(stand.conn):
        assert skipped.at_resume(stand.clock() - 2 * 86_400, stand.clock()) == (2 if read else 0)
    stand.paused = False
    for _ in range(3):
        await replay.tick()
        await stand.files.tick()
        stand.later(5)
    assert stand.calls == []
    stand.queue.read_ended = reading
    await stand.files.tick()
    assert ["what does it say" in call["message"] for call in stand.calls] == ([] if read else [True])


@pytest.mark.parametrize("why", ["a run in vain", "never held"])
@pytest.mark.parametrize("message_id", [9, 11], ids=["before the file", "after it"])
async def test_a_text_no_files_turn_can_take_is_told_unanswered_at_resume(stand, core_db, message_id, why):
    """OpenClaw had it when things broke: the file still being read does not take it, so its person hears of it."""
    stand.queue.read_ended = lambda row: False
    if message_id == 11:
        await stand.photo(message_id=10, caption="")
    stand.queue.enqueue(5000 + message_id, MEMBER, message_id, MEMBER, SENT)
    row_id = stand.conn.execute("SELECT id FROM host_message WHERE message_id = ?", (message_id,)).fetchone()[0]
    if message_id == 9:
        await stand.photo(message_id=10, caption="")
    if why == "a run in vain":
        stand.conn.execute("UPDATE host_message SET spooled_at = ? WHERE id = ?", (stand.clock(), row_id))
        stand.turns.preregister("run-1", BOOT, row_id)
        stand.turns.ended("run-1")
    now = stand.clock() + 2 * 86_400
    stand.later(2 * 86_400)
    with transaction(stand.conn):
        assert resume_of(stand, core_db[0]).at_resume(now - 2 * 86_400, now) == 1
    lines = stand.conn.execute("SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'skipped:%'").fetchone()[0]
    assert lines == 1


async def test_after_days_without_the_gateway_nothing_old_is_answered_first(stand, core_db):
    """#714: a text and a photo waited while the Mac was off. Each is looked at before a turn of it could start, and
    what came in the last day is answered."""
    replay = stand.replay()
    skipped = resume_of(stand, core_db[0])
    skipped.settled = replay.window_over
    replay.sweep_old = stand.files.sweep_old = skipped.sweep
    await stand.files.tick()  # the first look
    stand.later(5)
    stand.ready = False
    for message_id, words in ((9, "an old question"), (11, "a new question")):
        if message_id == 11:
            await stand.photo(message_id=10, caption="an old photo")
            stand.later(3 * 86_400)
        stand.queue.enqueue(5000 + message_id, MEMBER, message_id, MEMBER, int(stand.clock()))
        message = {"message_id": message_id, "date": int(stand.clock()), "chat": {"id": MEMBER}, "from": {"id": MEMBER},
                   "text": words, "as_sent": True}  # fmt: skip
        stand.journal.append_batch([{"update_id": 5000 + message_id, "message": message}], "t")
        stand.conn.execute(
            "UPDATE host_message SET spooled_at = ? WHERE message_id = ?", (stand.clock() - 60, message_id)
        )
    await stand.files.tick()
    await replay.tick()
    lines = "SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'skipped:%'"
    assert (stand.calls, stand.conn.execute(lines).fetchone()[0]) == ([], 0)  # not while the gateway is away
    stand.ready = True
    for _ in range(3):
        await stand.files.tick()
        await replay.tick()
        stand.later(5)
    assert [call["message"] for call in stand.calls] == ["a new question"]
    assert stand.conn.execute(lines).fetchone()[0] == 1


@pytest.mark.parametrize("pressed", [False, True], ids=["by itself", "after Resume"])
async def test_a_file_read_for_days_has_its_turn_with_its_words_when_it_is(stand, core_db, pressed):
    """Nothing Klepa does by itself takes the turn from it at the moment its reading ends."""
    replay = stand.replay()
    one_talk(stand, replay)
    stand.files.is_comment = stand.intake.is_comment
    skipped = resume_of(stand, core_db[0])
    skipped.settled = replay.window_over
    replay.sweep_old = stand.files.sweep_old = skipped.sweep
    await stand.files.tick()
    stand.later(5)
    reading = stand.queue.read_ended
    stand.queue.read_ended = lambda row: False
    row_id = await stand.photo(message_id=10, caption="")
    await stand.text("what does it say", message_id=11)
    # both were written now, by this stand's clock
    stand.conn.execute("UPDATE host_message SET date = ?", (int(stand.clock()),))
    stand.later(2 * 86_400)
    stand.intake.running_time = lambda: 0.0  # the Mac was off for most of it: the text's hold is not over
    if pressed:
        with transaction(stand.conn):
            assert skipped.at_resume(stand.clock(), stand.clock()) == 0
    for _ in range(3):
        await replay.tick()
        await stand.files.tick()
        stand.later(5)
    assert stand.calls == []
    evidence = stand.conn.execute(
        "SELECT evidence_id FROM host_message_item WHERE host_message_id = ?", (row_id,)
    ).fetchone()[0]
    stand.conn.execute("DELETE FROM job WHERE evidence_id = ?", (evidence,))
    stand.conn.execute(
        "INSERT INTO job(evidence_id, kind, state, created_at, ended_at) VALUES (?, 'image', 'done', ?, ?)",
        (evidence, stand.clock() - 60, stand.clock()),
    )
    stand.queue.read_ended = reading
    await replay.tick()
    await stand.files.tick()
    assert ["what does it say" in call["message"] for call in stand.calls] == [True]
    assert stand.lost_notes() == []


async def test_a_comment_of_today_is_still_one_after_a_restart_and_a_resume(stand, core_db):
    """Core forgot over the restart that it was held for its photo: it is not answered alone before that is read."""
    replay = stand.replay()
    one_talk(stand, replay)
    stand.files.is_comment = stand.intake.is_comment
    reading = stand.queue.read_ended
    stand.queue.read_ended = lambda row: False
    stand.paused = True
    stand.intake.holding = lambda: stand.paused
    await comment(stand, "the new contract")
    await stand.photo(message_id=10, caption="")
    stand.intake._comments.clear()
    stand.conn.execute("UPDATE host_message SET date = ?", (int(stand.clock()),))
    with transaction(stand.conn):
        assert resume_of(stand, core_db[0]).at_resume(stand.clock() - 60, stand.clock()) == 0
    stand.paused = False
    stand.later(SPOOL_GRACE_SECONDS + 1)
    await replay.tick()
    assert stand.calls == []
    stand.queue.read_ended = reading
    await stand.files.tick()
    assert ["the new contract" in call["message"] for call in stand.calls] == [True]


async def test_a_question_in_the_other_place_is_not_skipped_while_its_file_starts(stand, core_db):
    """Both of days ago, the photo read only now: the replay looks while the gateway takes the photo's turn."""
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    replay = stand.replay()
    one_talk(stand, replay)
    skipped = resume_of(stand, core_db[0])
    skipped._read_lately = lambda row, now: True
    await stand.files.tick()
    skipped.sweep(stand.clock())
    replay.sweep_old = stand.files.sweep_old = skipped.sweep
    stand.later(5)
    reading = stand.queue.read_ended
    stand.queue.read_ended = lambda row: False
    await stand.photo(message_id=10, caption="", thread_id="77")
    await stand.text("what is the number?", message_id=11)
    stand.conn.execute("UPDATE host_message SET date = ?", (int(stand.clock()),))
    stand.intake.running_time = lambda: 0.0
    stand.later(2 * 86_400)
    stand.queue.read_ended = reading
    accepts, looked = stand.rpc, []

    async def slow(params):
        if not looked:
            looked.append(True)
            await replay.tick()
        return await accepts(params)

    stand.files.rpc = slow
    await stand.files.tick()
    assert ["what is the number?" in call["message"] for call in stand.calls] == [False, True]
