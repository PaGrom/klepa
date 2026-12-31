"""Channel mode (v3 phase 1b-2b): a person's message that no run can answer any more is answered by Core's replay.

A message Core did not take while it was down comes back from the plugin's spool; a row whose run was blocked, whose
reply was never sent, or whose run died with the gateway is replayed once through the gateway's agent RPC.
"""

import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER, OWNER, Clock, host_peers, topic_table
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.gatekeeper.receipts import ReceiptBatcher
from klepa_core.gatekeeper.service import Gatekeeper
from klepa_core.host.intake import ChannelIntake
from klepa_core.host.ledger import MISS_MOST_SECONDS, Ledger
from klepa_core.host.queue import FORWARDED_MARK, UNSURE_MARK, HostQueue
from klepa_core.host.replay import (
    BEHIND_SECONDS,
    ENDED_GRACE_SECONDS,
    HELD_SECONDS,
    HOLD_AFTER_SECONDS,
    PRUNE_SECONDS,
    REPLAY_TRIES,
    RESUME_WINDOW_SECONDS,
    RETRY_SECONDS,
    SPOOL_GRACE_SECONDS,
    TEMPORARY_KEEP_SECONDS,
    TEMPORARY_SECONDS,
    Replay,
)
from klepa_core.host.replies import CLOSING, OPENING, ReplyChain
from klepa_core.host.turns import TurnRegistry
from klepa_core.telegram.client import NotSent
from klepa_core.topics import Topics, tab_of

NOW = 1_800_000_000.0
SESSION = f"agent:main:telegram:direct:{MEMBER}"
BOOT = "boot-current-1"


class Stand:
    def __init__(self, core_db, spool):
        cfg, self.conn, self.journal = core_db
        self.clock, self.mono = Clock(NOW), Clock(5_000.0)
        self.events = EventLog(self.conn)
        self.queue = HostQueue(self.conn, self.journal, cfg.members_by_telegram_id(), host_peers(), clock=self.clock)
        outbox = Outbox(self.conn, None, self.events)
        batcher = ReceiptBatcher(self.journal, 0.0, host=self.queue)
        gatekeeper = Gatekeeper(cfg, None, self.journal, None, outbox, batcher, self.events, host=self.queue)
        self.intake = ChannelIntake(gatekeeper, self.journal, self.queue, clock=self.clock)
        self.turns = TurnRegistry(self.conn, self.queue, clock=self.clock)
        self.calls: list[dict] = []
        self.fail = False
        self.ready = True
        self.boot = BOOT
        self.spool = spool
        self.replay = Replay(
            self.conn,
            self.intake,
            self.turns,
            self.journal,
            self.rpc,
            self.events,
            lambda: self.ready,
            lambda: self.boot,
            spool_dir=spool,
            clock=self.clock,
            mono=self.mono,
        )

    async def rpc(self, params):
        if self.fail:
            raise RuntimeError("gateway call failed")
        self.calls.append(params)
        return {"status": "accepted"}

    def later(self, seconds):
        self.clock.advance(seconds)
        self.mono.advance(seconds)

    def row(self, message_id=10):
        return self.conn.execute("SELECT * FROM host_message WHERE message_id = ?", (message_id,)).fetchone()

    async def message(self, text="hello", message_id=10, thread_id=None):
        """A member's message as OpenClaw dispatched it, its row handed over to a turn."""
        await self.intake.dispatch(facts(text, message_id=message_id, thread_id=thread_id))
        return int(self.row(message_id)["id"])

    def run(self, run_id, row_id, boot=BOOT, ended=False):
        self.conn.execute(
            "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, "
            "registered_at, expires_at, ended_at, succeeded) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, boot, MEMBER, MEMBER, self.clock(), row_id, self.clock(), self.clock() + 600,
             self.clock() if ended else None, 0 if ended else None),
        )  # fmt: skip


def facts(text="hello", *, message_id=10, thread_id=None):
    return {
        "sender_id": str(MEMBER),
        "chat_id": str(MEMBER),
        "message_id": str(message_id),
        "session_key": SESSION,
        "text": text,
        "date": int(NOW * 1000),
        "update_id": str(5000 + message_id),
        "thread_id": thread_id,
    }


@pytest.fixture
def stand(core_db, tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    return Stand(core_db, spool)


async def test_a_waits_file_is_no_spooled_message(stand):
    """#635: the plugin's own file in the same folder."""
    for name in ("waits.state", ".waits.0a1b2c.tmp"):
        (stand.spool / name).write_text("{}")
        os.utime(stand.spool / name, (1, 1))
    assert await stand.replay.drain() == 0
    assert sorted(path.name for path in stand.spool.iterdir()) == [".waits.0a1b2c.tmp", "waits.state"]


async def test_a_spooled_secret_is_taken_and_never_replayed(stand):
    """#635: what the linking claims leaves no row, and its entry goes."""
    seen = []

    async def claim(facts):
        seen.append(facts["text"])
        return True

    stand.intake.claim = claim
    (stand.spool / f"{MEMBER}-10.json").write_text(json.dumps(facts("abcd")))
    assert await stand.replay.drain() == 1
    assert (seen, list(stand.spool.iterdir()), stand.row()) == (["abcd"], [], None)


async def test_a_spooled_message_becomes_one_row_and_one_replay_however_often_it_comes(stand):
    assert await stand.replay.take(facts("hello")) is True
    assert await stand.replay.take(facts("hello")) is True  # the plugin's push and Core's own reading
    (stand.spool / f"{MEMBER}-10.json").write_text(json.dumps(facts("hello")))
    assert await stand.replay.drain() == 1
    assert list(stand.spool.iterdir()) == []
    assert stand.conn.execute("SELECT COUNT(*) FROM host_message").fetchone()[0] == 1
    await stand.replay.tick()
    assert stand.calls == []  # a run of it may still be on its way
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    await stand.replay.tick()
    row_id = int(stand.row()["id"])
    assert stand.calls == [
        {
            "message": f"{UNSURE_MARK}\nhello",
            "sessionKey": SESSION,
            "deliver": True,
            "channel": "telegram",  # the gateway knows no chat of a session it forgot
            "to": str(MEMBER),
            "idempotencyKey": f"replay-{row_id}",
        }
    ]
    run = stand.conn.execute("SELECT * FROM host_run WHERE run_id = ?", (f"replay-{row_id}",)).fetchone()
    assert (run["host_message_id"], run["boot_id"], run["sender_id"]) == (row_id, BOOT, MEMBER)
    assert stand.row()["replayed_at"] is not None
    assert "message_replayed" in stand.events.kinds()


async def test_a_spooled_message_a_run_already_claimed_is_left_to_that_run(stand):
    row_id = await stand.message()
    stand.run("run-1", row_id)
    await stand.replay.take(facts("hello"))
    assert stand.row()["spooled_at"] is None
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    assert stand.calls == []


async def test_a_spool_entry_that_is_not_a_message_is_put_aside(stand):
    (stand.spool / f"{MEMBER}-11.json").write_text("{not json")
    (stand.spool / ".partial.tmp").write_text("{}")
    assert await stand.replay.drain() == 0
    assert sorted(path.name for path in stand.spool.iterdir()) == [
        ".partial.tmp",
        f"{MEMBER}-11.held",
    ]  # .partial: still being written


def written(path, text, age):
    path.write_text(text)
    os.utime(path, (NOW - age, NOW - age))


async def test_a_message_whose_writing_was_cut_before_its_rename_is_taken(stand):
    """#311: the plugin writes an entry under a temporary name first. One left there whole, by a gateway that died, is
    a person's message nobody else keeps; one cut short is no message, and its text does not stay."""
    stem = f".{MEMBER}-"
    written(stand.spool / f"{stem}10.aaaaaaaaaaaa.tmp", json.dumps(facts("kept")), TEMPORARY_SECONDS + 1)
    written(stand.spool / f"{stem}11.bbbbbbbbbbbb.tmp", '{"text": "cut sh', TEMPORARY_SECONDS + 1)
    written(stand.spool / f"{stem}12.cccccccccccc.tmp", json.dumps(facts("now", message_id=12)), 1)  # being written
    assert await stand.replay.drain() == 1
    assert [path.name for path in stand.spool.iterdir()] == [f"{stem}12.cccccccccccc.tmp"]
    assert stand.row(10) is not None
    assert stand.row(12) is None


async def test_a_temporary_copy_never_replaces_the_entry_itself(stand):
    written(stand.spool / f".{MEMBER}-10.aaaaaaaaaaaa.tmp", json.dumps(facts("older")), TEMPORARY_SECONDS + 1)
    written(stand.spool / f"{MEMBER}-10.json", json.dumps(facts("newer")), 5)
    assert await stand.replay.drain() == 1
    assert list(stand.spool.iterdir()) == []
    assert stand.journal.get(5010)["message"]["text"] == "newer"


async def test_a_temporary_copy_of_another_day_is_no_message_to_answer_now(stand):
    written(stand.spool / f".{MEMBER}-10.aaaaaaaaaaaa.tmp", json.dumps(facts("old")), TEMPORARY_KEEP_SECONDS + 1)
    assert await stand.replay.drain() == 0
    assert list(stand.spool.iterdir()) == []
    assert "spool_copy_removed" in stand.events.kinds()


async def test_a_copy_that_cannot_be_read_now_is_looked_at_again(stand, monkeypatch):
    path = stand.spool / f".{MEMBER}-10.aaaaaaaaaaaa.tmp"
    written(path, json.dumps(facts("kept")), TEMPORARY_SECONDS + 1)

    def busy(self, encoding=None):
        raise OSError(24, "Too many open files")

    with monkeypatch.context() as failing:
        failing.setattr(type(path), "read_text", busy)
        assert await stand.replay.drain() == 0
    assert path.exists()
    assert await stand.replay.drain() == 1


async def test_an_old_entry_put_aside_is_kept_its_month_from_then(stand):
    written(stand.spool / f"{MEMBER}-10.json", "{not json", HELD_SECONDS + 1)
    await stand.replay.drain()
    await stand.replay.drain()
    assert [path.name for path in stand.spool.iterdir()] == [f"{MEMBER}-10.held"]


async def test_an_entry_put_aside_goes_after_a_month(stand):
    """#447: it holds a person's words, kept only for a look."""
    written(stand.spool / f"{MEMBER}-10.held", "{}", HELD_SECONDS + 1)
    written(stand.spool / f"{MEMBER}-11.held", "{}", HELD_SECONDS - 60)
    await stand.replay.drain()
    assert [path.name for path in stand.spool.iterdir()] == [f"{MEMBER}-11.held"]
    assert "spool_held_removed" in stand.events.kinds()


async def test_a_row_whose_run_was_blocked_is_replayed_once_the_gateway_runs(stand):
    row_id = await stand.message()
    stand.run("run-1", row_id, ended=True)  # the hold blocked it
    stand.ready = False
    stand.later(60)
    await stand.replay.tick()
    assert stand.calls == []
    stand.ready = True
    await stand.replay.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}"]


