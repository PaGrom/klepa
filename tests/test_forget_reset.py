"""After a forget the talk begins anew at the chat's next quiet hour (#627; host/forgetreset.py): what counts as quiet,
who waits meanwhile, and what a member who was away finds. The gateway is a list of sessions and of the resets asked."""

import asyncio
from datetime import time
from zoneinfo import ZoneInfo

import pytest

import test_file_turns
import test_replay
from helpers import MEMBER, OWNER, Clock, topic_table
from klepa_core.db import transaction
from klepa_core.events import EventLog
from klepa_core.forgetting import Forgetting
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host import forgetreset
from klepa_core.host.forgetreset import (
    AFTER_FAILURE_SECONDS,
    ALERT_AFTER,
    HOLD_SECONDS,
    LEDGER_SECONDS,
    QUIET_SECONDS,
    ForgetReset,
)
from klepa_core.host.ledger import RESET
from klepa_core.host.replay import SPOOL_GRACE_SECONDS
from klepa_core.host.sessions import Begun
from klepa_core.host.skipped import Skipped

NOW = 1_800_000_000.0
MINE, OWNERS = f"agent:m2:telegram:direct:{MEMBER}", f"agent:m1:telegram:direct:{OWNER}"
CHATS = {"m1": (OWNER, OWNERS), "m2": (MEMBER, MINE)}
PEOPLE = {"p-owner": 1, "p-member": 2, "p-gone": 7}


class Raised:
    def __init__(self):
        self.names = []

    def raise_(self, name, **fields):
        self.names.append(name)
        return True


class Stand:
    """Two members, `m1` and `m2`, and one who left, `m7`."""

    def __init__(self, conn, host_dir, clock, mono, chats=CHATS):
        self.conn, self.host_dir, self.clock, self.mono = conn, host_dir, clock, mono
        self.sessions = [OWNERS, MINE, "agent:main:klepa-job:1"]
        self.resets: list[str] = []
        self.broken: set[str] = set()
        self.unlisted = self.pausing = False
        self.asked, self.go_on = asyncio.Event(), asyncio.Event()
        self.flushing: set[str] = set()
        self.ready, self.alerts, self.woken, self.boot = True, Raised(), 0, "b"
        self.release = None  # the replay's, where the stand has one
        for person, k in PEOPLE.items():
            conn.execute("INSERT OR IGNORE INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 0)", (person, k))
        self.start(chats)

    def start(self, chats=CHATS):
        """A start of Core, with these agents' people in the config."""
        here = [person for person, k in PEOPLE.items() if f"m{k}" in chats]
        self.forgetting = Forgetting(self.conn, self.host_dir, here, clock=self.clock)
        self.forgetting.recover()
        self.reset = ForgetReset(
            self.forgetting, chats, self.listed, self.one, EventLog(self.conn), ready=lambda: self.ready,
            busy=self.flushing.__contains__, boot=lambda: self.boot, release=self.let_go, alerts=self.alerts,
            wake=self.wake, clock=self.clock, mono=self.mono,
        )  # fmt: skip

    def wake(self):
        self.woken += 1

    async def let_go(self, chat):
        return self.release is not None and await self.release(chat)

    async def listed(self):
        return None if self.unlisted else list(self.sessions)

    async def one(self, key):
        self.resets.append(key)
        if self.pausing:
            self.asked.set()
            await self.go_on.wait()
        return key not in self.broken

    def events(self, kind):
        return self.conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = ?", (kind,)).fetchone()[0]

    def absent(self):
        return {row[0] for row in self.conn.execute("SELECT 'agent:' || agent || ':' || talk FROM talk_absent")}

    def later(self, seconds):
        self.clock.advance(seconds)
        self.mono.advance(seconds)

    def forget(self, item="words:tea", *, person="p-member", space=None):
        with transaction(self.conn):
            self.forgetting.open(item, person, space or f"personal:{person}", words=item)
        return item

    def cleaned(self, item="words:tea", *, state="done", **kwargs):
        """A forget whose first look is over."""
        self.forget(item, **kwargs)
        self.look(state)
        return item

    def look(self, state="done"):
        for path in ("m1", "m2", "m7"):
            note = self.host_dir / f"workspace-{path}" / "MEMORY.md"
            note.parent.mkdir(parents=True, exist_ok=True)
            note.write_text("- a line\n")
        while (look := self.forgetting.next_look()) is not None:
            self.conn.execute("UPDATE note_look SET state = ? WHERE id = ?", (state, look))
            self.forgetting.ended(look)

    def message(self, *, chat=MEMBER, ago=0.0, kind="text", **marks):
        """A message of the chat; answered unless `marks` says otherwise."""
        number = self.conn.execute("SELECT COALESCE(MAX(id), 0) + 100 FROM host_message").fetchone()[0]
        at = self.clock() - ago
        columns = {"answered_at": at} | marks
        self.conn.execute(
            f"INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at, {', '.join(columns)}) "
            f"VALUES (?, ?, ?, ?, ?, ?, {', '.join('?' * len(columns))})",
            (kind, chat, number, chat, int(at), at, *columns.values()),
        )

    def run(self, *, chat=MEMBER, ended=False):
        self.conn.execute(
            "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, registered_at, expires_at, ended_at) "
            "VALUES ('r', 'b', ?, ?, ?, ?, ?)",
            (chat, chat, self.clock(), self.clock() + 600, self.clock() if ended else None),
        )

    def rows(self, item="words:tea"):
        found = self.conn.execute("SELECT agent, state, reset_at FROM note_forget WHERE item = ? ORDER BY id", (item,))
        return {row["agent"]: (row["state"], row["reset_at"] is not None) for row in found}


@pytest.fixture
def stand(core_db, tmp_path):
    return Stand(core_db[1], tmp_path / "host", Clock(NOW), Clock(5_000.0))


# ---- when ------------------------------------------------------------------------------------------------------------
async def test_the_reset_waits_for_a_quiet_hour(stand):
    topic = f"{MINE}:thread:{MEMBER}:9"
    stand.sessions.append(topic)
    stand.message()
    stand.cleaned()
    stand.later(QUIET_SECONDS - 60)
    await stand.reset.tick()
    assert stand.resets == []
    stand.later(120)
    await stand.reset.tick()
    assert stand.resets == [MINE, topic]  # nobody else's
    assert stand.rows() == {"m2": ("reset", True)}
    assert stand.woken == 1  # the reader looks through the notes once more
    await stand.reset.tick()
    assert len(stand.resets) == 2