async def test_a_row_with_no_run_that_was_never_spooled_is_not_replayed(stand):
    await stand.message()  # OpenClaw may hold it behind a long turn of the same person
    stand.later(300)
    await stand.replay.tick()
    assert stand.calls == []


async def test_a_dead_runs_row_waits_for_openclaws_own_resume(stand):
    assert RESUME_WINDOW_SECONDS == 120.0  # most live tests set less
    row_id = await stand.message()
    stand.run("run-old", row_id, boot="boot-dead-0")
    await stand.replay.tick()  # the gateway is ready from now
    stand.later(RESUME_WINDOW_SECONDS - 1)
    await stand.replay.tick()
    assert stand.calls == []
    stand.later(1)
    await stand.replay.tick()
    assert len(stand.calls) == 1


async def test_a_new_gateway_boot_starts_the_resume_window_again(stand):
    row_id = await stand.message()
    stand.run("run-old", row_id, boot="boot-dead-0")
    await stand.replay.tick()
    stand.later(RESUME_WINDOW_SECONDS - 10)
    stand.boot = "boot-newer-2"  # the gateway died again
    await stand.replay.tick()
    stand.later(20)
    await stand.replay.tick()
    assert stand.calls == []


async def test_a_live_run_keeps_its_row_from_the_replay(stand):
    row_id = await stand.message()
    stand.run("run-1", row_id, ended=True)
    stand.run("run-2", row_id)
    stand.later(30)
    await stand.replay.tick()
    assert stand.calls == []


@pytest.mark.parametrize("away", ["the gateway", "the Mac"])
async def test_a_message_is_answered_however_long_the_gateway_was_away(stand, away):
    """The ledger counts only the gateway's running time, so nobody was told: the message is still owed its answer."""
    row_id = await stand.message()
    stand.run("run-1", row_id, ended=True)
    if away == "the gateway":
        stand.ready = False
        await stand.replay.tick()
    stand.later(8 * 3600)
    stand.ready = True
    await stand.replay.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}"]


@pytest.mark.parametrize("why", ["told lost", "a day old", "a run of it ended well"])
async def test_what_is_no_longer_owed_is_not_replayed(stand, why):
    row_id = await stand.message()
    stand.run("run-1", row_id, ended=True)
    if why == "told lost":
        stand.conn.execute("UPDATE host_message SET missed_at = ? WHERE id = ?", (stand.clock(), row_id))
    elif why == "a run of it ended well":
        stand.conn.execute("UPDATE host_run SET succeeded = 1")
    stand.later(24 * 3600 + 1 if why == "a day old" else 60)
    await stand.replay.tick()
    assert stand.calls == []


async def test_a_replay_in_a_topic_runs_on_the_topics_session(stand):
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))  # a topic Klepa made (#330: no other thread is one)
    row_id = await stand.message(thread_id="77")
    stand.run("run-1", row_id, ended=True)
    stand.later(10)
    await stand.replay.tick()
    assert stand.calls[0]["sessionKey"] == f"{SESSION}:thread:{MEMBER}:77"
    assert (stand.calls[0]["to"], stand.calls[0]["threadId"]) == (str(MEMBER), "77")


async def test_a_replay_whose_call_failed_is_asked_for_again_under_the_same_key(stand):
    """#309: one blip of the gateway lost the message. The gateway runs a key once, so a call it took though the answer
    never came gives no second answer."""
    row_id = await stand.message()
    stand.run("run-1", row_id, ended=True)
    stand.later(10)
    stand.fail = True
    await stand.replay.tick()
    logged = stand.conn.execute("SELECT data FROM event_log WHERE kind = 'replay_failed'").fetchone()
    assert "hello" not in (logged[0] or "")
    stand.fail = False
    stand.later(RETRY_SECONDS[0] - 1)
    await stand.replay.tick()
    assert stand.calls == []
    stand.later(1)
    await stand.replay.tick()
    await stand.replay.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}"]


async def test_a_run_that_comes_though_its_call_failed_is_admitted_and_the_one_replay(stand):
    row_id = await stand.message()
    stand.run("run-1", row_id, ended=True)
    stand.later(10)
    stand.fail = True
    await stand.replay.tick()
    stand.fail = False
    run_id = f"replay-{row_id}"
    stand.turns.prompt_built(run_id, BOOT, MEMBER, MEMBER)  # the gateway took it
    assert stand.turns.start(run_id, BOOT, MEMBER, MEMBER, SESSION).registered
    stand.later(RETRY_SECONDS[0])
    await stand.replay.tick()
    assert stand.calls == []


async def test_a_replay_core_was_stopped_in_is_asked_for_again_and_its_run_stays_known(stand):
    """The gateway may have taken the call and queued the run: refused as unknown, that costs the person an answer."""
    row_id = await stand.message()
    stand.run("run-1", row_id, ended=True)
    stand.later(10)

    async def stopped(params):
        raise asyncio.CancelledError

    stand.replay.rpc = stopped
    with pytest.raises(asyncio.CancelledError):
        await stand.replay.tick()
    again = Replay(stand.conn, stand.intake, stand.turns, stand.journal, stand.rpc, stand.events, lambda: True,
                   lambda: BOOT, clock=stand.clock, mono=stand.mono)  # fmt: skip
    assert stand.turns.replay_person(f"replay-{row_id}", None) == (MEMBER, MEMBER)
    await again.tick()
    assert stand.calls == []
    stand.later(RETRY_SECONDS[0])
    await again.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}"]


async def test_a_replay_is_not_asked_for_again_beside_openclaws_own_resume(stand):
    """The gateway died during the call, and the new one resumed the cut turn: that run has the message."""
    row_id = await stand.message()
    stand.run("run-1", row_id, ended=True)
    stand.later(10)
    stand.fail = True
    await stand.replay.tick()
    stand.fail = False
    stand.boot = "boot-newer-2"
    stand.run("resumed", row_id, boot=stand.boot)
    stand.later(RETRY_SECONDS[0])
    await stand.replay.tick()
    assert stand.calls == []
    stand.turns.ended("resumed")  # its reply never left
    await stand.replay.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}"]


async def test_a_later_message_waits_for_the_one_before_it_to_be_asked_for_again(stand):
    for message_id in (10, 11):
        stand.run(f"run-{message_id}", await stand.message(message_id=message_id), ended=True)
    stand.later(10)
    stand.fail = True
    await stand.replay.tick()
    stand.fail = False
    stand.later(10)
    await stand.replay.tick()
    assert stand.calls == []
    stand.later(RETRY_SECONDS[0])
    await stand.replay.tick()
    await stand.replay.tick()
    first, second = (int(stand.row(message_id)["id"]) for message_id in (10, 11))
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{first}", f"replay-{second}"]


# ---- the ledger and a replay together: nobody waits without end, or hears "lost" of an answer on its way ----
def ledger_of(stand, cfg):
    return Ledger(
        stand.conn, stand.journal, Outbox(stand.conn, None, stand.events), cfg.locale, stand.events,
        lambda: stand.ready, clock=stand.clock, mono=stand.mono, boot=lambda: stand.boot,
        waits=stand.intake.waits_for_files, owes=stand.replay.owes,
        quiet=cfg.quiet_hours, zone=ZoneInfo("Europe/Berlin"),
    )  # fmt: skip


@pytest.mark.parametrize("call_seconds", [0, 2, 5, 30, 45])
async def test_a_gateway_that_takes_no_replay_costs_the_person_ten_minutes_not_the_day(stand, core_db, call_seconds):
    row_id = await stand.message()
    stand.run("run-1", row_id, ended=True)
    ledger = ledger_of(stand, core_db[0])
    calls = []

    async def refused(params):
        calls.append(params)
        for _ in range(call_seconds):  # the ledger's loop goes on meanwhile
            stand.later(1)
            if stand.mono() % 30 == 0:
                ledger.sweep()
        raise RuntimeError("no gateway")

    stand.replay.rpc = refused
    for _ in range(3600 // 5):
        await stand.replay.tick()
        ledger.sweep()
        if stand.row()["missed_at"] is not None:
            break
        stand.later(5)
    waited = stand.row()["missed_at"] - NOW
    assert 600 <= waited <= 700
    assert len(calls) == REPLAY_TRIES


# ---- the gateway dies under a turn Core runs itself (0.3.77's gate, 2026-12-22) ----
def came(stand, run_id):
    """The gateway took the call, and its run reached the prompt."""
    stand.conn.execute("UPDATE host_run SET prompt_built_at = ? WHERE run_id = ?", (stand.clock(), run_id))


async def replayed(stand):
    await stand.replay.take(facts("hello"))
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    return int(stand.row()["id"])


@pytest.mark.parametrize("prompted", [True, False], ids=["while the model thinks", "before its prompt"])
async def test_a_replay_that_died_with_its_gateway_is_run_once_more(stand, core_db, prompted):
    row_id = await replayed(stand)
    if prompted:
        came(stand, f"replay-{row_id}")
    ledger = ledger_of(stand, core_db[0])
    stand.boot = "boot-newer-1"
    await stand.replay.tick()
    stand.later(RESUME_WINDOW_SECONDS - 1)
    await stand.replay.tick()
    assert len(stand.calls) == 1  # OpenClaw may still deliver what the dead gateway left
    stand.later(1)
    for _ in range(3):
        await stand.replay.tick()
        ledger.sweep()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}", f"replay-{row_id}-again"]
    assert stand.calls[1]["message"] == stand.calls[0]["message"]
    assert stand.turns.replay_person(f"replay-{row_id}-again", None) == (MEMBER, MEMBER)
    assert stand.row()["missed_at"] is None


async def test_a_second_replay_knows_no_more_of_a_forward_than_the_first(stand):
    """A message that came while Core was away: whether it was forwarded is not known. The first replay reached the
    model, which tells nothing of it, and the person's own words were then given as certainly forwarded."""
    row_id = await replayed(stand)
    came(stand, f"replay-{row_id}")
    stand.conn.execute("UPDATE host_run SET reached_model_at = ?", (stand.clock(),))
    stand.boot = "boot-newer-1"
    await stand.replay.tick()
    stand.later(RESUME_WINDOW_SECONDS)
    await stand.replay.tick()
    first, second = (call["message"] for call in stand.calls)
    assert UNSURE_MARK in first
    assert second == first


async def test_a_turn_core_started_at_once_is_run_once_more_too(stand):
    """A quick answer, a message in a tab not bound yet, a question held behind a file: all start by `press`."""
    row_id = await stand.message()
    assert await stand.replay.press(5010) is True
    came(stand, f"replay-{row_id}")
    stand.boot = "boot-newer-1"
    await stand.replay.tick()
    assert await stand.replay.press(5010) is True  # handed over again: not before the wait is over
    assert len(stand.calls) == 1
    stand.later(RESUME_WINDOW_SECONDS)
    await stand.replay.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}", f"replay-{row_id}-again"]