async def test_a_forget_does_not_wait_for_a_session_that_is_not_there(stand):
    """No session is made for it (#766), and there is no talk that could hold the thing."""
    stand.sessions.remove(MINE)
    item = stand.cleaned()
    await stand.reset.tick()
    assert stand.resets == []
    assert stand.rows() == {"m2": ("reset", True)}
    assert stand.events("talk_reset_failed") == 0
    stand.look()
    assert stand.rows(item) == {"m2": ("done", True)}


async def test_with_nothing_forgotten_or_the_notes_not_looked_through_nothing_is_reset(stand):
    await stand.reset.tick()
    stand.forget()
    await stand.reset.tick()
    assert stand.resets == []


@pytest.mark.parametrize("what", ["run", "message", "file", "flush"])
async def test_nothing_resets_while_a_turn_a_message_or_a_flush_is_open(stand, what):
    stand.cleaned()
    if what == "run":
        stand.run()
    elif what == "flush":
        stand.flushing.add("m2")
    else:
        kind = "text" if what == "message" else "attachment"
        stand.message(ago=2 * QUIET_SECONDS, kind=kind, answered_at=None)
    await stand.reset.tick()
    assert stand.resets == []


async def test_an_old_missed_message_does_not_block_the_reset(stand):
    stand.message(ago=2 * QUIET_SECONDS, answered_at=None, missed_at=NOW)
    stand.message(ago=2 * QUIET_SECONDS, answered_at=None, cancelled_at=NOW)
    stand.message(ago=5 * 86_400, answered_at=None)  # of days ago: nothing answers it any more
    stand.message(chat=OWNER)  # another person writes
    stand.run(ended=True)
    stand.cleaned()
    await stand.reset.tick()
    assert stand.resets == [MINE]


async def test_while_the_gateway_is_away_nothing_is_tried(stand):
    stand.cleaned()
    stand.ready = False
    await stand.reset.tick()
    assert stand.resets == []


async def test_a_failed_reset_waits_an_hour(stand):
    stand.cleaned()
    stand.broken.add(MINE)
    await stand.reset.tick()
    stand.later(QUIET_SECONDS - 60)
    await stand.reset.tick()
    assert stand.resets == [MINE]
    assert stand.rows() == {"m2": ("cleaned", False)}
    stand.broken.clear()
    stand.later(120)
    await stand.reset.tick()
    assert stand.rows() == {"m2": ("reset", True)}


async def test_one_topic_that_fails_leaves_the_row_for_the_next_hour(stand):
    topic = f"{MINE}:thread:{MEMBER}:9"
    stand.sessions.append(topic)
    stand.broken.add(topic)
    stand.cleaned()
    await stand.reset.tick()
    assert stand.rows() == {"m2": ("cleaned", False)}


async def test_a_list_that_cannot_be_had_resets_nothing(stand):
    stand.unlisted = True
    stand.cleaned()
    await stand.reset.tick()
    assert (stand.resets, stand.rows()) == ([], {"m2": ("cleaned", False)})


# ---- the hold --------------------------------------------------------------------------------------------------------
async def test_only_that_chat_waits_and_only_while_the_reset_runs(stand):
    stand.cleaned()
    stand.pausing = True
    assert not stand.reset.holds(MEMBER)
    task = asyncio.create_task(stand.reset.tick())
    await stand.asked.wait()
    assert stand.reset.holds(MEMBER)
    assert not stand.reset.holds(OWNER)
    stand.go_on.set()
    await task
    assert not stand.reset.holds(MEMBER)


async def test_after_a_reset_that_failed_the_chat_waits_half_a_minute(stand):
    """The gateway may be at it all the same: a turn that began now could be ended by it."""
    stand.cleaned()
    stand.broken.add(MINE)
    stand.pausing = True
    task = asyncio.create_task(stand.reset.tick())
    await stand.asked.wait()
    stand.mono.advance(HOLD_SECONDS - 1)  # counted from the end, not from the beginning
    stand.go_on.set()
    await task
    assert stand.reset.holds(MEMBER)
    stand.mono.advance(AFTER_FAILURE_SECONDS)
    assert not stand.reset.holds(MEMBER)
    assert stand.rows() == {"m2": ("cleaned", False)}


async def test_the_hold_ends_after_a_minute_whatever_the_gateway_does(stand):
    stand.cleaned()
    stand.pausing = True
    task = asyncio.create_task(stand.reset.tick())
    await stand.asked.wait()
    stand.mono.advance(HOLD_SECONDS + 1)
    assert not stand.reset.holds(MEMBER)
    stand.go_on.set()
    await task


async def test_a_message_between_two_topics_stops_the_reset(stand):
    """It waits for one session's reset, not for every topic's, and the talk it opens is reset at its own quiet hour."""
    stand.sessions.append(f"{MINE}:thread:{MEMBER}:9")
    stand.cleaned()
    stand.pausing = True
    task = asyncio.create_task(stand.reset.tick())
    await stand.asked.wait()
    stand.message(answered_at=None)
    stand.go_on.set()
    await task
    assert stand.resets == [MINE]
    assert stand.rows() == {"m2": ("cleaned", False)}
    assert not stand.reset.holds(MEMBER)


async def test_a_message_that_came_while_the_sessions_were_listed_stops_the_reset(stand):
    stand.cleaned()

    async def listed():
        stand.message()
        return [MINE]

    stand.reset.listed = listed
    await stand.reset.tick()
    assert stand.resets == []


async def test_an_undo_between_two_topics_stops_the_reset(stand):
    stand.sessions.append(f"{MINE}:thread:{MEMBER}:9")
    item = stand.cleaned()
    stand.pausing = True
    task = asyncio.create_task(stand.reset.tick())
    await stand.asked.wait()
    with transaction(stand.conn):
        stand.forgetting.undo(item)
    stand.go_on.set()
    await task
    assert stand.resets == [MINE]


async def test_a_run_that_died_with_its_gateway_blocks_nothing(stand):
    stand.cleaned()
    stand.run()
    stand.boot = "the next"
    await stand.reset.tick()
    assert stand.resets == [MINE]