async def test_a_replay_answered_after_its_gateway_died_is_not_run_again(stand):
    row_id = await replayed(stand)
    came(stand, f"replay-{row_id}")
    stand.boot = "boot-newer-1"
    await stand.replay.tick()
    stand.turns.close(f"replay-{row_id}")  # what the dead gateway had left went out
    stand.later(RESUME_WINDOW_SECONDS + 1)
    await stand.replay.tick()
    assert len(stand.calls) == 1


async def test_a_person_whose_second_replay_died_too_is_told_soon(stand, core_db):
    """A message that takes the gateway down with it is not run for ever, and its person does not wait ten minutes."""
    row_id = await replayed(stand)
    came(stand, f"replay-{row_id}")
    ledger = ledger_of(stand, core_db[0])
    ledger.gone = stand.replay.gone
    for boot, run_id in (("boot-newer-1", f"replay-{row_id}-again"), ("boot-newer-2", None)):
        stand.boot = boot
        await stand.replay.tick()
        ledger.sweep()
        assert stand.row()["missed_at"] is None
        stand.later(RESUME_WINDOW_SECONDS)
        await stand.replay.tick()
        if run_id is not None:
            came(stand, run_id)
    assert len(stand.calls) == 2
    assert ledger.sweep() == 1


@pytest.mark.parametrize("kind", ["text", "attachment"])
async def test_a_gateway_that_keeps_crashing_puts_lost_off_for_twenty_minutes_of_running(stand, core_db, kind):
    """#762: each gateway began the two minutes OpenClaw gets anew, and none lived that long: nobody was told for a day,
    and then in silence. The ledger's own ten minutes began anew as well."""
    row_id = await stand.message()
    stand.conn.execute("UPDATE host_message SET kind = ? WHERE id = ?", (kind, row_id))
    stand.run("run-1", row_id)
    ledger = ledger_of(stand, core_db[0])
    ledger.gone, ledger.ran = stand.replay.gone, stand.replay.running_time
    ran = told = 0
    for crash in range(40):
        stand.boot, stand.ready = f"boot-newer-{crash}", True
        for _ in range(3):
            await stand.replay.tick()
            told += ledger.sweep()
            if told:
                break
            stand.later(30)
            ran += 30
        if told:
            break
        stand.ready = False
        await stand.replay.tick()
        ledger.sweep()
        stand.later(30)
    assert told == 1
    assert MISS_MOST_SECONDS <= ran <= MISS_MOST_SECONDS + 120
    assert stand.calls == []


@pytest.mark.parametrize("waited", ["behind the chat's turns", "in a turn of its own"])
async def test_the_time_a_message_waited_its_turn_is_none_of_the_twenty_minutes(stand, core_db, waited):
    """Review of #844: one restart after a long wait told the person "lost" at once, and began their talk anew."""
    ledger = ledger_of(stand, core_db[0])
    ledger.gone, ledger.ran = stand.replay.gone, stand.replay.running_time
    first = await stand.message("first", message_id=9) if waited.startswith("behind") else None
    row_id = await stand.message()
    stand.run("run-1", first or row_id)
    for _ in range(45):  # each lease is ten minutes: the turn goes on
        stand.conn.execute("UPDATE host_run SET expires_at = ?", (stand.clock() + 600,))
        await stand.replay.tick()
        assert ledger.sweep() == 0
        stand.later(30)
    if first is not None:
        stand.conn.execute("UPDATE host_run SET ended_at = ?, succeeded = 1", (stand.clock(),))
        stand.conn.execute("UPDATE host_message SET answered_at = ? WHERE id = ?", (stand.clock(), first))
        stand.run("run-2", row_id)
        stand.later(30)
    stand.boot = "boot-newer-1"
    for _ in range(int(RESUME_WINDOW_SECONDS // 30) + 1):
        assert ledger.sweep() == 0
        await stand.replay.tick()
        stand.later(30)
    assert len(stand.calls) == 1


async def test_a_gateway_that_stays_up_after_its_crashes_still_answers(stand, core_db):
    """The twenty minutes are over, and the present gateway has had its two: its replay is due, and none hears lost."""
    row_id = await stand.message()
    stand.run("run-1", row_id)
    ledger = ledger_of(stand, core_db[0])
    ledger.ran = lambda: stand.mono()
    ledger.sweep()
    stand.later(MISS_MOST_SECONDS)
    stand.boot = "boot-newer-1"
    stand.replay.due()
    stand.later(RESUME_WINDOW_SECONDS)
    assert ledger.sweep() == 0
    await stand.replay.tick()
    assert len(stand.calls) == 1


@pytest.mark.parametrize("last", ["", "-again"], ids=["its own run", "its second replay"])
async def test_nobody_hears_lost_before_the_new_gateway_had_its_time(stand, core_db, last):
    """The ledger's ten minutes are over, and the gateway is back before it looked: first its channel is not open yet,
    then OpenClaw may still send what the dead one left."""
    row_id = await stand.message()
    ledger = ledger_of(stand, core_db[0])
    ledger.gone = stand.replay.gone
    ledger.sweep()
    stand.later(700)
    if last:
        stand.conn.execute("UPDATE host_message SET replayed_at = ? WHERE id = ?", (stand.clock() - 650, row_id))
        stand.run(f"replay-{row_id}", row_id, boot="boot-older-1")
    stand.run(f"replay-{row_id}{last}" if last else "run-1", row_id)
    stand.boot, stand.ready = "boot-newer-1", False
    ledger.running = lambda: True
    for _ in range(6):
        await stand.replay.tick()
        assert ledger.sweep() == 0
        stand.later(5)
    stand.ready = True
    for _ in range(int(RESUME_WINDOW_SECONDS / 5)):
        await stand.replay.tick()
        assert ledger.sweep() == 0
        stand.later(5)
    await stand.replay.tick()
    assert ledger.sweep() == (1 if last else 0)
    assert len(stand.calls) == (0 if last else 1)


async def test_a_live_run_keeps_a_row_from_lost_even_when_its_second_replay_died(stand, core_db):
    row_id = await stand.message()
    ledger = ledger_of(stand, core_db[0])
    ledger.gone = stand.replay.gone
    stand.run(f"replay-{row_id}-again", row_id, boot="boot-older-1")
    stand.conn.execute("UPDATE host_message SET replayed_at = ? WHERE id = ?", (stand.clock(), row_id))
    await stand.replay.tick()
    stand.later(RESUME_WINDOW_SECONDS)
    stand.run("run-2", row_id)
    assert ledger.sweep() == 0


async def test_a_second_replay_whose_call_failed_is_asked_for_again_under_its_own_key(stand):
    row_id = await replayed(stand)
    came(stand, f"replay-{row_id}")
    stand.boot = "boot-newer-1"
    await stand.replay.tick()
    stand.later(RESUME_WINDOW_SECONDS)
    stand.fail = True
    await stand.replay.tick()
    stand.fail = False
    stand.later(RETRY_SECONDS[0])
    await stand.replay.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row_id}", f"replay-{row_id}-again"]


async def test_a_second_replay_core_was_stopped_in_is_asked_for_again_under_its_own_key(stand):
    row_id = await replayed(stand)
    came(stand, f"replay-{row_id}")
    stand.boot = "boot-newer-1"
    await stand.replay.tick()
    stand.later(RESUME_WINDOW_SECONDS)
    await stand.replay.tick()
    again = Replay(stand.conn, stand.intake, stand.turns, stand.journal, stand.rpc, stand.events, lambda: True,
                   lambda: stand.boot, clock=stand.clock, mono=stand.mono)  # fmt: skip
    stand.later(RETRY_SECONDS[0])
    await again.tick()
    assert [call["idempotencyKey"] for call in stand.calls][1:] == [f"replay-{row_id}-again"] * 2


async def test_nobody_hears_lost_while_their_replay_is_asked_for(stand, core_db):
    """The message waited ten minutes behind a long turn; the gateway takes its replay, and Core's call times out."""
    row_id = await stand.message()
    stand.run("run-1", row_id)
    ledger = ledger_of(stand, core_db[0])
    ledger.sweep()
    stand.later(599)
    stand.turns.ended("run-1")
    stand.later(6)
    assert ledger.sweep() == 0  # its replay is due
    stand.fail = True
    await stand.replay.tick()
    assert ledger.sweep() == 0
    stand.later(RETRY_SECONDS[0])
    assert ledger.sweep() == 0


async def test_a_text_behind_its_chats_long_turn_is_not_told_lost(stand, core_db):
    await stand.replay.take(facts("later", message_id=11))
    stand.run("run-long", await stand.message(message_id=10))
    ledger = ledger_of(stand, core_db[0])
    ledger.sweep()
    stand.later(300)
    stand.conn.execute("UPDATE host_run SET expires_at = ?", (stand.clock() + 600,))  # still at work
    stand.later(301)
    assert ledger.sweep() == 0
    stand.turns.replied("run-long", True)
    stand.turns.close("run-long")
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{int(stand.row(11)['id'])}"]


@pytest.mark.parametrize("away", [300, 3600])
async def test_a_run_that_may_have_answered_while_core_was_away_is_not_run_again(stand, away):
    """The plugin repeats what Core must hear for ten minutes: past them Core cannot know what the person was told."""
    row_id = await stand.message()
    stand.run("run-old", row_id, boot="boot-dead-0")
    stand.later(away)
    again = Replay(stand.conn, stand.intake, stand.turns, stand.journal, stand.rpc, stand.events, lambda: True,
                   lambda: BOOT, clock=stand.clock, mono=stand.mono)  # fmt: skip
    await again.tick()
    stand.later(RESUME_WINDOW_SECONDS)
    await again.tick()
    assert len(stand.calls) == (1 if away == 300 else 0)


async def test_a_message_brought_back_late_says_when_it_was_written(stand):
    """Its "tomorrow" counts from then; the gateway dates the turn by its own start."""
    row_id = await stand.message("remind me tomorrow at 9")
    stand.run("run-1", row_id, ended=True)
    stand.replay.zone = ZoneInfo("Europe/Belgrade")
    stand.later(9 * 3600)
    await stand.replay.tick()
    written = datetime.fromtimestamp(NOW, ZoneInfo("Europe/Belgrade")).strftime("%Y-%m-%d %H:%M")
    now = datetime.fromtimestamp(stand.clock(), ZoneInfo("Europe/Belgrade")).strftime("%Y-%m-%d %H:%M")
    assert stand.calls[0]["message"].startswith(f"[written {written}, received only now, {now}: ")
    assert "remind me tomorrow at 9" in stand.calls[0]["message"]


async def test_a_core_that_runs_for_weeks_prunes_what_old_runs_wrote(stand):
    """#299: a write's answer may name what a person keeps."""
    old = stand.clock()
    stand.conn.execute(
        "INSERT INTO host_tool_effect(host_message_id, tool, arguments_sha256, result, run_id, done_at) "
        "VALUES (?, 'plan', 'x', '{}', 'r', ?)",
        (await stand.message(), old),
    )
    stand.later(PRUNE_SECONDS)
    await stand.replay.tick()
    assert stand.conn.execute("SELECT COUNT(*) FROM host_tool_effect").fetchone()[0] == 1
    stand.later(8 * 86_400)
    await stand.replay.tick()
    assert stand.conn.execute("SELECT COUNT(*) FROM host_tool_effect").fetchone()[0] == 0


async def test_a_replayed_message_no_run_saw_is_never_taken_for_the_persons_own_words(stand):
    await stand.replay.take(facts("forwarded words, perhaps"))
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    assert stand.row()["forwarded"] == 1  # its run never reached the model, which would have said


async def test_a_replayed_message_whose_reply_was_lost_keeps_what_its_run_saw(stand):
    row_id = await stand.message()
    stand.run("run-1", row_id, ended=True)
    stand.conn.execute(  # its reply reached Core, and with it the run's forwarded mark
        "UPDATE host_run SET send_failed_at = ?, reached_model_at = ? WHERE run_id = 'run-1'",
        (stand.clock(), stand.clock()),
    )
    stand.later(10)
    await stand.replay.tick()
    assert stand.row()["forwarded"] == 0


async def test_the_spool_is_taken_in_the_order_the_messages_came(stand):
    for message_id in (10, 9):
        (stand.spool / f"{MEMBER}-{message_id}.json").write_text(
            json.dumps(facts(f"m{message_id}", message_id=message_id))
        )
    await stand.replay.drain()
    order = [row[0] for row in stand.conn.execute("SELECT message_id FROM host_message ORDER BY id")]
    assert order == [9, 10]


# ---- the Fable review of #305 (#313) ----


async def test_a_message_whose_run_died_before_core_heard_from_it_is_never_taken_for_own_words(stand):
    row_id = await stand.message("forwarded words, perhaps")
    stand.run("run-1", row_id, boot="boot-dead-0")  # killed with the gateway: no reply, no end, no tool call
    await stand.replay.tick()  # the new gateway is ready: OpenClaw's own resume window starts
    stand.later(RESUME_WINDOW_SECONDS)
    await stand.replay.tick()
    assert stand.calls
    assert stand.row()["forwarded"] == 1


async def test_a_blocked_run_whose_notice_failed_to_send_is_no_proof_the_model_saw_it(stand):
    row_id = await stand.message("forwarded words, perhaps")
    stand.run("run-1", row_id, ended=True)
    stand.conn.execute("UPDATE host_run SET send_failed_at = ? WHERE run_id = 'run-1'", (stand.clock(),))
    stand.later(10)
    await stand.replay.tick()
    assert stand.row()["forwarded"] == 1


async def test_a_row_claimed_while_another_is_replayed_is_not_replayed_too(stand):
    first = await stand.message("one", message_id=10)
    second = await stand.message("two", message_id=11)
    stand.run("run-1", first, ended=True)
    stand.run("run-2", second, ended=True)
    stand.later(10)
    real = stand.rpc

    async def slow(params):  # while the first replay's RPC is awaited, OpenClaw's own run takes the second row
        if params["idempotencyKey"] == f"replay-{first}":
            stand.run("own-run", second)
        return await real(params)

    stand.replay.rpc = slow
    await stand.replay.tick()
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{first}"]


async def test_a_spooled_message_waits_while_a_run_of_that_chat_is_live(stand):
    other = await stand.message("a long turn", message_id=9)
    stand.run("long", other)  # the person's earlier turn is still running: OpenClaw queues the new one behind it
    await stand.replay.take(facts("while core was away", message_id=10))
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    assert stand.calls == []
    stand.conn.execute("UPDATE host_run SET ended_at = ? WHERE run_id = 'long'", (stand.clock(),))
    stand.conn.execute("UPDATE host_message SET answered_at = ? WHERE id = ?", (stand.clock(), other))
    await stand.replay.tick()
    assert stand.calls == []  # its own run may come right after the long one
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    assert [call["message"] for call in stand.calls] == [f"{UNSURE_MARK}\nwhile core was away"]


async def test_a_message_held_by_a_long_pause_is_replayed_after_resume(stand):
    """Review of 1b-3, N1: paused, the intake marks the row spooled, and Resume stamps it again. The model hears when it
    was written."""
    row_id = await stand.message()
    stand.conn.execute("UPDATE host_message SET spooled_at = ? WHERE id = ?", (stand.clock(), row_id))
    stand.later(3600)  # an hour's pause
    stand.conn.execute("UPDATE host_message SET spooled_at = ? WHERE id = ?", (stand.clock(), row_id))  # Resume
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    [call] = stand.calls
    assert call["message"].startswith("[written ")
    assert call["message"].endswith(f"{UNSURE_MARK}\nhello")


@pytest.mark.parametrize("thread", [None, 77])
async def test_a_quick_answer_press_is_replayed_at_once_as_the_persons_own_word(stand, thread):
    """1b-8 (#350): a press on the model's quick answer is the person's message with the button's text; no run of
    OpenClaw's ever brings it, so the replay runs it at once, as the person's own words, without #313's wait."""
    if thread is not None:
        topic_table(stand.journal.conn, (MEMBER, "chat", thread))
    Outbox(stand.conn, None, stand.events).enqueue_unbutton(
        f"answers:{MEMBER}:900", MEMBER, 900, {"inline_keyboard": []}
    )
    stand.conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
        ("a" * 32, "answer:At 22:00", MEMBER, f"answers:{MEMBER}:900", NOW + 3600),
    )
    pressed = {"message_id": 900, "chat": {"id": MEMBER}}
    if thread is not None:
        pressed |= {"message_thread_id": thread, "is_topic_message": True}
    stand.journal.append_batch(
        [{"update_id": 77, "callback_query": {"id": "cb", "from": {"id": MEMBER}, "data": "klepa:" + "a" * 32,
                                              "message": pressed}}],
        "t",
    )  # fmt: skip
    stand.queue.enqueue(77, MEMBER, 900, MEMBER, int(NOW))
    stand.conn.execute("UPDATE host_message SET spooled_at = ? WHERE source_update_id = 77", (NOW - 60,))
    stand.run("run-q", None, ended=True)  # the question's run ended a moment ago: no wait for a run of the press (#313)
    await stand.replay.press(77)
    await stand.replay.press(77)  # once
    await stand.replay.tick()
    session = SESSION if thread is None else f"{SESSION}:thread:{MEMBER}:{thread}"
    assert [(call["message"], call["sessionKey"]) for call in stand.calls] == [("At 22:00", session)]
    assert stand.row(900)["forwarded"] == 0


@pytest.mark.parametrize("forwarded", [False, True])
async def test_a_text_core_took_from_its_quotes_files_runs_at_once_with_what_it_replied_to(stand, forwarded):
    """#550: Core runs the turn of a text whose only files were its quote's. The model gets it as a served text: the
    chain it replies to first, and the forwarded mark from the raw message, which the replay keeps as read."""
    stand.queue.replies = ReplyChain(stand.conn, stand.journal, stand.queue.members)
    quoted = {"message_id": 9, "from": {"id": 2**40, "is_bot": True}, "text": "Saved the contact."}
    message = {
        "message_id": 10,
        "date": int(NOW),
        "chat": {"id": MEMBER, "type": "private"},
        "from": {"id": MEMBER, "is_bot": False},
        "text": "a wrong nickname",
        "reply_to_message": quoted,
        "core_turn": True,
    } | ({"forward_origin": {"type": "hidden_user", "date": 1}} if forwarded else {})
    stand.journal.append_batch([{"update_id": 5010, "message": message}], "t")  # fmt: skip
    stand.queue.enqueue(5010, MEMBER, 10, MEMBER, int(NOW), forwarded=forwarded)
    stand.conn.execute("UPDATE host_message SET spooled_at = ? WHERE source_update_id = 5010", (NOW,))
    await stand.replay.press(5010)
    await stand.replay.press(5010)  # once
    (call,) = stand.calls
    block, _, text = call["message"].rpartition(f"{CLOSING}\n")
    assert block.startswith(OPENING)
    assert "Saved the contact." in block
    assert text == (f"{FORWARDED_MARK}\na wrong nickname" if forwarded else "a wrong nickname")
    assert stand.row()["forwarded"] == int(forwarded)


def a_press(stand, update_id=77, message_id=900):
    """A quick answer pressed, as the gatekeeper leaves it in channel mode: a row spooled a minute ago."""
    key = f"answers:{MEMBER}:{message_id}"
    Outbox(stand.conn, None, stand.events).enqueue_unbutton(key, MEMBER, message_id, {"inline_keyboard": []})
    stand.conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
        ("b" * 32, "answer:Yes", MEMBER, key, NOW + 3600),
    )
    pressed = {"message_id": message_id, "chat": {"id": MEMBER}}
    stand.journal.append_batch(
        [{"update_id": update_id, "callback_query": {"id": "cb", "from": {"id": MEMBER}, "data": "klepa:" + "b" * 32,
                                                     "message": pressed}}],
        "t",
    )  # fmt: skip
    stand.queue.enqueue(update_id, MEMBER, message_id, MEMBER, int(NOW))
    stand.conn.execute("UPDATE host_message SET spooled_at = ? WHERE source_update_id = ?", (NOW - 60, update_id))


async def test_a_press_while_the_gateway_is_not_ready_is_replayed_once_it_is(stand):
    a_press(stand)
    stand.ready = False
    await stand.replay.press(77)
    await stand.replay.tick()
    assert stand.calls == []
    stand.ready = True
    await stand.replay.tick()
    await stand.replay.press(77)  # a late one: done already
    assert [call["message"] for call in stand.calls] == ["Yes"]


# ---- #307, #371: one entry Core cannot take holds no other, and nobody is left waiting -----------------------------
def _poison(stand, monkeypatch, fails):
    """The intake raises on message 11 while `fails` (a list of bools, consumed per try) says so; True if empty."""
    real = stand.intake.dispatch

    async def dispatch(facts):
        if facts["message_id"] == "11" and (fails.pop(0) if fails else True):
            raise ValueError("a shape the intake cannot read")
        return await real(facts)

    monkeypatch.setattr(stand.intake, "dispatch", dispatch)


def _telling(stand):
    held = []
    stand.replay.held = lambda chat, message_id, thread: held.append((chat, message_id, thread))
    return held