# ---- which rows ------------------------------------------------------------------------------------------------------
async def test_one_reset_serves_every_row_of_that_member_but_a_waiting_one(stand):
    stand.cleaned("words:tea")
    stand.cleaned("words:dog", state="failed")
    stand.forget("words:cat")
    await stand.reset.tick()
    assert stand.resets == [MINE]
    assert stand.rows("words:tea") == {"m2": ("reset", True)}
    assert stand.rows("words:dog") == {"m2": ("failed", True)}
    assert stand.rows("words:cat") == {"m2": ("waiting", False)}


async def test_after_the_reset_the_second_look_ends_the_forget(stand):
    stand.cleaned()
    await stand.reset.tick()
    stand.look()
    assert stand.rows() == {"m2": ("done", True)}


@pytest.mark.parametrize("state", ["done", "failed"])
async def test_a_restart_after_the_reset_does_not_reset_again(stand, state):
    stand.cleaned(state=state)
    await stand.reset.tick()
    stand.start()
    stand.later(2 * QUIET_SECONDS)
    await stand.reset.tick()
    assert stand.resets == [MINE]


async def test_a_thing_forgotten_again_before_the_second_look_gets_its_own_reset(stand):
    """The person named it once more, so the new talk holds it too."""
    stand.cleaned()
    await stand.reset.tick()
    stand.forget()
    assert stand.rows() == {"m2": ("waiting", False)}


async def test_undo_before_the_quiet_hour_drops_the_reset(stand):
    item = stand.cleaned()
    with transaction(stand.conn):
        stand.forgetting.undo(item)
    await stand.reset.tick()
    assert stand.resets == []


async def test_undo_leaves_the_reset_another_thing_needs(stand):
    item = stand.cleaned()
    stand.cleaned("words:dog")
    with transaction(stand.conn):
        stand.forgetting.undo(item)
    await stand.reset.tick()
    assert stand.resets == [MINE]


async def test_an_undo_during_the_reset_stays_an_undo(stand):
    item = stand.cleaned()
    stand.pausing = True
    task = asyncio.create_task(stand.reset.tick())
    await stand.asked.wait()
    with transaction(stand.conn):
        stand.forgetting.undo(item)
    stand.go_on.set()
    await task
    assert stand.rows() == {"m2": ("undone", False)}


# ---- somebody who was away -------------------------------------------------------------------------------------------
GONE = 1007
BACK = CHATS | {"m7": (GONE, f"agent:m7:telegram:direct:{GONE}")}


async def test_a_returned_member_is_held_until_the_reset_worked(stand):
    stand.sessions.append(BACK["m7"][1])
    stand.cleaned(space="shared")
    await stand.reset.tick()
    assert stand.rows()["m7"] == ("cleaned", False)
    stand.start(BACK)
    assert stand.reset.holds(GONE)  # from the first moment
    assert not stand.reset.holds(MEMBER)
    stand.resets.clear()
    stand.broken.add(BACK["m7"][1])
    stand.message(chat=GONE, answered_at=None)  # their own message does not put it off
    await stand.reset.tick()
    stand.later(HOLD_SECONDS + 1)
    assert stand.reset.holds(GONE)
    stand.start(BACK)
    assert stand.reset.holds(GONE)
    stand.broken.clear()
    await stand.reset.tick()  # no hour between: they wait
    assert stand.resets == [BACK["m7"][1]] * 2
    assert not stand.reset.holds(GONE)
    assert stand.rows()["m7"] == ("reset", True)


async def test_a_thing_forgotten_before_a_member_left_holds_their_return(stand):
    """Forgotten while they were there, their talk not begun anew yet."""
    stand.start(BACK)
    stand.message(chat=GONE)
    stand.cleaned(space="shared")
    assert not stand.reset.holds(GONE)
    stand.start(CHATS)
    stand.start(BACK)
    assert stand.reset.holds(GONE)


async def test_a_return_before_the_first_look_is_let_go_after_the_reset_and_gets_another(stand):
    """Their notes may still say it, and the new talk with them."""
    stand.sessions.append(BACK["m7"][1])
    stand.forget(space="shared")
    stand.start(BACK)
    assert stand.reset.holds(GONE)
    await stand.reset.tick()
    assert stand.resets == [BACK["m7"][1]]
    assert not stand.reset.holds(GONE)
    assert stand.rows()["m7"] == ("waiting", False)


async def test_the_owner_hears_that_a_returned_member_waits(stand):
    stand.cleaned(space="shared")
    stand.start(BACK)
    stand.unlisted = True
    for _ in range(ALERT_AFTER - 1):
        await stand.reset.tick()
    assert stand.alerts.names == []
    await stand.reset.tick()
    assert stand.alerts.names == ["talk_reset_failed"]


# ---- beside the other resets -----------------------------------------------------------------------------------------
async def test_the_weekly_forget_counts_as_the_reset(stand):
    stand.cleaned()

    async def forget(key):
        assert key == MINE
        return Begun("reset", (MINE,))

    assert await stand.reset.put_away(forget)(MINE) is True
    assert stand.rows() == {"m2": ("reset", True)}
    await stand.reset.tick()
    assert stand.resets == []


async def test_a_weekly_forget_that_failed_does_not_count(stand):
    stand.cleaned()

    async def forget(key):
        return Begun("failed")

    assert await stand.reset.put_away(forget)(MINE) is False
    assert stand.rows() == {"m2": ("cleaned", False)}


async def test_the_weekly_forget_still_comes_after_a_reset(stand):
    stand.cleaned()
    await stand.reset.tick()
    assert stand.conn.execute("SELECT 1 FROM host_setting WHERE key LIKE 'session_forgotten:%'").fetchone() is None