def _spool_events(stand):
    return [row[0] for row in stand.conn.execute("SELECT kind FROM event_log WHERE kind LIKE 'spool_%'")]


async def test_an_entry_the_intake_refuses_is_put_aside_and_the_rest_go_on(stand, monkeypatch):
    """#307: an exception from take() used to end the drain at that file, every tick, for every entry behind it.
    Now the rest go on; the entry is tried again, and put aside only after three tries over a minute."""
    held = _telling(stand)
    _poison(stand, monkeypatch, [])
    topic_table(stand.journal.conn, (MEMBER, "chat", 7))
    (stand.spool / f"{MEMBER}-11.json").write_text(json.dumps(facts("bad", message_id=11, thread_id=7)))
    (stand.spool / f"{MEMBER}-12.json").write_text(json.dumps(facts("good", message_id=12)))
    assert await stand.replay.drain() == 1
    assert stand.row(12) is not None
    for _ in range(2):  # three tries in ten seconds: a blip, not yet a loss
        stand.later(5)
        assert await stand.replay.drain() == 0
    assert sorted(path.name for path in stand.spool.iterdir()) == [f"{MEMBER}-11.json"]
    assert held == []
    stand.later(HOLD_AFTER_SECONDS)
    assert await stand.replay.drain() == 0
    assert sorted(path.name for path in stand.spool.iterdir()) == [f"{MEMBER}-11.held"]  # kept, never taken again
    assert held == [(MEMBER, 11, 7)]  # in its topic
    assert await stand.replay.drain() == 0
    assert held == [(MEMBER, 11, 7)]  # told once
    assert _spool_events(stand) == ["spool_held"]


async def test_a_thread_klepa_did_not_make_is_no_topic_for_the_note(stand, monkeypatch):
    """Re-review of #446 (N1): a plain reply's thread id is no topic (#330); a note sent into it would fail, and the
    person would never be asked to send the message again."""
    held = _telling(stand)
    _poison(stand, monkeypatch, [])
    (stand.spool / f"{MEMBER}-11.json").write_text(json.dumps(facts("bad", message_id=11, thread_id=9)))
    for _ in range(2):
        await stand.replay.drain()
        stand.later(HOLD_AFTER_SECONDS)
    await stand.replay.drain()
    assert held == [(MEMBER, 11, None)]


async def test_a_failure_that_passes_takes_the_entry_with_no_note(stand, monkeypatch):
    """Review of #446 (I3): a busy database once must not lose a message the intake takes a moment later."""
    held = _telling(stand)
    _poison(stand, monkeypatch, [True, True, False])
    (stand.spool / f"{MEMBER}-11.json").write_text(json.dumps(facts("late", message_id=11)))
    for _ in range(2):
        assert await stand.replay.drain() == 0
        stand.later(HOLD_AFTER_SECONDS)
    assert await stand.replay.drain() == 1
    assert stand.row(11) is not None
    assert list(stand.spool.iterdir()) == []
    assert held == []


async def test_an_entry_the_plugin_took_meanwhile_is_not_reported(stand, monkeypatch):
    """Review of #446 (I1, I2): the plugin's push may take and delete an entry between Core's listing and its read,
    or between a failed try and the putting aside: the message is Core's, so nobody is told it was lost."""
    held = _telling(stand)
    target = f"{MEMBER}-11.json"
    real_read, real_rename = Path.read_text, Path.rename

    def read_text(self, *args, **kwargs):
        if self.name == target:
            self.unlink()
            raise FileNotFoundError(self)
        return real_read(self, *args, **kwargs)

    (stand.spool / target).write_text(json.dumps(facts("taken", message_id=11)))
    monkeypatch.setattr(Path, "read_text", read_text)
    assert await stand.replay.drain() == 0
    monkeypatch.setattr(Path, "read_text", real_read)

    def rename(self, other):
        if self.name == target:
            self.unlink()
            raise FileNotFoundError(self)
        return real_rename(self, other)

    (stand.spool / target).write_text("{not json")
    monkeypatch.setattr(Path, "rename", rename)
    assert await stand.replay.drain() == 0
    assert held == []
    assert _spool_events(stand) == []


async def test_an_entry_that_cannot_be_put_aside_is_removed_told_and_the_rest_go_on(stand, monkeypatch):
    """Review of #446 (I2): a rename that fails must not end the drain either."""
    held = _telling(stand)
    real_rename = Path.rename

    def rename(self, other):
        if self.name == f"{MEMBER}-11.json":
            raise PermissionError(self)
        return real_rename(self, other)

    monkeypatch.setattr(Path, "rename", rename)
    (stand.spool / f"{MEMBER}-11.json").write_text("{not json")
    (stand.spool / f"{MEMBER}-12.json").write_text(json.dumps(facts("good", message_id=12)))
    assert await stand.replay.drain() == 1
    assert stand.row(12) is not None
    assert list(stand.spool.iterdir()) == []
    assert held == [(MEMBER, 11, None)]


async def test_an_entry_that_is_not_a_message_is_put_aside_at_once_and_its_person_told(stand):
    """#371: the plugin promised the person an answer; an unreadable entry never reads later, so it waits for nothing.
    A group's chat id is negative; a name not of the plugin's tells the owner only."""
    held = _telling(stand)
    (stand.spool / f"{MEMBER}-11.json").write_text("{not json")
    (stand.spool / "-100500-11.json").write_text("[1, 2]")
    (stand.spool / "junk.json").write_text("{not json")
    assert await stand.replay.drain() == 0
    assert sorted(held, key=str) == sorted([(MEMBER, 11, None), (-100500, 11, None), (None, None, None)], key=str)
    assert sorted(path.name for path in stand.spool.iterdir()) == sorted(
        [f"{MEMBER}-11.held", "-100500-11.held", "junk.held"]
    )
    assert await stand.replay.drain() == 0
    assert len(held) == 3


async def test_a_telling_that_fails_does_not_stop_the_drain(stand):
    def broken(chat, message_id, thread):
        raise RuntimeError("the outbox is gone")

    stand.replay.held = broken
    (stand.spool / f"{MEMBER}-11.json").write_text("{not json")
    (stand.spool / f"{MEMBER}-12.json").write_text(json.dumps(facts("good", message_id=12)))
    assert await stand.replay.drain() == 1
    assert stand.row(12) is not None


def test_a_held_entry_asks_its_person_again_in_its_topic_once_and_tells_the_owner(stand, make_config):
    """#371: the wiring in app.py, on the real outbox and alerts: the person's 'send it again', keyed like the
    ledger's note so they never get both, and one owner alert an hour."""
    from klepa_core import app
    from klepa_core.alerts import Alerts

    cfg = make_config()
    outbox = Outbox(stand.conn, None, stand.events)
    service = Outbox(stand.conn, None, stand.events, bot="service")
    stand.conn.execute(
        "INSERT INTO service_binding(person_id, chat_id, bound_at) "
        "SELECT person_id, telegram_id, 't' FROM member WHERE role = 'owner'"
    )
    alerts = Alerts(stand.conn, service, stand.events, cfg, clock=lambda: NOW)
    for _ in range(2):
        app._spool_held(cfg, outbox, alerts, MEMBER, 11, 7)
    app._spool_held(cfg, outbox, alerts, None, None, None)  # a name not of the plugin's: the owner only
    rows = stand.conn.execute("SELECT bot, chat_id, payload FROM outbound ORDER BY id").fetchall()
    family = [(row["chat_id"], json.loads(row["payload"])) for row in rows if row["bot"] != "service"]
    assert len(family) == 1
    chat, payload = family[0]
    assert chat == MEMBER
    assert payload["text"] == cfg.locale.text("message_lost")
    assert (payload.get("reply_to"), payload.get("thread")) == (11, 7)
    assert sum(1 for row in rows if row["bot"] == "service") == 1


async def test_a_topic_that_cannot_be_read_still_tells_the_person(stand, monkeypatch):
    """Re-review of #446: the topic's lookup failing must not leave a held entry untold."""
    import sqlite3

    from klepa_core.host import replay

    def broken(conn, chat, thread):
        raise sqlite3.OperationalError("database is locked")

    held = _telling(stand)
    _poison(stand, monkeypatch, [])
    monkeypatch.setattr(replay, "topic_purpose", broken)
    (stand.spool / f"{MEMBER}-11.json").write_text(json.dumps(facts("bad", message_id=11, thread_id=7)))
    for _ in range(2):
        await stand.replay.drain()
        stand.later(HOLD_AFTER_SECONDS)
    await stand.replay.drain()
    assert held == [(MEMBER, 11, None)]


async def test_a_replay_after_the_upgrade_runs_on_the_members_agent(stand):
    from klepa_core.host.agents import Agents

    stand.turns.agents = Agents({MEMBER: "m1"})
    assert await stand.replay.take(facts("hello")) is True
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    await stand.replay.tick()
    assert stand.calls[0]["sessionKey"] == f"agent:m1:telegram:direct:{MEMBER}"


# ---- #581: the model is told what Core does not know ----------------------------------------------------------------


@pytest.mark.parametrize("forwarded", [False, True])
async def test_a_text_sent_during_a_pause_comes_back_as_it_was_sent(stand, forwarded):
    """OpenClaw still has the raw message at the dispatch: Core reads whether it was forwarded, and the replay says
    so, or gives the person's own words as theirs."""
    raw = {"message_id": 10, "chat": {"id": MEMBER}, "text": "send me the scan"}
    if forwarded:
        raw["forward_origin"] = {"type": "hidden_user", "date": 1}

    async def updates(update_id):
        assert update_id == 5010
        return raw

    stand.intake.updates = updates
    stand.intake.holding = lambda: True
    assert await stand.intake.dispatch(facts("send me the scan")) is True
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    marked = f"{FORWARDED_MARK}\nsend me the scan" if forwarded else "send me the scan"
    assert [call["message"] for call in stand.calls] == [marked]
    assert stand.row()["forwarded"] == int(forwarded)


@pytest.mark.parametrize(("forwarded", "given"), [(False, "hello"), (True, f"{FORWARDED_MARK}\nhello")])
async def test_a_text_the_model_saw_before_keeps_what_is_known_of_it(stand, forwarded, given):
    row_id = await stand.message()
    stand.conn.execute("UPDATE host_message SET forwarded = ?", (int(forwarded),))
    stand.run("run-1", row_id, ended=True)
    stand.conn.execute("UPDATE host_run SET reached_model_at = ?", (stand.clock(),))
    stand.later(60)
    await stand.replay.tick()
    assert [call["message"] for call in stand.calls] == [given]


async def test_a_text_core_polled_itself_is_the_persons_own(stand):
    """In a restore's hold Core reads the bot itself: Telegram's own message says that nothing was forwarded."""
    message = {"message_id": 10, "date": int(NOW), "chat": {"id": MEMBER, "type": "private"}, "text": "hello",
               "from": {"id": MEMBER, "is_bot": False, "first_name": "Member"}}  # fmt: skip
    stand.journal.append_batch([{"update_id": 5010, "message": message}], "t")
    await stand.intake.settle()
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    assert [call["message"] for call in stand.calls] == ["hello"]
    assert stand.row()["forwarded"] == 0


async def test_a_held_text_comes_back_with_what_it_answers(stand):
    stand.queue.replies = ReplyChain(stand.conn, stand.journal, stand.queue.members)
    quoted = {"message_id": 9, "from": {"id": 2**40, "is_bot": True}, "text": "Which scan?"}

    async def updates(_update_id):
        return {"message_id": 10, "chat": {"id": MEMBER}, "text": "the blue one", "reply_to_message": quoted}

    stand.intake.updates = updates
    stand.intake.holding = lambda: True
    await stand.intake.dispatch(facts("the blue one"))
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    [call] = stand.calls
    block, _, text = call["message"].rpartition(f"{CLOSING}\n")
    assert "Which scan?" in block
    assert text == "the blue one"


async def test_an_ordinary_forward_is_known_at_the_dispatch(stand):
    """#561: the turn is OpenClaw's, and Core knows of the forward before the run says so."""

    async def updates(_update_id):
        return {"message_id": 10, "chat": {"id": MEMBER}, "text": "hello", "forward_origin": {"type": "hidden_user"}}

    stand.intake.updates = updates
    assert await stand.intake.dispatch(facts("hello")) is False  # OpenClaw's turn goes on
    assert stand.row()["forwarded"] == 1


async def test_an_empty_text_gets_no_turn_of_the_note_alone(stand):
    await stand.replay.take(facts(""))
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    assert stand.calls == []


async def test_a_raw_message_that_does_not_come_in_time_holds_no_dispatch(stand, monkeypatch):
    async def never(_update_id):
        await asyncio.Event().wait()

    monkeypatch.setattr("klepa_core.host.intake.RAW_SECONDS", 0.01)
    stand.intake.updates = never
    assert await stand.intake.dispatch(facts("hello")) is False
    assert stand.row()["forwarded"] == 0


async def test_the_journal_never_keeps_whom_a_forward_came_from(stand):
    async def updates(_update_id):
        origin = {"type": "user", "date": 1, "sender_user": {"id": 5, "first_name": "Somebody"}}
        return {"message_id": 10, "chat": {"id": MEMBER}, "text": "hello", "forward_origin": origin}

    stand.intake.updates = updates
    await stand.intake.dispatch(facts("hello"))
    assert stand.journal.get(5010)["message"]["forward_origin"] == {"type": "user"}


async def test_whoever_starts_what_waited_can_have_the_too_old_skipped_first(stand):
    """One rule for every hold: the replay's own tick, and one that ends elsewhere (#627)."""
    looked = []
    stand.replay.sweep_old = looked.append
    stand.ready = False
    stand.replay.skip_too_old()
    assert looked == []  # not while the gateway is away
    stand.ready = True
    stand.replay.skip_too_old()
    await stand.replay.tick()
    assert looked == [stand.clock()] * 2


# ---- #797: the answer of a run Core made itself did not leave ----
def sent_in_vain(stand, run_id, refused=True):
    """The run ended well, which closed its message, and then its answer did not leave."""
    came(stand, run_id)
    stand.turns.close(run_id)
    stand.turns.reopen(run_id, refused=refused)


def keys(stand):
    return [call["idempotencyKey"] for call in stand.calls]


async def test_a_text_core_ran_itself_gets_a_second_try_and_then_its_person_is_told_at_once(stand, core_db):
    row_id = await stand.message()
    await stand.replay.press(5010)
    ledger = ledger_of(stand, core_db[0])
    ledger.gone = stand.replay.gone
    sent_in_vain(stand, f"replay-{row_id}")
    stand.later(ENDED_GRACE_SECONDS)
    for _ in range(3):
        assert ledger.sweep() == 0
        await stand.replay.tick()
    assert keys(stand) == [f"replay-{row_id}", f"replay-{row_id}-again"]
    assert stand.calls[1]["message"] == stand.calls[0]["message"]
    sent_in_vain(stand, f"replay-{row_id}-again")
    stand.later(ENDED_GRACE_SECONDS)
    await stand.replay.tick()
    assert ledger.sweep() == 1  # long before the ledger's ten minutes
    assert ledger.sweep() == 0
    assert len(stand.calls) == 2


@pytest.mark.parametrize("cost", ["the first", "the second", "both", "all"])
async def test_a_deleted_tab_costs_no_try(stand, core_db, cost):
    """#719, the gate of 0.3.94: Telegram refused the first answer, the tab was deleted under the second, and the person
    read that their message was lost."""
    row_id = await stand.message()
    await stand.replay.press(5010)
    ledger = ledger_of(stand, core_db[0])
    ledger.gone = stand.replay.gone
    runs = [f"replay-{row_id}", f"replay-{row_id}-again", f"replay-{row_id}-tab-again"]
    gone = {"the first": runs[:1], "the second": runs[1:2], "both": runs[:2], "all": runs}[cost]
    for number, run_id in enumerate(runs, 1):
        assert keys(stand) == runs[:number]
        if run_id in gone:
            came(stand, run_id)
            stand.turns.close(run_id)
            assert stand.turns.tab_gone(run_id)
        else:
            sent_in_vain(stand, run_id)
        stand.later(ENDED_GRACE_SECONDS)
        assert ledger.sweep() == (number == 3)  # bounded: after the third the person is told, and at once
        await stand.replay.tick()
        await stand.replay.tick()
    assert keys(stand) == runs


async def test_the_run_after_a_deleted_tab_is_known_after_a_restart_too(stand):
    """Core stopped in the middle of asking for it: asked for again, under its own key."""
    row_id = await stand.message()
    await stand.replay.press(5010)
    for run_id in (f"replay-{row_id}", f"replay-{row_id}-again"):
        came(stand, run_id)
        stand.turns.close(run_id)
        stand.turns.tab_gone(run_id)
        stand.later(ENDED_GRACE_SECONDS)
        await stand.replay.tick()
    again = Replay(stand.conn, stand.intake, stand.turns, stand.journal, stand.rpc, stand.events, lambda: True,
                   lambda: stand.boot, clock=stand.clock, mono=stand.mono)  # fmt: skip
    assert list(again._again) == [row_id]
    assert again.turns.latest(row_id) == f"replay-{row_id}-tab-again"


async def test_a_core_started_after_the_second_was_lost_makes_the_third(stand, core_db):
    """The review: it made the second once more, whose failed send nobody heard of, and nobody told the person."""
    row_id = await stand.message()
    await stand.replay.press(5010)
    sent_in_vain(stand, f"replay-{row_id}")
    stand.later(ENDED_GRACE_SECONDS)
    await stand.replay.tick()
    came(stand, f"replay-{row_id}-again")
    stand.turns.close(f"replay-{row_id}-again")
    assert stand.turns.tab_gone(f"replay-{row_id}-again")
    stand.turns = TurnRegistry(stand.conn, stand.queue, clock=stand.clock)
    again = Replay(stand.conn, stand.intake, stand.turns, stand.journal, stand.rpc, stand.events, lambda: True,
                   lambda: stand.boot, clock=stand.clock, mono=stand.mono)  # fmt: skip
    stand.later(ENDED_GRACE_SECONDS)
    await again.tick()
    assert keys(stand)[2:] == [f"replay-{row_id}-tab-again"]
    sent_in_vain(stand, f"replay-{row_id}-tab-again")
    ledger = ledger_of(stand, core_db[0])
    ledger.gone = again.gone
    assert ledger.sweep() == 1


@pytest.mark.parametrize("told_first", [True, False])
async def test_a_part_that_went_with_the_tab_is_no_answer(stand, told_first):
    row_id = await stand.message()
    await stand.replay.press(5010)
    run_id = f"replay-{row_id}"
    came(stand, run_id)
    stand.turns.reply_sent(run_id)
    stand.turns.close(run_id)
    if told_first:
        stand.turns.leave(run_id)
    assert stand.turns.tab_gone(run_id)
    stand.later(ENDED_GRACE_SECONDS)
    await stand.replay.tick()
    assert keys(stand) == [run_id, f"{run_id}-again"]


async def test_a_late_part_closes_only_what_no_later_run_answers(stand):
    row_id = await stand.message()
    await stand.replay.press(5010)
    first, second = f"replay-{row_id}", f"replay-{row_id}-again"
    sent_in_vain(stand, first)
    stand.later(ENDED_GRACE_SECONDS)
    await stand.replay.tick()
    came(stand, second)
    stand.turns.close(second)
    stand.turns.tab_gone(second)
    stand.later(ENDED_GRACE_SECONDS)
    await stand.replay.tick()
    for run_id in (first, second):
        stand.turns.arrived_after_all(run_id)
        assert stand.row()["answered_at"] is None


async def test_an_answer_that_was_only_a_records_id_is_asked_for_again(stand):
    """The plugin stops it before the run's end is heard (#357): the end closes nothing then."""
    row_id = await stand.message()
    await stand.replay.press(5010)
    came(stand, f"replay-{row_id}")
    assert stand.turns.reopen(f"replay-{row_id}", refused=True) is None
    stand.turns.close(f"replay-{row_id}", quiet=True)
    stand.later(ENDED_GRACE_SECONDS)
    await stand.replay.tick()
    assert keys(stand) == [f"replay-{row_id}", f"replay-{row_id}-again"]


async def test_a_send_whose_outcome_is_not_known_is_no_failure(stand, core_db):
    """Telegram may have the answer: no second one, and the ledger's ten minutes as before."""
    row_id = await stand.message()
    await stand.replay.press(5010)
    ledger = ledger_of(stand, core_db[0])
    ledger.gone = stand.replay.gone
    sent_in_vain(stand, f"replay-{row_id}", refused=False)
    stand.turns.reopen(f"replay-{row_id}", refused=True)  # a later part's, which says nothing of the first
    for _ in range(100):
        stand.later(5)
        await stand.replay.tick()
        assert ledger.sweep() == 0
    assert keys(stand) == [f"replay-{row_id}"]


async def test_a_second_answer_of_unknown_outcome_tells_nobody_at_once(stand, core_db):
    """Also when the calls for the second try had all failed before the gateway ran it after all."""
    row_id = await stand.message()
    await stand.replay.press(5010)
    sent_in_vain(stand, f"replay-{row_id}")
    stand.later(ENDED_GRACE_SECONDS)
    await stand.replay.tick()
    stand.conn.execute("UPDATE host_message SET replayed_at = 0")
    sent_in_vain(stand, f"replay-{row_id}-again", refused=False)
    ledger = ledger_of(stand, core_db[0])
    ledger.gone = stand.replay.gone
    assert not stand.replay.gone(stand.row())
    assert ledger.sweep() == 0