async def test_no_two_resets_run_at_once_and_none_under_a_turn_that_began_meanwhile(stand):
    stand.cleaned()
    stand.pausing = True
    first = asyncio.create_task(stand.reset.tick())
    await stand.asked.wait()
    done = []

    async def other(key):
        done.append(key)
        return Begun("reset", (key,))

    weekly = asyncio.create_task(stand.reset.put_away(other)(OWNERS))
    ledgers = asyncio.create_task(stand.reset.alone(other)(f"{OWNERS}:thread:{OWNER}:5"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert done == []
    stand.run(chat=OWNER)
    stand.go_on.set()
    await first
    assert (await weekly, await ledgers, done) == (False, False, [])


async def test_a_chat_waits_while_another_reset_of_it_runs(stand):
    seen = []

    async def other(key):
        seen.append((stand.reset.holds(MEMBER), stand.reset.holds(OWNER)))
        return Begun("reset", (key,))

    await stand.reset.put_away(other)(MINE)
    await stand.reset.alone(other)(MINE)
    assert seen == [(True, False)] * 2
    assert not stand.reset.holds(MEMBER)


async def test_a_long_call_of_the_week_holds_the_chat_all_the_while(stand, monkeypatch):
    """It has no limit on the whole: a chat may have many topics."""
    monkeypatch.setattr(forgetreset, "RENEW_SECONDS", 0.001)
    stand.cleaned()
    seen = []

    async def forget(key):
        for _ in range(5):
            stand.later(HOLD_SECONDS - 1)
            await asyncio.sleep(0.02)
            seen.append(stand.reset.holds(MEMBER))
        return Begun("failed")

    assert await stand.reset.put_away(forget)(MINE) is False
    assert seen == [True] * 5
    assert stand.reset.holds(MEMBER)
    stand.later(AFTER_FAILURE_SECONDS)
    assert not stand.reset.holds(MEMBER)


async def test_a_row_cleaned_during_the_weeks_call_gets_its_own_reset(stand):
    async def forget(key):
        stand.cleaned()
        return Begun("reset", (MINE,))

    assert await stand.reset.put_away(forget)(MINE) is True
    assert stand.rows() == {"m2": ("cleaned", False)}


async def test_what_waited_for_the_week_goes_once_the_talk_counts_as_begun_anew(stand):
    stand.cleaned()
    seen = []

    async def release(chat):
        seen.append(stand.rows())
        return False

    async def forget(key):
        return Begun("reset", (MINE,))

    stand.release = release
    await stand.reset.put_away(forget)(MINE)
    assert seen == [{"m2": ("reset", True)}]


async def test_the_ledgers_reset_of_one_topic_is_not_the_talks(stand):
    async def one(key):
        return Begun("reset", (key,))

    stand.cleaned()
    assert await stand.reset.alone(one)(MINE) is True
    assert stand.rows() == {"m2": ("cleaned", False)}
    stand.sessions.append(BACK["m7"][1])
    stand.cleaned("words:plums", space="shared")
    stand.start(BACK)
    assert await stand.reset.alone(one)(BACK["m7"][1]) is True
    assert stand.forgetting.away("m7")
    assert stand.reset.holds(GONE)


async def test_a_gateway_that_refuses_the_ledgers_reset_keeps_nobody_waiting(stand):
    """The ledger tries every half minute, and each try would hold the chat for as long again."""
    tries = []

    async def one(key):
        tries.append(key)
        return Begun("failed")

    ledgers = stand.reset.alone(one)
    held = 0
    for _ in range(20):
        assert await ledgers(MINE) is False
        held += stand.reset.holds(MEMBER)
        stand.later(30)
    assert len(tries) == 600 // LEDGER_SECONDS
    assert held == len(tries)
    assert await ledgers(f"{MINE}:thread:{MEMBER}:9") is False  # another session has a try of its own
    assert len(tries) == 600 // LEDGER_SECONDS + 1


def ledger_marks(stand):
    return {row[0] for row in stand.conn.execute("SELECT key FROM host_setting WHERE key LIKE 'reset_session:%'")}


@pytest.mark.parametrize("how", ["forget", "week"])
async def test_a_reset_the_ledger_still_owes_is_done_with_this_one(stand, how):
    """Else the ledger would reset the talk once more, right after the first answer in it."""
    topic, seen = f"{MINE}:thread:{MEMBER}:9", []
    stand.sessions.append(topic)
    stand.conn.executemany(
        "INSERT INTO host_setting(key, value) VALUES (?, '1')", [(RESET + key,) for key in (MINE, topic, OWNERS)]
    )

    async def release(chat):
        seen.append(ledger_marks(stand))
        return False

    async def week(key):
        return Begun("reset", (MINE, topic))

    stand.cleaned()
    stand.release = release
    await (stand.reset.tick() if how == "forget" else stand.reset.put_away(week)(MINE))
    assert ledger_marks(stand) == {RESET + OWNERS}
    assert seen[-1] == {RESET + OWNERS}  # before what waited begins its turn


async def test_a_reset_that_failed_leaves_the_ledgers_to_the_ledger(stand):
    stand.conn.execute("INSERT INTO host_setting(key, value) VALUES (?, '1')", (RESET + MINE,))
    stand.broken.add(MINE)
    stand.cleaned()
    await stand.reset.tick()
    assert stand.resets == [MINE]
    assert ledger_marks(stand) == {RESET + MINE}


# ---- a session the nightly job deleted -------------------------------------------------------------------------------
TOPIC = f"{MINE}:thread:{MEMBER}:9"


async def test_the_nightly_delete_is_written_down_before_it_is_made(stand):
    seen = []

    async def remake(key, made, others):
        seen.append((key, set(made), others, stand.absent(), stand.reset.holds(MEMBER)))
        return Begun("deleted")

    assert await stand.reset.remade(remake)(MINE, {TOPIC}, False) is True
    assert seen == [(MINE, {TOPIC}, False, {TOPIC}, True)]
    stand.run()
    assert await stand.reset.remade(remake)(MINE, {TOPIC}, False) is False  # not under a turn


async def test_a_chat_used_while_the_nightly_job_waited_keeps_the_session(stand):
    """#778: the job is asked again under the lock, in one step with the hold."""
    asked, used = [], False

    async def remake(key, made, others):
        asked.append(key)
        return Begun("deleted")

    async with stand.reset.lock:
        waiting = asyncio.create_task(stand.reset.remade(remake)(MINE, {MINE}, True, lambda: not used))
        await asyncio.sleep(0)
        used = True
    assert await waiting is None
    assert (asked, stand.absent(), stand.reset.holds(MEMBER)) == ([], set(), False)
    used = False
    assert await stand.reset.remade(remake)(MINE, {MINE}, True, lambda: not used) is True
    assert asked == [MINE]


async def test_a_forget_made_while_the_nightly_job_waited_keeps_the_session(stand):
    asked = []

    async def remake(key, made, others):
        asked.append((set(made), others))
        return Begun("reset", (MINE,))

    async with stand.reset.lock:
        waiting = asyncio.create_task(stand.reset.remade(remake)(MINE, {MINE}, True))
        nothing_due = asyncio.create_task(stand.reset.remade(remake)(MINE, {MINE}, False))
        await asyncio.sleep(0)
        stand.forget()
    assert (await waiting, await nothing_due) == (True, True)
    assert asked == [(set(), True)]  # reset with the week, not deleted
    assert stand.absent() == set()


async def test_a_deleted_session_is_reset_once_it_is_there_again(stand):
    """Its first prompt may have carried the last messages from before."""
    stand.sessions.remove(MINE)
    stand.forgetting.absent("m2", [MINE])
    item = stand.cleaned()
    await stand.reset.tick()
    stand.look()
    assert stand.rows(item) == {"m2": ("done", True)}
    stand.later(QUIET_SECONDS + 1)
    await stand.reset.tick()
    stand.sessions.append(MINE)
    stand.message()
    await stand.reset.tick()
    assert stand.resets == []  # not before the chat is quiet
    stand.later(QUIET_SECONDS + 1)
    await stand.reset.tick()
    assert stand.resets == [MINE]
    assert stand.rows(item) == {"m2": ("reset", True)}
    assert stand.absent() == set()
    stand.look()
    for _ in range(3):
        stand.later(QUIET_SECONDS + 1)
        await stand.reset.tick()
    assert (stand.resets, stand.rows(item)) == ([MINE], {"m2": ("done", True)})


async def test_a_missing_talk_beside_a_topic_does_not_reset_the_topic_again(stand):
    stand.sessions[1] = TOPIC
    stand.forgetting.absent("m2", [MINE])
    item = stand.cleaned()
    for _ in range(4):
        await stand.reset.tick()
        stand.look()
        stand.message()
        stand.later(QUIET_SECONDS + 1)
    assert (stand.resets, stand.rows(item)) == ([TOPIC], {"m2": ("done", True)})
    assert stand.absent() == {MINE}


@pytest.mark.parametrize("what", ["the list", "the reset"])
async def test_a_failed_try_for_a_session_that_is_back_is_made_again_with_no_message_between(stand, what):
    stand.forgetting.absent("m2", [MINE])
    stand.sessions.remove(MINE)
    stand.cleaned()
    await stand.reset.tick()
    stand.look()
    stand.sessions.append(MINE)
    stand.message()
    stand.later(QUIET_SECONDS + 1)
    stand.unlisted = what == "the list"
    stand.broken = {MINE} if what == "the reset" else set()
    await stand.reset.tick()
    stand.unlisted, stand.broken = False, set()
    stand.resets.clear()
    await stand.reset.tick()
    assert stand.resets == []  # an hour between
    stand.later(QUIET_SECONDS + 1)
    await stand.reset.tick()
    assert stand.resets == [MINE]
    assert stand.absent() == set()


async def test_the_gateway_is_not_asked_for_a_session_while_nobody_writes(stand):
    lists = []
    real = stand.listed

    async def listed():
        lists.append(1)
        return await real()

    stand.sessions.remove(MINE)
    stand.forgetting.absent("m2", [MINE])
    stand.reset.listed = listed
    for _ in range(5):
        await stand.reset.tick()
        stand.later(QUIET_SECONDS + 1)
    assert len(lists) == 1
    stand.message()
    await stand.reset.tick()
    stand.later(QUIET_SECONDS + 1)
    await stand.reset.tick()
    assert len(lists) == 2


async def test_a_session_deleted_while_the_look_waits_is_not_taken_for_there(stand):
    """A list from before the delete would strike it off, and nothing would know that it is missing."""
    stand.forgetting.absent("m2", [MINE])
    going_on, begun = asyncio.Event(), asyncio.Event()

    async def remake(key, made, others):
        begun.set()
        await going_on.wait()
        stand.sessions.remove(MINE)
        return Begun("deleted")

    night = asyncio.create_task(stand.reset.remade(remake)(MINE, {MINE}, False))
    await begun.wait()
    look = asyncio.create_task(stand.reset.tick())
    for _ in range(5):
        await asyncio.sleep(0)
    going_on.set()
    await asyncio.gather(night, look)
    assert stand.absent() == {MINE}


async def test_a_message_that_came_while_the_look_waited_is_looked_after(stand):
    """Its session is there only after the list was taken."""
    stand.sessions.remove(MINE)
    stand.forgetting.absent("m2", [MINE])
    stand.cleaned()
    await stand.reset.tick()
    stand.look()
    stand.message()
    stand.later(QUIET_SECONDS + 1)
    async with stand.reset.lock:
        look = asyncio.create_task(stand.reset.tick())
        for _ in range(5):
            await asyncio.sleep(0)
        stand.later(1)
        stand.message()
        stand.later(1)
    await look
    stand.sessions.append(MINE)
    stand.later(QUIET_SECONDS + 1)
    await stand.reset.tick()
    assert stand.resets == [MINE]


async def test_a_returned_member_without_a_session_is_served_at_once(stand):
    stand.cleaned(space="shared")
    stand.start(BACK)
    assert stand.reset.holds(GONE)
    await stand.reset.tick()
    assert not stand.reset.holds(GONE)
    assert stand.rows()["m7"] == ("reset", True)


async def test_at_the_first_start_every_session_that_could_be_missing_is_written_down(stand):
    """The nightly job deleted some before Core kept a record of it (#770)."""
    stand.reset.expect({"m1": [OWNERS], "m2": [MINE, TOPIC]})
    assert stand.absent() == {OWNERS, MINE, TOPIC}
    stand.conn.execute("DELETE FROM talk_absent")
    stand.start()
    stand.reset.expect({"m1": [OWNERS]})
    assert stand.absent() == set()


# ---- messages, through the intake, the replay and the file turns -----------------------------------------------------
@pytest.fixture
def talk(core_db, tmp_path):
    """The replay's stand with a reset beside it."""
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    made = test_replay.Stand(core_db, spool)
    day_old(made, made.replay, core_db[0])
    return made, joined(made, tmp_path)


def day_old(made, replay, cfg):
    """What waited longer than a day is not answered, and its person has one line (`Skipped`), as Core wires it."""
    skipped = Skipped(
        made.conn, made.journal, Outbox(made.conn, None, made.events), cfg.locale, made.events, (time(23), time(8)),
        ZoneInfo("UTC"), made.turns.agents, lambda row: made.queue.read_ended(row), lambda: made.boot,
        made.intake.goes_with_files,
    )  # fmt: skip
    skipped.settled, skipped.mono = replay.window_over, made.mono
    replay.sweep_old = skipped.sweep
    skipped.sweep(made.clock() - 60)  # the first look passes over what was there


def told_old(made):
    """How many lines said that something waited too long."""
    return made.conn.execute("SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'skipped:%'").fetchone()[0]


def written(made, words, message_id):
    """A message written now."""
    return test_replay.facts(words, message_id=message_id) | {"date": int(made.clock() * 1000)}


def joined(made, tmp_path):
    stand = Stand(made.conn, tmp_path / "host", made.clock, made.mono)
    made.queue.held = lambda chat: chat is not None and stand.reset.holds(chat)
    if isinstance(made, test_replay.Stand):
        stand.release = made.replay.release
    return stand


def replay_of(made):
    """The replay beside a stand of the file turns."""
    return test_file_turns.Replay(
        made.conn, made.intake, made.turns, made.journal, made.rpc, made.events, lambda: True, lambda: made.boot,
        clock=made.clock, mono=made.mono,
    )  # fmt: skip


async def held(stand):
    stand.cleaned()
    stand.pausing = True
    task = asyncio.create_task(stand.reset.tick())
    await stand.asked.wait()
    return task


async def test_a_message_during_the_reset_waits_and_is_answered_once(talk):
    made, stand = talk
    task = await held(stand)
    assert await made.intake.dispatch(test_replay.facts()) is True  # OpenClaw runs no turn on it
    made.later(SPOOL_GRACE_SECONDS + 1)
    await made.replay.tick()
    assert made.calls == []
    assert made.replay.owes(made.row())  # nobody is told that it was lost
    stand.go_on.set()
    await task
    await made.replay.tick()
    await made.replay.tick()
    assert [call["message"].splitlines()[-1] for call in made.calls] == ["hello"]


async def test_a_message_in_the_tab_during_the_reset_is_answered_once_in_the_tab(talk):
    """#718: the reset drops the tab's binding, so OpenClaw hands the message over on a session of the tab's own."""
    made, stand = talk
    topic_table(made.journal.conn, (MEMBER, "chat", 77))
    made.turns.agents.tab_of = lambda chat: 77
    task = await held(stand)
    assert await made.intake.dispatch(test_replay.facts(thread_id="77")) is True
    stand.go_on.set()
    await task
    made.later(SPOOL_GRACE_SECONDS + 1)
    await made.replay.tick()
    await made.replay.tick()
    (call,) = made.calls
    assert (call["message"].splitlines()[-1], call["threadId"]) == ("hello", "77")
    assert call["sessionKey"] == test_replay.SESSION  # the chat's, not one of the tab's own


def said(made):
    return [call["message"].splitlines()[-1] for call in made.calls]


async def test_what_waited_goes_before_what_is_written_after_it(talk):
    """At once, not after the replay's grace: else the next message, which OpenClaw runs itself, would pass it."""
    made, stand = talk
    task = await held(stand)
    await made.intake.dispatch(test_replay.facts("one", message_id=10))
    slow, go_on = asyncio.Event(), asyncio.Event()
    took = made.replay.rpc

    async def rpc(params):
        slow.set()
        await go_on.wait()
        return await took(params)

    made.replay.rpc = rpc
    stand.go_on.set()
    await asyncio.wait_for(slow.wait(), 5)
    assert await made.intake.dispatch(test_replay.facts("two", message_id=11)) is True  # "one" is being started
    go_on.set()
    await task
    assert said(made) == ["one", "two"]
    assert not stand.reset.holds(MEMBER)
    assert await made.intake.dispatch(test_replay.facts("three", message_id=12)) is False
    made.later(SPOOL_GRACE_SECONDS + 1)
    await made.replay.tick()
    assert said(made) == ["one", "two"]


@pytest.mark.parametrize("prompted", [True, False])
@pytest.mark.parametrize("deaths", [1, 2])
async def test_what_a_reset_let_go_is_begun_once_more_when_the_gateway_dies(talk, core_db, prompted, deaths):
    """As every other turn a gateway's death cut (#759): once more in the next one; after a second death told lost."""
    made, stand = talk
    task = await held(stand)
    await made.intake.dispatch(test_replay.facts("one", message_id=10))
    await made.intake.dispatch(test_replay.facts("two", message_id=11))
    stand.go_on.set()
    await task
    assert said(made) == ["one", "two"]
    ledger = test_replay.ledger_of(made, core_db[0])
    ledger.gone = made.replay.gone

    async def boot(name):
        made.boot = name
        await made.replay.tick()
        ledger.sweep()
        made.later(test_replay.RESUME_WINDOW_SECONDS)
        for _ in range(3):
            await made.replay.tick()
            ledger.sweep()

    def missed():
        rows = made.conn.execute("SELECT missed_at FROM host_message WHERE kind = 'text' ORDER BY id")
        return [row[0] is not None for row in rows]

    if prompted:
        first = made.conn.execute("SELECT MIN(id) FROM host_message WHERE kind = 'text'").fetchone()[0]
        test_replay.came(made, f"replay-{first}")
    await boot("boot-newer-1")
    assert (said(made), missed()) == (["one", "two"] * 2, [False, False])
    if deaths == 2:
        await boot("boot-newer-2")
        assert (len(made.calls), missed()) == (4, [True, True])


async def test_what_waited_is_left_to_the_ticks_when_the_gateway_does_not_take_it(talk):
    made, stand = talk
    task = await held(stand)
    await made.intake.dispatch(test_replay.facts("one", message_id=10))
    await made.intake.dispatch(test_replay.facts("two", message_id=11))
    made.fail = True
    stand.go_on.set()
    await task
    assert (said(made), stand.reset.holds(MEMBER)) == ([], False)
    made.fail = False
    made.later(test_replay.RETRY_SECONDS[0] + 1)
    await made.replay.tick()
    assert said(made) == ["one", "two"]  # the gateway runs the second behind the first (#818)


def returned(made, stand):
    """The member was away when a thing was forgotten, and is back."""
    stand.cleaned(space="shared")
    stand.conn.execute("UPDATE note_forget SET away = 1 WHERE agent = 'm2'")
    stand.start()
    made.queue.held = lambda chat: chat is not None and stand.reset.holds(chat)


async def days(made, stand, count=3):
    """Core's ticks go on, half a day apart here."""
    for _ in range(2 * count):
        made.later(43_200)
        await made.replay.tick()
        await stand.reset.tick()


@pytest.mark.parametrize("how", ["the reset worked", "the forget was undone"])
async def test_a_returned_member_held_for_days_is_answered_what_is_of_the_last_day(talk, how):
    """In order; and one line stands for what is older, said while the chat was still held."""
    made, stand = talk
    returned(made, stand)
    stand.broken.add(MINE)
    await made.intake.dispatch(written(made, "old", 9))
    await stand.reset.tick()
    await days(made, stand)
    assert (said(made), told_old(made)) == ([], 1)
    await made.intake.dispatch(written(made, "one", 10))
    await made.intake.dispatch(written(made, "two", 11))
    if how == "the reset worked":
        stand.broken.clear()
    else:
        with transaction(stand.conn):
            stand.forgetting.undo("words:tea")
        assert stand.reset.holds(MEMBER)  # until what waited is on its way
        stand.unlisted = True
    await stand.reset.tick()
    assert (said(made), told_old(made)) == (["one", "two"], 1)
    assert not stand.reset.holds(MEMBER)


async def test_after_days_without_the_gateway_the_holds_end_looks_for_the_old_first(talk):
    """The hold may end before the replay's first tick: what it starts is of the last day all the same."""
    made, stand = talk
    returned(made, stand)
    stand.ready = made.ready = False  # the gateway is away, and Core goes on
    await made.intake.dispatch(written(made, "old", 9))
    await days(made, stand)
    await made.intake.dispatch(written(made, "one", 10))
    await made.intake.dispatch(written(made, "two", 11))
    assert told_old(made) == 0
    stand.ready = made.ready = True
    await stand.reset.tick()
    assert (said(made), told_old(made)) == (["one", "two"], 1)
    await made.replay.tick()
    assert told_old(made) == 1


async def test_what_the_gateway_does_not_take_at_the_holds_end_is_still_answered(talk):
    made, stand = talk
    returned(made, stand)
    stand.broken.add(MINE)
    await made.intake.dispatch(written(made, "one", 10))
    await made.intake.dispatch(written(made, "two", 11))
    made.later(20 * 3600)
    stand.broken.clear()
    made.fail = True
    await stand.reset.tick()
    assert not stand.reset.holds(MEMBER)
    made.fail = False
    made.later(test_replay.RETRY_SECONDS[0] + 1)
    await made.replay.tick()
    made.conn.execute("UPDATE host_run SET ended_at = ?, succeeded = 1", (made.clock(),))
    made.later(SPOOL_GRACE_SECONDS + 1)
    await made.replay.tick()
    assert said(made) == ["one", "two"]


async def test_one_that_grows_a_day_old_while_the_gateway_refuses_it_has_the_line(talk, core_db):
    """The ledger tells what is lost for a day only, and this one was a day old when its last try failed."""
    made, stand = talk
    returned(made, stand)
    stand.broken.add(MINE)
    await made.intake.dispatch(written(made, "one", 10))
    made.later(86_400 - 2)
    stand.broken.clear()
    made.fail = True
    await stand.reset.tick()
    ledger = test_replay.ledger_of(made, core_db[0])
    for _ in range(80):
        made.later(30)
        await made.replay.tick()
        ledger.sweep()
    assert (said(made), told_old(made)) == ([], 1)
    assert made.row()["missed_at"] is not None


async def test_with_the_channel_still_closed_at_the_holds_end_the_ticks_answer(talk):
    made, stand = talk
    returned(made, stand)
    stand.broken.add(MINE)
    await made.intake.dispatch(written(made, "one", 10))
    made.later(20 * 3600)
    stand.broken.clear()
    made.ready = False
    await stand.reset.tick()
    assert not stand.reset.holds(MEMBER)
    made.ready = True
    made.later(SPOOL_GRACE_SECONDS + 1)
    await made.replay.tick()
    assert said(made) == ["one"]


async def test_a_held_text_whose_file_falls_away_after_days_has_the_line(core_db, tmp_path):
    """Its words were to go with a file that was read for days: never silence."""
    made = test_file_turns.Stand(core_db, tmp_path)
    stand = joined(made, tmp_path)
    replay = replay_of(made)
    day_old(made, replay, core_db[0])
    stand.release = replay.release
    returned(made, stand)
    stand.broken.add(MINE)
    made.queue.read_ended = lambda row: False
    await made.photo()
    await made.text("what is on it?", message_id=11)
    made.conn.execute("UPDATE host_message SET date = ?", (int(made.clock()),))
    made.intake.running_time = lambda: 0.0  # the Mac slept for most of it: the text's wait for the file is not over
    for _ in range(4):
        made.later(43_200)
        await replay.tick()
        await stand.reset.tick()
    assert told_old(made) == 0
    made.conn.execute("UPDATE host_message SET cancelled_at = ? WHERE kind = 'attachment'", (made.clock(),))
    stand.broken.clear()
    await stand.reset.tick()
    assert (made.calls, told_old(made), stand.reset.holds(MEMBER)) == ([], 1, False)


@pytest.mark.parametrize("how", ["a forget", "the week"])
async def test_a_message_nobody_answers_any_more_stays_so(talk, how):
    """One that waited for more than a day while the gateway was away: no reset digs it out."""
    made, stand = talk
    await made.message("old")
    made.conn.execute("UPDATE host_message SET spooled_at = ?", (made.clock(),))
    made.later(2 * 86_400)
    stand.cleaned()

    async def forget(key):
        return Begun("reset", (key,))

    if how == "a forget":
        await stand.reset.tick()
        assert stand.resets == [MINE]
    else:
        assert await stand.reset.put_away(forget)(MINE) is True
    assert (said(made), told_old(made)) == ([], 1)


async def test_a_release_that_fails_leaves_the_reset_done(talk, monkeypatch):
    made, stand = talk
    task = await held(stand)
    await made.intake.dispatch(test_replay.facts("one", message_id=10))

    async def broken(row):
        raise RuntimeError("no")

    monkeypatch.setattr(made.replay, "_replay", broken)
    stand.go_on.set()
    await task
    assert stand.rows() == {"m2": ("reset", True)}
    assert not stand.reset.holds(MEMBER)


async def test_a_returned_members_question_goes_with_its_file(core_db, tmp_path):
    """Held for longer than a text waits for its file."""
    made = test_file_turns.Stand(core_db, tmp_path)
    stand = joined(made, tmp_path)
    replay = replay_of(made)
    made.intake.running_time = replay.running_time
    stand.release = replay.release
    returned(made, stand)
    await made.photo()
    await made.text("what is on it?", message_id=11)
    made.later(SPOOL_GRACE_SECONDS + 1)
    await replay.tick()  # the text's wait for its file counts from the first look at it
    made.later(3600)
    await stand.reset.tick()
    assert (made.calls, stand.reset.holds(MEMBER)) == ([], False)
    await replay.tick()
    await made.files.tick()
    await replay.tick()
    (call,) = made.calls
    assert "the gas meter" in call["message"]
    assert "what is on it?" in call["message"]


async def test_no_later_message_of_a_held_chat_passes_within_a_tick(talk):
    """The hold ends while the tick waits for the gateway to take another person's message."""
    made, _ = talk
    holds = [True]
    made.queue.held = lambda chat: chat == MEMBER and holds[0]
    await made.intake.dispatch(test_replay.facts("one", message_id=10))
    other = test_replay.facts("zero", message_id=11) | {"sender_id": str(OWNER), "chat_id": str(OWNER)}
    await made.intake.dispatch(other)
    await made.intake.dispatch(test_replay.facts("two", message_id=12))
    made.conn.execute("UPDATE host_message SET spooled_at = ?", (made.clock(),))
    took = made.replay.rpc

    async def rpc(params):
        holds[0] = False
        return await took(params)

    made.replay.rpc = rpc
    made.later(SPOOL_GRACE_SECONDS + 1)
    await made.replay.tick()
    assert said(made) == ["zero"]
    await made.replay.tick()
    assert said(made)[:2] == ["zero", "one"]


async def test_no_later_file_of_a_held_chat_passes_within_a_tick(core_db, tmp_path):
    made = test_file_turns.Stand(core_db, tmp_path)
    await made.photo(message_id=10, caption="one")
    await made.photo(message_id=11, caption="two")
    asked = []

    def held(chat):  # the hold ends right after the first file was looked at
        asked.append(chat)
        return chat is not None and len([each for each in asked if each is not None]) == 1

    made.queue.held = held
    await made.files.tick()
    assert made.calls == []
    await made.files.tick()
    assert "one" in made.calls[0]["message"]


async def test_another_persons_message_does_not_wait(talk):
    made, stand = talk
    task = await held(stand)
    other = test_replay.facts() | {"sender_id": str(OWNER), "chat_id": str(OWNER)}
    assert await made.intake.dispatch(other) is False
    stand.go_on.set()
    await task


async def test_a_press_during_the_reset_is_left_to_the_ticks(talk):
    made, stand = talk
    row = await made.message()
    made.later(2 * QUIET_SECONDS)
    made.conn.execute("UPDATE host_message SET missed_at = 1")
    task = await held(stand)
    made.conn.execute("UPDATE host_message SET missed_at = NULL")
    assert await made.replay.press(5010) is False
    asked = made.conn.execute("SELECT replayed_at FROM host_message WHERE id = ?", (row,)).fetchone()[0]
    assert (asked, made.calls) == (None, [])
    stand.go_on.set()
    await task
    assert await made.replay.press(5010) is True
    assert len(made.calls) == 1


async def test_a_file_and_the_questions_behind_it_wait_and_go_in_order(core_db, tmp_path):
    made = test_file_turns.Stand(core_db, tmp_path)
    stand = joined(made, tmp_path)
    topic_table(made.journal.conn, (MEMBER, "chat", 77))
    replay = replay_of(made)
    made.files.release = replay.press
    stand.release = replay.release
    task = await held(stand)
    await made.photo()
    await made.text("first", message_id=11, thread_id="77")
    await made.text("second", message_id=12, thread_id="77")
    await made.files.tick()
    assert made.calls == []
    stand.go_on.set()
    await task
    for _ in range(3):
        await made.files.tick()
        await replay.tick()
        made.later(SPOOL_GRACE_SECONDS + 1)
    assert len(made.calls) == 3
    assert "the gas meter" in made.calls[0]["message"]
    assert ["first" in made.calls[1]["message"], "second" in made.calls[2]["message"]] == [True, True]


# ---- #859: when a chat's last reset was over -------------------------------------------------------------------------
async def test_the_end_of_a_chats_last_reset_is_known_and_a_forgets_over_a_start_of_core(stand):
    assert stand.reset.begun(MEMBER) is None
    stand.cleaned()
    stand.pausing = True
    ticking = asyncio.create_task(stand.reset.tick())
    await stand.asked.wait()
    stand.later(3)  # the reset takes this long, and what comes meanwhile may still find the old session
    stand.go_on.set()
    await ticking
    assert stand.reset.begun(MEMBER) == NOW + 3
    assert stand.reset.begun(OWNER) is None
    stand.start()
    assert stand.reset.begun(MEMBER) == NOW + 3


async def test_a_reset_that_failed_may_still_be_carried_out(stand):
    stand.broken.add(MINE)
    stand.cleaned()
    await stand.reset.tick()
    assert stand.reset.begun(MEMBER) == NOW + AFTER_FAILURE_SECONDS


async def test_every_other_reset_of_the_chat_counts_too(stand):
    async def begin(key):
        return Begun("reset", (key,))

    for number, one in enumerate((stand.reset.put_away, stand.reset.alone, stand.reset.repaired)):
        stand.later(10)
        assert await one(begin)(MINE)
        assert stand.reset.begun(MEMBER) == NOW + 10 * (number + 1)