@pytest.mark.parametrize("one_message", [True, False])
async def test_a_refusal_of_telegrams_counts_for_an_answer_in_one_message(stand, one_message):
    """The plugin hears only that the send failed; the run's end told Core that Telegram refused it. Of an answer in
    several messages the first ones may have arrived."""
    row_id = await stand.message()
    await stand.replay.press(5010)
    came(stand, f"replay-{row_id}")
    stand.turns.send_refused(f"replay-{row_id}")
    stand.later(60)
    await stand.replay.tick()
    assert len(stand.calls) == 1  # OpenClaw may still send it by itself
    stand.turns.reopen(f"replay-{row_id}", one_message=one_message)
    stand.later(ENDED_GRACE_SECONDS)
    await stand.replay.tick()
    assert len(stand.calls) == 1 + one_message


async def test_a_part_that_arrives_behind_one_that_did_not_is_the_answer(stand):
    row_id = await stand.message()
    await stand.replay.press(5010)
    came(stand, f"replay-{row_id}")
    stand.turns.reopen(f"replay-{row_id}", refused=True)
    stand.turns.arrived_after_all(f"replay-{row_id}")
    stand.later(60)
    await stand.replay.tick()
    assert len(stand.calls) == 1
    assert stand.row()["answered_at"] is not None


async def test_an_answer_of_which_a_part_arrived_is_not_given_again(stand):
    row_id = await stand.message()
    await stand.replay.press(5010)
    stand.turns.reply_sent(f"replay-{row_id}")
    sent_in_vain(stand, f"replay-{row_id}")
    stand.later(60)
    await stand.replay.tick()
    assert keys(stand) == [f"replay-{row_id}"]


# ---- #818: a text written while an older one of the conversation is still kept waits behind it ----
def one_by_one(stand):
    stand.intake.before = stand.replay.before


async def kept(stand, *messages):
    """Texts that came while Klepa could start no turn."""
    stand.intake.holding = lambda: True
    for message_id in messages:
        assert await stand.intake.dispatch(facts(f"text {message_id}", message_id=message_id)) is True
    stand.intake.holding = lambda: False


async def test_a_text_written_after_a_pause_goes_behind_what_was_kept_in_it(stand):
    one_by_one(stand)
    await kept(stand, 10, 11)
    assert await stand.intake.dispatch(facts("text 12", message_id=12)) is True  # OpenClaw runs no turn of it
    stand.fail = True
    await stand.replay.tick()  # the gateway does not take the first: the others wait for it
    stand.fail = False
    assert await stand.intake.dispatch(facts("text 13", message_id=13)) is True
    stand.later(RETRY_SECONDS[0])
    await stand.replay.tick()
    assert keys(stand) == [f"replay-{stand.row(message_id)['id']}" for message_id in (10, 11, 12, 13)]
    assert await stand.intake.dispatch(facts("text 14", message_id=14)) is False  # nothing is kept: as ever


async def test_a_text_goes_behind_one_that_is_open_again(stand):
    """#815: a message a repair opened again has a run already. So has one whose answer did not leave."""
    one_by_one(stand)
    stand.run("run-1", await stand.message(), ended=True)
    assert await stand.intake.dispatch(facts("text 11", message_id=11)) is True
    assert await stand.replay.release(MEMBER) is False  # the end of its run was a moment ago
    stand.later(ENDED_GRACE_SECONDS)
    assert await stand.replay.release(MEMBER) is True
    assert await stand.replay.release(MEMBER) is True
    assert await stand.replay.release(MEMBER) is False
    assert keys(stand) == [f"replay-{stand.row(message_id)['id']}" for message_id in (10, 11)]


async def test_a_press_goes_behind_what_is_kept_too(stand):
    one_by_one(stand)
    await kept(stand, 10)
    a_press(stand)
    assert await stand.replay.press(77) is False
    await stand.replay.tick()
    assert [call["message"].splitlines()[-1] for call in stand.calls] == ["text 10", "Yes"]


async def test_a_text_of_another_conversation_waits_for_nobody(stand):
    topic_table(stand.journal.conn, (MEMBER, "house", 77))
    one_by_one(stand)
    await kept(stand, 10)
    assert await stand.intake.dispatch(facts("text 11", message_id=11, thread_id=77)) is False


async def test_a_kept_text_that_never_gets_its_turn_blocks_nobody_for_good(stand, monkeypatch):
    """Its wait has an end, by the gateway's running time; and whoever writes after that does not wait at all."""
    one_by_one(stand)
    await kept(stand, 10)
    stand.intake.own.clear()  # a Core started since, and something runs in the chat for ever
    stand.run("job-1", None)
    stand.conn.execute("UPDATE host_run SET expires_at = expires_at + 1e6")
    assert await stand.intake.dispatch(facts("text 11", message_id=11)) is True
    stand.ready = False
    for _ in range(100):
        stand.later(5)
        await stand.replay.tick()
    stand.ready = True
    await stand.replay.tick()
    for _ in range(int(BEHIND_SECONDS / 5) - 2):
        stand.later(5)
        await stand.replay.tick()
    assert stand.calls == []
    for _ in range(2):
        stand.later(5)
        await stand.replay.tick()
    assert keys(stand) == [f"replay-{stand.row(11)['id']}"]
    assert await stand.intake.dispatch(facts("text 12", message_id=12)) is False
    assert stand.row(10)["replayed_at"] is None  # and it still has its own turn to come


async def test_the_time_a_persons_turn_takes_does_not_count_against_a_kept_text(stand):
    one_by_one(stand)
    await kept(stand, 10)
    stand.intake.own.clear()
    stand.run("run-long", None)
    assert await stand.intake.dispatch(facts("text 11", message_id=11)) is True
    for _ in range(int(BEHIND_SECONDS / 5) + 5):
        stand.later(5)
        await stand.replay.tick()
    assert stand.calls == []
    stand.turns.ended("run-long")
    stand.later(SPOOL_GRACE_SECONDS)
    await stand.replay.tick()
    assert keys(stand) == [f"replay-{stand.row(message_id)['id']}" for message_id in (10, 11)]


async def test_a_text_core_fails_at_holds_up_no_other_chat_and_is_told_lost(stand, core_db, monkeypatch):
    """Before, the replay of everybody ended at it, at every tick, and the ledger never told its person."""
    one_by_one(stand)
    await kept(stand, 10)
    assert await stand.intake.dispatch(facts("text 11", message_id=11)) is True
    other = {"sender_id": str(OWNER), "chat_id": str(OWNER), "session_key": SESSION.replace(str(MEMBER), str(OWNER))}
    stand.intake.holding = lambda: True
    await stand.intake.dispatch(facts("text 12", message_id=12) | other)
    stand.intake.holding = lambda: False
    real = stand.replay._replay

    async def broken(row):
        if row["message_id"] == 10:
            raise ValueError("no such text")
        return await real(row)

    monkeypatch.setattr(stand.replay, "_replay", broken)
    ledger = ledger_of(stand, core_db[0])
    await stand.replay.tick()
    assert keys(stand) == [f"replay-{stand.row(12)['id']}"]  # the other chat's, in the same tick
    stand.turns.close(keys(stand)[0])
    stand.calls.clear()
    for _ in range(int(HOLD_AFTER_SECONDS / 5) + 2):
        await stand.replay.tick()
        assert ledger.sweep() == 0
        stand.later(5)
    assert keys(stand) == [f"replay-{stand.row(11)['id']}"]
    stand.turns.close(keys(stand)[0])
    while stand.clock() - NOW < 600:
        assert ledger.sweep() == 0
        await stand.replay.tick()
        stand.later(5)
    assert ledger.sweep() == 1
    assert stand.row(10)["missed_at"] is not None


async def test_a_text_that_comes_while_the_gateway_is_asked_for_an_older_one_waits_too(stand):
    one_by_one(stand)
    await kept(stand, 10)
    seen = []

    async def slow(params):
        seen.append(await stand.intake.dispatch(facts("text 11", message_id=11)))
        raise RuntimeError("no answer")

    real, stand.replay.rpc = stand.replay.rpc, slow
    await stand.replay.tick()
    stand.replay.rpc = real
    assert seen == [True]
    stand.later(RETRY_SECONDS[0])
    await stand.replay.tick()
    assert keys(stand) == [f"replay-{stand.row(message_id)['id']}" for message_id in (10, 11)]


async def test_a_text_whose_calls_all_fail_holds_up_the_next_for_two_minutes(stand):
    one_by_one(stand)
    await kept(stand, 10)
    assert await stand.intake.dispatch(facts("text 11", message_id=11)) is True
    first = f"replay-{stand.row(10)['id']}"

    async def refuses_the_first(params):
        if params["idempotencyKey"] == first:
            raise RuntimeError("no")
        stand.calls.append(params)

    stand.replay.rpc = refuses_the_first
    began = stand.clock()
    while not stand.calls and stand.clock() - began < 600:
        await stand.replay.tick()
        stand.later(5)
    assert BEHIND_SECONDS <= stand.clock() - began <= BEHIND_SECONDS + 15


async def test_what_is_kept_in_memory_of_texts_goes_with_them(stand):
    one_by_one(stand)
    await kept(stand, 10, 11)
    stand.conn.execute("UPDATE host_message SET answered_at = 1 WHERE message_id = 10")
    stand.ready = False
    stand.later(PRUNE_SECONDS)
    await stand.replay.tick()
    assert stand.intake.own == {int(stand.row(11)["id"])}


# ---- #922, #698: an answer nobody knows the fate of, or that lost a part ----
async def left(stand, message_id=10, run_id="run-1", **more):
    """OpenClaw's own run answered the message, and its send failed: Telegram may have it."""
    row_id = await stand.message(message_id=message_id, **more)
    stand.run(run_id, row_id)
    stand.turns.close(run_id)
    assert stand.turns.leave(run_id)
    return row_id


def lines(stand):
    found = stand.conn.execute(
        "SELECT idempotency_key, payload FROM outbound WHERE idempotency_key LIKE 'unsure:%' ORDER BY id"
    )
    return [(row[0], json.loads(row[1])) for row in found]


async def test_an_answer_that_may_have_arrived_gets_one_silent_line_and_no_second_answer(stand, core_db):
    cfg = core_db[0]
    ledger = ledger_of(stand, cfg)
    await left(stand, thread_id=None)
    assert ledger.unsure() == 0  # its outcome may still be told
    for _ in range(40):
        stand.later(30)
        await stand.replay.tick()
        ledger.sweep()
        ledger.unsure()
    ((key, payload),) = lines(stand)
    assert key == f"unsure:{MEMBER}:10"
    assert payload == {"text": cfg.locale.text("answer_unsure"), "reply_to": 10, "silent": True}
    assert stand.calls == []
    assert stand.row()["missed_at"] is None


async def arrived(stand):
    stand.turns.reply_sent("run-1")


async def wrote_again(stand):
    await stand.message("and one more thing", message_id=11)


async def answered_later(stand):
    stand.run("run-2", await stand.message("before it", message_id=9))
    stand.conn.execute("UPDATE host_message SET created_at = 1 WHERE message_id = 9")  # it was there already
    stand.turns.reply_sent("run-2")


async def answered_by_another(stand):
    stand.run("run-2", stand.row()["id"])
    stand.conn.execute("UPDATE host_run SET succeeded = 1, ended_at = 1 WHERE run_id = 'run-2'")


@pytest.mark.parametrize("since", [arrived, wrote_again, answered_later, answered_by_another])
async def test_nobody_is_told_who_needs_no_line(stand, core_db, since):
    ledger = ledger_of(stand, core_db[0])
    await left(stand)
    stand.later(5)
    await since(stand)
    stand.later(60)
    assert ledger.unsure() == 0


async def test_a_part_that_arrived_before_the_failure_does_not_stop_the_line(stand, core_db):
    ledger = ledger_of(stand, core_db[0])
    row_id = await stand.message()
    stand.run("run-1", row_id)
    stand.turns.reply_sent("run-1")
    stand.later(1)
    assert stand.turns.leave("run-1")
    stand.later(30)
    assert ledger.unsure() == 1


async def test_a_message_of_the_person_from_before_the_failure_does_not_stop_the_line(stand, core_db):
    ledger = ledger_of(stand, core_db[0])
    row_id = await stand.message()
    stand.run("run-1", row_id)
    await stand.message("written while the answer was made", message_id=11)
    stand.later(1)
    assert stand.turns.leave("run-1")
    stand.later(30)
    assert ledger.unsure() == 1


@pytest.mark.parametrize("wrote", [False, True])
async def test_the_line_waits_for_the_morning_and_goes_only_if_it_is_still_of_use(stand, core_db, wrote):
    zone = ZoneInfo("Europe/Berlin")
    cfg = core_db[0]
    ledger = ledger_of(stand, cfg)
    stand.clock.now = datetime(2027, 1, 14, 23, 30, tzinfo=zone).timestamp()
    await left(stand)
    stand.conn.execute("UPDATE host_message SET date = ?", (stand.clock() - 570,))
    stand.later(30)  # the message is ten minutes old: its person may sleep by now
    assert ledger.unsure() == 0
    stand.later(8 * 3600)  # 7:30
    assert ledger.unsure() == 0
    if wrote:
        await wrote_again(stand)
    stand.later(1800)
    assert ledger.unsure() == (not wrote)


async def test_who_wrote_minutes_ago_is_told_at_night_too(stand, core_db):
    ledger = ledger_of(stand, core_db[0])
    stand.clock.now = datetime(2027, 1, 14, 23, 30, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
    await left(stand)
    stand.conn.execute("UPDATE host_message SET date = ?", (stand.clock() - 569,))
    stand.later(30)
    assert ledger.unsure() == 1
    assert lines(stand)[0][1]["silent"] is True


async def test_the_line_goes_under_the_message_in_its_tab(stand, core_db):
    topic_table(stand.journal.conn, (MEMBER, "chat", 77))
    ledger = ledger_of(stand, core_db[0])
    await left(stand, thread_id=77)
    stand.later(30)
    assert ledger.unsure() == 1
    assert lines(stand)[0][1]["thread"] == 77


async def test_an_answer_that_did_not_arrive_and_comes_again_gets_no_line(stand, core_db):
    """Its run failed too, but the next one has the message: nothing of it is in doubt."""
    ledger = ledger_of(stand, core_db[0])
    row_id = await stand.message()
    stand.run("run-1", row_id)
    stand.turns.close("run-1")
    assert stand.turns.reopen("run-1", refused=True) == row_id
    stand.later(60)
    assert ledger.unsure() == 0
    await stand.replay.tick()
    came(stand, f"replay-{row_id}")
    stand.turns.replied(f"replay-{row_id}", False)
    stand.turns.close(f"replay-{row_id}", False)  # words of failure, still on their way
    assert ledger.unsure() == 0
    assert stand.turns.leave(f"replay-{row_id}")
    assert ledger.unsure() == 0  # its own wait
    stand.later(30)
    assert ledger.unsure() == 1


async def test_an_answer_that_came_after_all_behind_a_part_gets_no_line(stand, core_db):
    ledger = ledger_of(stand, core_db[0])
    row_id = await stand.message()
    stand.run("run-1", row_id)
    stand.turns.reply_sent("run-1")
    assert stand.turns.leave("run-1")
    stand.later(5)
    stand.turns.reply_sent("run-1")
    stand.later(30)
    assert ledger.unsure() == 0


@pytest.mark.parametrize("off", ["a day later", "no gateway"])
async def test_no_line_of_yesterdays_answer_nor_without_a_gateway(stand, core_db, off):
    ledger = ledger_of(stand, core_db[0])
    await left(stand)
    stand.later(86_400 if off == "a day later" else 30)
    stand.ready = off != "no gateway"
    assert ledger.unsure() == 0


async def test_an_answer_left_in_doubt_closes_what_was_joined_to_its_message_and_is_no_success(stand):
    row_id = await stand.message()
    joined = await stand.message("and this", message_id=11)
    stand.conn.execute("UPDATE host_message SET joined_to = ? WHERE id = ?", (row_id, joined))
    stand.run("run-1", row_id)
    assert stand.turns.leave("run-1")
    assert stand.row(11)["answered_at"] is not None
    assert stand.conn.execute("SELECT succeeded FROM host_run").fetchone()[0] == 0


async def test_the_ledgers_loop_tells_the_line(stand, core_db):
    ledger = ledger_of(stand, core_db[0])
    await left(stand)
    stand.later(30)
    stop = asyncio.Event()
    loop = asyncio.create_task(ledger.run(stop))
    await asyncio.sleep(0)
    stop.set()
    await loop
    assert len(lines(stand)) == 1


async def test_a_late_word_of_an_old_run_does_not_close_what_a_new_one_answers(stand):
    row_id = await stand.message()
    stand.run("run-1", row_id, ended=True)
    stand.later(ENDED_GRACE_SECONDS)
    await stand.replay.tick()
    assert len(stand.calls) == 1
    assert not stand.turns.leave("run-1")
    assert stand.row()["answered_at"] is None


# ---- #719: a message still open when Klepa's tab was deleted ----
class Tabs:
    """Topics as the replay uses them: one chat, whose tab was deleted."""

    def __init__(self, stand, *, makes=88):
        topic_table(stand.journal.conn, (MEMBER, "chat", 77))
        self.real = Topics(stand.journal.conn, None, {}, {MEMBER}, stand.events)
        self.makes = makes
        self.own_tab, self.forget = self.real.own_tab, self.real.forget

    async def thread(self, chat, purpose):
        if self.makes is None:
            raise NotSent("no network")
        topic_table(self.real.conn, (chat, purpose, self.makes))
        return self.makes


@pytest.mark.parametrize("makes", [88, None])
async def test_the_answer_goes_to_todays_tab_and_not_to_the_deleted_one(stand, makes):
    stand.replay.topics = Tabs(stand, makes=makes)
    stand.turns.agents.tab_of = lambda chat: tab_of(stand.journal.conn, chat)  # as app.py has it
    row_id = await stand.message(thread_id=77)
    stand.run("run-1", row_id)
    stand.turns.close("run-1")
    assert stand.replay.tab_gone_under("run-1")
    assert stand.turns.reopen("run-1", refused=True) == row_id
    stand.later(ENDED_GRACE_SECONDS)
    await stand.replay.tick()
    (call,) = stand.calls
    assert call["sessionKey"] == SESSION  # the conversation of the chat and of its tab, not the old topic's
    assert call.get("threadId") == (None if makes is None else "88")


async def test_a_topic_that_is_no_tab_of_klepas_is_not_given_up(stand):
    stand.replay.topics = Tabs(stand)
    assert not stand.replay.tab_gone(MEMBER, 999)
    assert not stand.replay.tab_gone(MEMBER, None)
    assert await stand.replay.place(MEMBER, 77) == 77
    assert await stand.replay.place(MEMBER, None) is None


async def test_a_deleted_tab_is_still_the_chats_conversation(stand):
    """What waits there goes in one order with what is written in the chat or in the new tab (#818)."""
    tabs = Tabs(stand)
    stand.turns.agents.tab_of = lambda chat: tab_of(stand.journal.conn, chat)
    await stand.message(thread_id=77)
    tabs.forget(MEMBER, 77)
    await tabs.thread(MEMBER, "chat")
    assert stand.replay._talk(stand.row()) == SESSION
    assert stand.intake._talk(MEMBER, 77) == stand.intake._talk(MEMBER, 88) == stand.intake._talk(MEMBER, None)
    assert stand.intake._talk(MEMBER, 999) == 999


async def test_a_text_written_while_the_new_tab_is_made_waits_behind(stand):
    asking = []

    async def place(chat, thread):
        asking.append(set(stand.replay._asking))
        return thread

    stand.replay.place = place
    row_id = await stand.message()
    await stand.replay.press(5010)
    assert asking == [{row_id}]


async def test_a_message_whose_start_core_missed_is_replayed_once(stand):
    """#1262: no replay came, and nobody told its person anything more."""
    row = await stand.message()
    stand.turns.missed("run-1", BOOT, MEMBER, MEMBER, SESSION, answers=10)
    await stand.replay.tick()
    assert stand.calls == []  # its end is a moment old
    stand.later(ENDED_GRACE_SECONDS + 1)
    for _ in range(3):
        await stand.replay.tick()
        stand.later(60)
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row}"]


@pytest.mark.parametrize("told", ["never", "before", "after"])
async def test_a_message_core_took_and_the_spool_brings_too_is_replayed_once(stand, told):
    """#1262: the plugin keeps it there as well, as its word may be lost with the gateway."""
    row = await stand.message()
    word = lambda: stand.turns.missed("run-1", BOOT, MEMBER, MEMBER, SESSION, answers=10)  # noqa: E731
    if told == "before":
        word()
    (stand.spool / f"{MEMBER}-10.json").write_text(json.dumps(facts()))
    for number in range(4):
        await stand.replay.drain()
        await stand.replay.tick()
        if told == "after" and number == 0:
            word()
        stand.later(SPOOL_GRACE_SECONDS + 1)
    assert list(stand.spool.glob("*.json")) == []
    assert [call["idempotencyKey"] for call in stand.calls] == [f"replay-{row}"]
    assert stand.calls[0]["message"].endswith("hello")
    assert stand.conn.execute("SELECT COUNT(*) FROM host_message").fetchone()[0] == 1
